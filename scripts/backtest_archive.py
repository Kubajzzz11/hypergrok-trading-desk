"""Stage 2 R2: a local, offline, content-addressed preservation store (L1, byte preservation only).

What it does. It preserves and later re-verifies (a) the exact bytes of the engine, loader and storage
source closures and (b) the exact bytes of one complete, already-verified dataset bundle. What it does
not do: it does not replay, run, import or execute anything it stores, and it makes no L2/L3,
profitability, Risk PASS or trade-approval claim. It changes no run record, hash, id or format.

Layout under one explicit, pre-existing store root (the root is never created; `runs/` is not touched):

    objects/sha256/<first-two-hex>/<full-sha256>   immutable raw-byte objects, named only by their digest
    datasets/<bundle-manifest-sha256>.json          canonical archive manifest of one dataset bundle

Source preservation stores objects only. The engine, loader and storage identities stay separate and are
the existing manifest digests (`backtest.engine.source_manifest_digest` with ENGINE/LOADER/STORAGE_SCHEME):
a run record that lists (path, sha256) entries can be checked against the store with `verify_sources`.

Trust. SHA-256 here detects accidental corruption only. Anyone who can write the store can rewrite objects
and recompute every manifest consistently, and such a store verifies; nothing here is signed or timestamped.
Original HTTP bytes and headers are not preserved: `sources.json` is the captured, decoded form.

Publication follows backtest.runstore: exclusive temporary file, write, fsync, hard-link publication that
never overwrites, directory fsync, read-back. A directory fsync failure happens after the name is visible, so
it raises ArchiveUnconfirmedError ("published, durability unconfirmed") and is never rolled back or reported
as durable. A dataset manifest is published only after every object it names was published and verified, so a
crash leaves at worst unreferenced objects, never a manifest with a dangling reference.

Retention. Nothing is deleted automatically and there is no garbage collection. `delete_object` is not
implemented and fails closed: it cannot yet prove that no manifest or run record refers to an object.

Platform. Linux local filesystems with dir_fd, O_NOFOLLOW and hard links only. Windows and macOS are unsupported
(not tested) and refused. The store root's filesystem type is read with fstatfs and must be on a short allowlist
of persistent local filesystems (ext2/3/4, xfs, btrfs, f2fs); anything else, including NFS, SMB/CIFS, FUSE,
an unreadable type, tmpfs (volatile, no reboot durability) and overlayfs (backing storage not proven local; it is
not inferred), is refused. Durability claims apply only to those four types, and only as far as the OS and
hardware honour fsync.

Filesystem-type boundary. The type is read with fstatfs on the root descriptor and again on every directory
descriptor the store opens (objects/, objects/sha256, shard directories, datasets/, and the directories walked
in quota scans, publication, reads and verification), existing or newly created, before anything is written
into or read from it. So a disallowed filesystem mounted over objects/ or datasets/ is refused even if the root is
allowed. What this proves: at the moment each directory is opened, the descriptor's filesystem type was allowed.
What it does not prove: it does not detect a mount placed after a descriptor was opened and checked (a descriptor
keeps referring to the directory it opened), a bind mount of an allowed type, or the real backing device
of an allowed type. A newly created directory is checked right after creation and before any file is written.
Real NFS/SMB/FUSE mounts were not tested; refusal is proven by injecting filesystem types per directory.

Quotas. Every publication (objects and dataset manifests) runs under one exclusive flock on `.archive.lock` in
the store root. Inside the lock the store is re-scanned and the quota is checked against the fresh totals, so
concurrent writers, threads or processes, with distinct digests cannot jointly exceed the byte or object limits.
This relies on flock working between the writers, which holds for the allowed local filesystems and is not
guaranteed on network filesystems (refused). Writers that bypass this module are not covered; orphan `.tmp-*`
files count toward the quota. The lock file is created on the first write, never by read or verify calls.
"""
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import dataset_core as core
from backtest import engine as _engine
from backtest.dataset import FILE_LIMITS, DatasetError, load_dataset

DATASET_KIND = "hypergrok.archive.dataset"
DATASET_SCHEME = "hypergrok.archive.dataset.v1"
FORMAT_VERSION = 1
STATEMENT = "L1 byte preservation only. Hash consistency is not authenticity, and no replay or result is implied."
MAX_SOURCE_FILE_BYTES = 1 << 20
MAX_MANIFEST_BYTES = 64 << 10
MAX_ENTRIES = 16
DATASET_BYTES = sum(FILE_LIMITS.values())


@dataclass(frozen=True)
class Limits:
    max_object_bytes: int = max(FILE_LIMITS.values())
    max_manifest_bytes: int = MAX_MANIFEST_BYTES
    max_entries: int = MAX_ENTRIES
    max_bundle_bytes: int = DATASET_BYTES
    max_store_bytes: int = 1 << 30
    max_store_objects: int = 4096

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"Limits.{name} must be a positive integer")


DEFAULT_LIMITS = Limits()

STATUS_VERIFIED, STATUS_MISSING, STATUS_CORRUPT, STATUS_UNSAFE = "verified", "missing", "corrupt", "unsafe"
_SEVERITY = {STATUS_VERIFIED: 0, STATUS_MISSING: 1, STATUS_CORRUPT: 2, STATUS_UNSAFE: 3}
OUTCOME_PUBLISHED, OUTCOME_PRESENT = "published", "already_present"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_PATH = re.compile(r"(?:[a-z0-9_]+/)*[a-z0-9_]+\.[a-z0-9]+")
_TEMP_PREFIX = ".tmp-"
_TEMP_ATTEMPTS = 8
_LOCK_NAME = ".archive.lock"
_LOCK_TIMEOUT = 30.0
_LOCAL_FS = {  # statfs f_type magic -> name; an allowlist, so unknown and network types fail closed
    0xEF53: "ext2/3/4", 0x58465342: "xfs", 0x9123683E: "btrfs", 0xF2F52010: "f2fs",
}
_DIRFD_OPS = (os.open, os.link, os.unlink, os.mkdir, os.stat)  # captured before any test double
_NOFOLLOW_OPS = (os.link, os.stat)
_FD_LISTING = os.listdir


class ArchiveError(Exception):
    pass


class ArchiveRootError(ArchiveError):
    """The store root is missing, the wrong type, not accessible or unusable. Never created implicitly."""


class ArchiveUnsupportedError(ArchiveError):
    pass


class ArchiveIOError(ArchiveError):
    """A filesystem step failed before anything was published."""


class ArchiveQuotaError(ArchiveError):
    pass


class ArchiveMissingError(ArchiveError):
    pass


class ArchiveCorruptError(ArchiveError):
    pass


class ArchiveUnsafeError(ArchiveError):
    pass


class ArchiveUnconfirmedError(ArchiveError):
    """Published, durability unconfirmed: the name is visible but the directory fsync failed."""

    def __init__(self, message, published):
        super().__init__(message)
        self.published = published


class ArchiveRetentionError(ArchiveError):
    pass


@dataclass(frozen=True)
class PutResult:
    name: str
    size: int
    outcome: str  # published (this call linked it) or already_present (re-hashed and equal)
    anomalies: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ItemReport:
    name: str
    status: str
    detail: str = ""
    anomalies: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Report:
    status: str  # the worst item status: verified < missing < corrupt < unsafe
    items: Tuple[ItemReport, ...]

    @property
    def verified(self):
        return self.status == STATUS_VERIFIED


@dataclass(frozen=True)
class SourceArchive:
    engine: Tuple[Tuple[str, str], ...]
    engine_digest: str
    loader: Tuple[Tuple[str, str], ...]
    loader_digest: str
    storage: Tuple[Tuple[str, str], ...]
    storage_digest: str
    puts: Tuple[PutResult, ...]


@dataclass(frozen=True)
class DatasetArchive:
    bundle_manifest_sha256: str
    with_funding: bool
    entries: Tuple[Tuple[str, int, str], ...]  # (path, size, sha256)
    manifest_outcome: PutResult
    puts: Tuple[PutResult, ...]


# ---- Platform, root and directories ---------------------------------------------------------------------------


def _fs(where, exc):
    return ArchiveIOError(f"{where}: filesystem error {errno.errorcode.get(exc.errno, 'UNKNOWN')}")


def _require_platform():
    if not sys.platform.startswith("linux"):
        raise ArchiveUnsupportedError("platform: only Linux local filesystems are supported")
    try:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    except AttributeError:
        raise ArchiveUnsupportedError("platform: O_DIRECTORY, O_NOFOLLOW and O_NONBLOCK are required") from None
    if not (all(op in os.supports_dir_fd for op in _DIRFD_OPS) and all(op in os.supports_follow_symlinks for op in _NOFOLLOW_OPS)
            and _FD_LISTING in os.supports_fd):
        raise ArchiveUnsupportedError("platform: dir_fd operations and no-follow link are required")
    return flags


def _filesystem_type(fd):
    """f_type of the filesystem holding `fd`, via fstatfs(2). Raises ArchiveUnsupportedError if it cannot be read."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(512)
        if libc.fstatfs(fd, buf) != 0:
            raise OSError(ctypes.get_errno(), "fstatfs")
        return int.from_bytes(buf.raw[:ctypes.sizeof(ctypes.c_long)], sys.byteorder) & 0xFFFFFFFF
    except (OSError, AttributeError, ValueError):
        raise ArchiveUnsupportedError("the filesystem type cannot be determined, so the directory is refused") from None


def _require_local_filesystem(fd, label="root"):
    """Fail closed unless the directory behind `fd` is on an allowed filesystem (checked per descriptor)."""
    try:
        ftype = _filesystem_type(fd)
    except ArchiveUnsupportedError as exc:
        raise ArchiveUnsupportedError(f"{label}: {exc}") from None
    if ftype not in _LOCAL_FS:
        raise ArchiveUnsupportedError(f"{label}: filesystem type 0x{ftype:x} is not an allowed local filesystem "
                                      "(network, FUSE and unknown filesystems are refused)")


def _is_symlink(parent, name):
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _open_root(root):
    """Open the root one component at a time with O_NOFOLLOW, so no component may be a symlink."""
    _require_platform()
    try:
        path = os.fspath(root)
    except TypeError:
        raise ArchiveRootError("root: must be a path") from None
    if not isinstance(path, str) or not path or "\0" in path:
        raise ArchiveRootError("root: must be a non-empty text path without NUL characters")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ArchiveRootError("root: must not contain '..'")
    try:
        fd = os.open("/" if path.startswith("/") else ".", os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise ArchiveRootError(f"root: cannot start at the path origin ({errno.errorcode.get(exc.errno, 'UNKNOWN')})") from None
    try:
        for part in parts:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if _is_symlink(fd, part):
                    raise ArchiveUnsafeError("root: a path component is a symlink") from None
                if exc.errno == errno.ENOENT:
                    raise ArchiveRootError("root: does not exist; it is never created implicitly") from None
                if exc.errno == errno.ENOTDIR:
                    raise ArchiveRootError("root: a path component is not a directory") from None
                raise ArchiveRootError(f"root: cannot be opened ({errno.errorcode.get(exc.errno, 'UNKNOWN')})") from None
            os.close(fd)
            fd = nxt
        _require_local_filesystem(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _dir_error(label, exc, parent, name):
    if exc.errno in (errno.ELOOP, errno.ENOTDIR) or _is_symlink(parent, name):
        return ArchiveUnsafeError(f"{label}: is a symlink or not a plain directory")
    return _fs(label, exc)


def _open_dir(parent, name, label, create=False):
    """Open a store directory no-follow and require its own filesystem type to be allowed, before any use.

    The check runs on every descriptor handed out (existing or newly created), so a disallowed filesystem
    mounted over objects/, datasets/ or a shard directory is refused even when the root is on an allowed one.
    """
    fd = _open_dir_unchecked(parent, name, label, create)
    try:
        _require_local_filesystem(fd, label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_dir_unchecked(parent, name, label, create):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise ArchiveMissingError(f"{label}: no such directory") from None
    except OSError as exc:
        raise _dir_error(label, exc, parent, name) from None
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        raise _fs(label, exc) from None
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except OSError as exc:
        raise _dir_error(label, exc, parent, name) from None
    if created:
        try:
            os.fsync(parent)
        except OSError as exc:
            os.close(fd)
            raise _fs(label, exc) from None
    return fd


def _check_hex(value, what="sha256"):
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise ArchiveUnsafeError(f"{what}: must be 64 lowercase hex digits")
    return value


def _object_dir(rootfd, digest, create):
    """objects/sha256/<aa>: names come only from a validated digest, never from manifest text."""
    _check_hex(digest)
    fds = []
    try:
        for part, label in (("objects", "objects"), ("sha256", "objects/sha256"), (digest[:2], f"objects/sha256/{digest[:2]}")):
            fds.append(_open_dir(fds[-1] if fds else rootfd, part, label, create))
        return fds.pop()
    finally:
        for fd in fds:
            os.close(fd)


# ---- File primitives -----------------------------------------------------------------------------------------


def _read_file(dirfd, name, max_bytes, label=None):
    """Read one regular file relative to dirfd without following symlinks. Returns (bytes, link_count)."""
    label = label or name
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    except FileNotFoundError:
        raise ArchiveMissingError(f"{label}: missing") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP or _is_symlink(dirfd, name):
            raise ArchiveUnsafeError(f"{label}: is a symlink") from None
        raise _fs(label, exc) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ArchiveUnsafeError(f"{label}: is not a regular file")
        if info.st_size > max_bytes:
            raise ArchiveCorruptError(f"{label}: larger than the {max_bytes}-byte limit")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(1 << 20, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ArchiveCorruptError(f"{label}: larger than the {max_bytes}-byte limit")
        return b"".join(chunks), info.st_nlink
    except OSError as exc:
        raise _fs(label, exc) from None
    finally:
        os.close(fd)


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _discard(dirfd, name):
    try:
        os.unlink(name, dir_fd=dirfd)
    except OSError:
        pass  # an orphan .tmp-* is harmless: nothing reads it


def _write_temp(dirfd, data):
    last = None
    for _ in range(_TEMP_ATTEMPTS):
        name = _TEMP_PREFIX + os.urandom(8).hex()
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dirfd)
        except FileExistsError as exc:
            last = exc
            continue
        except OSError as exc:
            raise _fs("temporary file", exc) from None
        try:
            _write_all(fd, data)
            os.fsync(fd)
        except OSError as exc:
            os.close(fd)
            _discard(dirfd, name)
            raise _fs("temporary file", exc) from None
        except BaseException:
            os.close(fd)
            _discard(dirfd, name)
            raise
        os.close(fd)
        return name
    raise _fs("temporary file", last)


def _fsync_dir(dirfd, name):
    try:
        os.fsync(dirfd)
    except OSError as exc:
        raise ArchiveUnconfirmedError(
            f"{name}: published, but the directory fsync failed ({errno.errorcode.get(exc.errno, 'UNKNOWN')}); durability is unconfirmed",
            published=name) from None


def _anomalies(nlink):
    return (f"hard_link_count={nlink}",) if nlink != 1 else ()


def _publish(dirfd, name, data, max_bytes, reserve):
    """Publish `data` as `name` without ever overwriting. See the module docstring for the protocol."""
    try:
        existing, nlink = _read_file(dirfd, name, max_bytes)
    except ArchiveMissingError:
        existing = None
    if existing is not None:
        if existing != data:
            raise ArchiveCorruptError(f"{name}: an existing entry holds different bytes; it was not modified")
        _fsync_dir(dirfd, name)
        return PutResult(name, len(data), OUTCOME_PRESENT, _anomalies(nlink))
    reserve(len(data))
    tmp = _write_temp(dirfd, data)
    linked = True
    try:
        try:
            os.link(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
        except FileExistsError:
            linked = False
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS):
                raise ArchiveUnsupportedError(f"{name}: this filesystem does not support hard-link publication; nothing was stored") from None
            raise _fs(name, exc) from None
    finally:
        _discard(dirfd, tmp)
    if not linked:  # another writer published first: accept only identical bytes
        existing, nlink = _read_file(dirfd, name, max_bytes)
        if existing != data:
            raise ArchiveCorruptError(f"{name}: an existing entry holds different bytes; it was not modified")
        _fsync_dir(dirfd, name)
        return PutResult(name, len(data), OUTCOME_PRESENT, _anomalies(nlink))
    _fsync_dir(dirfd, name)
    stored, nlink = _read_file(dirfd, name, max_bytes)
    if stored != data:
        raise ArchiveCorruptError(f"{name}: read-back does not match the bytes written")
    return PutResult(name, len(data), OUTCOME_PUBLISHED, _anomalies(nlink))


# ---- Quotas --------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _store_lock(rootfd):
    """Exclusive, cross-process flock on `.archive.lock`, held across a whole publication and its quota check."""
    try:
        fd = os.open(_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=rootfd)
    except OSError as exc:
        if exc.errno == errno.ELOOP or _is_symlink(rootfd, _LOCK_NAME):
            raise ArchiveUnsafeError("store lock: is a symlink") from None
        raise _fs("store lock", exc) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArchiveUnsafeError("store lock: is not a regular file")
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EINTR):
                    raise _fs("store lock", exc) from None
                if time.monotonic() > deadline:
                    raise ArchiveIOError("store lock: timed out waiting for another writer") from None
                time.sleep(0.005)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


class _Usage:
    """Quota check against a fresh scan of objects/ and datasets/. Call `reserve` only while holding _store_lock."""

    def __init__(self, rootfd, limits):
        self.rootfd, self.limits = rootfd, limits

    def _scan(self):
        self.bytes, self.count, self.seen = 0, 0, 0
        for top in ("objects", "datasets"):
            try:
                fd = _open_dir(self.rootfd, top, top)
            except ArchiveMissingError:
                continue
            try:
                self._walk(fd, top, 0)
            finally:
                os.close(fd)

    def _walk(self, fd, label, depth):
        for name in os.listdir(fd):
            self.seen += 1
            if self.seen > self.limits.max_store_objects + 1024 or depth > 3:
                raise ArchiveQuotaError("store: too many entries to scan within the object quota")
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _fs(f"{label}/{name}", exc) from None
            if stat.S_ISDIR(info.st_mode):
                sub = _open_dir(fd, name, f"{label}/{name}")
                try:
                    self._walk(sub, f"{label}/{name}", depth + 1)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(info.st_mode):
                self.count += 1
                self.bytes += info.st_size
            else:
                raise ArchiveUnsafeError(f"{label}/{name}: is a symlink or not a regular file")
        if self.count > self.limits.max_store_objects or self.bytes > self.limits.max_store_bytes:
            raise ArchiveQuotaError("store: already over its quota")

    def reserve(self, size):
        self._scan()
        if self.count + 1 > self.limits.max_store_objects:
            raise ArchiveQuotaError(f"store: object quota of {self.limits.max_store_objects} would be exceeded")
        if self.bytes + size > self.limits.max_store_bytes:
            raise ArchiveQuotaError(f"store: byte quota of {self.limits.max_store_bytes} would be exceeded")


# ---- Objects -------------------------------------------------------------------------------------------------


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _put_object(rootfd, data, usage, max_bytes):
    if len(data) > max_bytes:
        raise ArchiveQuotaError(f"object: {len(data)} bytes exceeds the {max_bytes}-byte limit")
    digest = _sha(data)
    shard = _object_dir(rootfd, digest, create=True)
    try:
        with _store_lock(rootfd):
            return _publish(shard, digest, data, max_bytes, usage.reserve)
    finally:
        os.close(shard)


def _get_object(rootfd, digest, max_bytes, size=None):
    """Read and re-hash one object. Raises the typed error that names what is wrong."""
    shard = _object_dir(rootfd, digest, create=False)
    try:
        data, nlink = _read_file(shard, digest, max_bytes, f"objects/sha256/{digest[:2]}/{digest}")
    finally:
        os.close(shard)
    if _sha(data) != digest:
        raise ArchiveCorruptError(f"object {digest}: bytes do not match the digest")
    if size is not None and len(data) != size:
        raise ArchiveCorruptError(f"object {digest}: size {len(data)} differs from the recorded {size}")
    return data, _anomalies(nlink)


def _item(name, fn):
    try:
        _, anomalies = fn()
        return ItemReport(name, STATUS_VERIFIED, "", anomalies)
    except ArchiveMissingError as exc:
        return ItemReport(name, STATUS_MISSING, str(exc))
    except ArchiveCorruptError as exc:
        return ItemReport(name, STATUS_CORRUPT, str(exc))
    except ArchiveUnsafeError as exc:
        return ItemReport(name, STATUS_UNSAFE, str(exc))


def _report(items):
    items = tuple(items)
    worst = max((_SEVERITY[i.status] for i in items), default=0)
    return Report(next(k for k, v in _SEVERITY.items() if v == worst), items)


def read_object(root, sha256, max_bytes: Optional[int] = None, limits: Limits = DEFAULT_LIMITS) -> bytes:
    """Return the object's bytes after re-hashing them. Raises ArchiveMissing/Corrupt/UnsafeError otherwise."""
    _check_hex(sha256)
    rootfd = _open_root(root)
    try:
        return _get_object(rootfd, sha256, min(max_bytes or limits.max_object_bytes, limits.max_object_bytes))[0]
    finally:
        os.close(rootfd)


def check_object(root, sha256, size: Optional[int] = None, limits: Limits = DEFAULT_LIMITS) -> ItemReport:
    """Classify one object as verified, missing, corrupt or unsafe, re-hashing it on every call."""
    _check_hex(sha256)
    rootfd = _open_root(root)
    try:
        return _item(sha256, lambda: _get_object(rootfd, sha256, limits.max_object_bytes, size))
    finally:
        os.close(rootfd)


def put_object(root, data: bytes, max_bytes: Optional[int] = None, limits: Limits = DEFAULT_LIMITS) -> PutResult:
    """Store raw bytes under their SHA-256. Idempotent after a re-hash; never overwrites."""
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    rootfd = _open_root(root)
    try:
        return _put_object(rootfd, data, _Usage(rootfd, limits), min(max_bytes or limits.max_object_bytes, limits.max_object_bytes))
    finally:
        os.close(rootfd)


def delete_object(root, sha256):
    """Not implemented and fails closed: no automatic or manual deletion exists until references can be proven absent."""
    raise ArchiveRetentionError("deletion is not implemented: evidence objects are retained, and no dependency check exists yet")


# ---- Canonical archive manifest ------------------------------------------------------------------------------


def _strict_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_float(text):
    raise ValueError("floats are not allowed")


def _no_constant(text):
    raise ValueError("non-finite numbers are not allowed")


def _canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def entries_digest(entries: Iterable[Tuple[str, int, str]]) -> str:
    """Domain-separated, length-prefixed digest of the sorted entries. The preimage starts with the scheme tag."""
    parts = [DATASET_SCHEME + "\n"] + [f"{len(p)}:{p} {s} {h}\n" for p, s, h in entries]
    return _sha("".join(parts).encode("ascii"))


def check_entries(entries, allowed: Optional[Iterable[str]] = None, limits: Limits = DEFAULT_LIMITS) -> Tuple[Tuple[str, int, str], ...]:
    """Validate (path, size, sha256) entries. Raises ArchiveCorruptError and never normalizes input."""
    if not isinstance(entries, (list, tuple)) or not entries or len(entries) > limits.max_entries:
        raise ArchiveCorruptError(f"entries: must be a list of 1 to {limits.max_entries} items")
    out, seen = [], {}
    for entry in entries:
        if not (isinstance(entry, (list, tuple)) and len(entry) == 3):
            raise ArchiveCorruptError("entries: each entry must be (path, size, sha256)")
        path, size, digest = entry
        if not isinstance(path, str) or not path.isascii():
            raise ArchiveCorruptError(f"entries: path is not ASCII text: {path!r}")
        key = unicodedata.normalize("NFKC", path).casefold()
        if key in seen:
            raise ArchiveCorruptError(f"entries: duplicate or case/normalization collision: {path!r}")
        seen[key] = path
        if path.startswith("/") or "\\" in path or "\0" in path or ".." in path.split("/") or "" in path.split("/") or "." in path.split("/"):
            raise ArchiveCorruptError(f"entries: unsafe path: {path!r}")
        if not _PATH.fullmatch(path):
            raise ArchiveCorruptError(f"entries: path is not canonical: {path!r}")
        if type(size) is not int or size < 0:
            raise ArchiveCorruptError(f"entries: size must be a non-negative integer: {path}")
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            raise ArchiveCorruptError(f"entries: sha256 must be 64 lowercase hex digits: {path}")
        out.append((path, size, digest))
    paths = [p.encode("ascii") for p, _, _ in out]
    if paths != sorted(paths):
        raise ArchiveCorruptError("entries: paths must be sorted bytewise")
    if allowed is not None and [p for p, _, _ in out] != sorted(allowed):
        raise ArchiveCorruptError("entries: inventory differs from the expected files")
    return tuple(out)


def encode_dataset_manifest(bundle_manifest_sha256: str, with_funding: bool, entries) -> bytes:
    entries = check_entries(entries, allowed=_expected_names(with_funding))
    by_name = {p: (s, h) for p, s, h in entries}
    if by_name["manifest.json"][1] != bundle_manifest_sha256:
        raise ArchiveCorruptError("manifest: bundle_manifest_sha256 differs from the manifest.json entry")
    return _canonical({
        "kind": DATASET_KIND, "format_version": FORMAT_VERSION, "scheme": DATASET_SCHEME, "statement": STATEMENT,
        "bundle_manifest_sha256": bundle_manifest_sha256, "with_funding": with_funding,
        "entries": [{"path": p, "size": s, "sha256": h} for p, s, h in entries],
        "entries_digest": entries_digest(entries)})


def _expected_names(with_funding):
    return ("candles.csv", "manifest.json", "sources.json") + (("funding.csv",) if with_funding else ())


def decode_dataset_manifest(data: bytes, limits: Limits = DEFAULT_LIMITS) -> dict:
    """Strictly decode and re-derive one archive manifest. Raises ArchiveCorruptError for anything non-canonical."""
    if not isinstance(data, bytes) or len(data) > limits.max_manifest_bytes:
        raise ArchiveCorruptError(f"manifest: larger than the {limits.max_manifest_bytes}-byte limit")
    try:
        value = json.loads(data.decode("ascii"), object_pairs_hook=_strict_object, parse_float=_no_float, parse_constant=_no_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ArchiveCorruptError("manifest: not strict ASCII JSON") from None
    expected_keys = {"kind", "format_version", "scheme", "statement", "bundle_manifest_sha256", "with_funding", "entries", "entries_digest"}
    if not isinstance(value, dict) or set(value) != expected_keys:
        raise ArchiveCorruptError("manifest: unexpected or missing fields")
    if value["kind"] != DATASET_KIND or value["scheme"] != DATASET_SCHEME or value["statement"] != STATEMENT \
            or type(value["format_version"]) is not int or value["format_version"] != FORMAT_VERSION:
        raise ArchiveCorruptError("manifest: wrong kind, scheme, version or statement")
    if type(value["with_funding"]) is not bool or not isinstance(value["bundle_manifest_sha256"], str):
        raise ArchiveCorruptError("manifest: bad with_funding or bundle digest")
    raw = value["entries"]
    if not isinstance(raw, list) or not all(isinstance(e, dict) and set(e) == {"path", "size", "sha256"} for e in raw):
        raise ArchiveCorruptError("manifest: malformed entries")
    entries = check_entries([(e["path"], e["size"], e["sha256"]) for e in raw], allowed=_expected_names(value["with_funding"]), limits=limits)
    if value["entries_digest"] != entries_digest(entries):
        raise ArchiveCorruptError("manifest: entries_digest does not match the entries")
    if data != encode_dataset_manifest(value["bundle_manifest_sha256"], value["with_funding"], entries):
        raise ArchiveCorruptError("manifest: bytes are not the canonical encoding")
    return {"bundle_manifest_sha256": value["bundle_manifest_sha256"], "with_funding": value["with_funding"], "entries": entries}


# ---- Source preservation -------------------------------------------------------------------------------------


def _source_root_fd(source_root):
    if source_root is None:
        return _open_root(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))
    return _open_root(source_root)


def _read_source(rootfd, rel):
    """Read one canonical repository-relative source path under scripts/, refusing every symlink on the way."""
    if not isinstance(rel, str) or not rel.isascii() or not _engine._PATH_RE.fullmatch(rel):
        raise ArchiveUnsafeError(f"source path is not canonical: {rel!r}")
    *dirs, leaf = rel.split("/")
    fds = []
    try:
        cur = rootfd
        for part in dirs:
            cur = _open_dir(cur, part, f"source {rel}")
            fds.append(cur)
        data, _ = _read_file(cur, leaf, MAX_SOURCE_FILE_BYTES, f"source {rel}")
        return data
    finally:
        for fd in fds:
            os.close(fd)


def store_sources(root, source_root=None, limits: Limits = DEFAULT_LIMITS) -> SourceArchive:
    """Preserve ENGINE_SOURCE_PATHS plus STORAGE_SOURCE_PATHS as objects. Returns the three separate identities.

    `source_root` is the scripts/ directory to read (default: this checkout). Only the listed files are read.
    """
    paths = sorted(set(_engine.ENGINE_SOURCE_PATHS) | set(_engine.STORAGE_SOURCE_PATHS))
    if len(paths) > limits.max_entries:
        raise ArchiveQuotaError("sources: more files than the entry limit")
    srcfd = _source_root_fd(source_root)
    try:
        files = {rel: _read_source(srcfd, rel) for rel in paths}
    finally:
        os.close(srcfd)
    if sum(map(len, files.values())) > limits.max_bundle_bytes:
        raise ArchiveQuotaError("sources: larger than the bundle byte limit")
    rootfd = _open_root(root)
    try:
        usage = _Usage(rootfd, limits)
        puts = tuple(_put_object(rootfd, files[rel], usage, min(MAX_SOURCE_FILE_BYTES, limits.max_object_bytes)) for rel in paths)
    finally:
        os.close(rootfd)

    def entries(selected):
        return _engine.check_source_entries([(p, _sha(files[p])) for p in sorted(selected)])

    engine_e, loader_e, storage_e = entries(_engine.ENGINE_SOURCE_PATHS), entries(_engine.LOADER_SOURCE_PATHS), entries(_engine.STORAGE_SOURCE_PATHS)
    return SourceArchive(
        engine_e, _engine.source_manifest_digest(_engine.ENGINE_SCHEME, engine_e),
        loader_e, _engine.source_manifest_digest(_engine.LOADER_SCHEME, loader_e),
        storage_e, _engine.source_manifest_digest(_engine.STORAGE_SCHEME, storage_e), puts)


def verify_sources(root, entries, limits: Limits = DEFAULT_LIMITS) -> Report:
    """Re-hash every object named by (path, sha256) source entries, e.g. a record's engine or storage list."""
    try:
        entries = _engine.check_source_entries(entries)
    except ValueError as exc:
        raise ArchiveCorruptError(f"sources: {exc}") from None
    if not entries or len(entries) > limits.max_entries:
        raise ArchiveCorruptError(f"sources: must list 1 to {limits.max_entries} entries")
    rootfd = _open_root(root)
    try:
        cap = min(MAX_SOURCE_FILE_BYTES, limits.max_object_bytes)
        return _report(_item(path, lambda d=digest: _get_object(rootfd, d, cap)) for path, digest in entries)
    finally:
        os.close(rootfd)


# ---- Dataset preservation ------------------------------------------------------------------------------------


def _dataset_limit(name, limits):
    return min(FILE_LIMITS[name], limits.max_object_bytes)


def store_dataset(root, bundle_dir, limits: Limits = DEFAULT_LIMITS) -> DatasetArchive:
    """Preserve one complete, verified bundle: three files, or four iff its own manifest includes funding.csv.

    The bundle must pass the existing offline loader (replay, exact inventory, size and row limits). The bytes
    stored are the bytes that replay verification returned, cross-checked against the loader's provenance. The
    archive manifest is published last, only after every object is published and verified.
    """
    bundle_dir = Path(bundle_dir)
    try:
        loaded = load_dataset(bundle_dir)
        manifest, files = core.read_verified_bundle(bundle_dir, FILE_LIMITS)
    except (DatasetError, core.BundleError) as exc:
        raise ArchiveCorruptError(f"bundle: not a complete verified bundle: {exc}") from None
    except OSError as exc:
        raise ArchiveCorruptError(f"bundle: cannot be read: {type(exc).__name__}") from None
    with_funding = loaded.provenance.funding_requested
    if set(files) != set(_expected_names(with_funding)):
        raise ArchiveCorruptError("bundle: inventory differs from its own manifest")
    declared = manifest.get("files")
    if not isinstance(declared, dict) or set(declared) != set(files) - {"manifest.json"}:
        raise ArchiveCorruptError("bundle: manifest.json does not list exactly the evidence files")
    entries = []
    for name in sorted(files, key=lambda n: n.encode("ascii")):
        data = files[name]
        if len(data) > _dataset_limit(name, limits):
            raise ArchiveQuotaError(f"bundle: {name} exceeds its {_dataset_limit(name, limits)}-byte limit")
        if name != "manifest.json" and declared[name] != {"sha256": _sha(data), "bytes": len(data)}:
            raise ArchiveCorruptError(f"bundle: {name} differs from its manifest entry")
        entries.append((name, len(data), _sha(data)))
    bundle_digest = _sha(files["manifest.json"])
    if bundle_digest != loaded.provenance.manifest_sha256 or {f.name: (f.sha256, f.bytes) for f in loaded.provenance.files} \
            != {n: (h, s) for n, s, h in entries}:
        raise ArchiveCorruptError("bundle: files changed between the loader check and the archive read")
    if sum(s for _, s, _ in entries) > limits.max_bundle_bytes:
        raise ArchiveQuotaError("bundle: larger than the bundle byte limit")
    data = encode_dataset_manifest(bundle_digest, with_funding, entries)
    if len(data) > limits.max_manifest_bytes:
        raise ArchiveQuotaError("manifest: larger than the manifest byte limit")

    rootfd = _open_root(root)
    try:
        datasets = _open_dir(rootfd, "datasets", "datasets", create=True)  # checked before any object is written
        try:
            usage = _Usage(rootfd, limits)
            puts = tuple(_put_object(rootfd, files[n], usage, _dataset_limit(n, limits)) for n, _, _ in entries)
            for n, s, h in entries:  # every referenced object must verify before the manifest becomes visible
                _get_object(rootfd, h, _dataset_limit(n, limits), s)
            with _store_lock(rootfd):
                outcome = _publish(datasets, bundle_digest + ".json", data, limits.max_manifest_bytes, usage.reserve)
        finally:
            os.close(datasets)
    finally:
        os.close(rootfd)
    report = verify_dataset(root, bundle_digest, limits)
    if not report.verified:
        raise ArchiveCorruptError(f"dataset {bundle_digest}: read-back verification failed: {report.status}")
    return DatasetArchive(bundle_digest, with_funding, tuple(entries), outcome, puts)


def _load_dataset_manifest(rootfd, bundle_digest, limits):
    _check_hex(bundle_digest, "bundle manifest sha256")
    datasets = _open_dir(rootfd, "datasets", "datasets")
    try:
        data, nlink = _read_file(datasets, bundle_digest + ".json", limits.max_manifest_bytes, f"datasets/{bundle_digest}.json")
    finally:
        os.close(datasets)
    return decode_dataset_manifest(data, limits), _anomalies(nlink)


def _dataset_files(rootfd, bundle_digest, limits):
    decoded, anomalies = _load_dataset_manifest(rootfd, bundle_digest, limits)
    entries = decoded["entries"]
    by_name = {p: (s, h) for p, s, h in entries}
    if by_name["manifest.json"][1] != bundle_digest:
        raise ArchiveCorruptError("manifest: named by one bundle digest but lists another manifest.json")
    files = {}
    for path, size, digest in entries:
        files[path] = _get_object(rootfd, digest, _dataset_limit(path, limits), size)[0]
    try:
        bundle = json.loads(files["manifest.json"].decode("utf-8"), object_pairs_hook=_strict_object, parse_float=_no_float, parse_constant=_no_constant)
        declared, with_funding = bundle["files"], bundle["parameters"]["with_funding"]
    except (UnicodeError, ValueError, RecursionError, KeyError, TypeError):
        raise ArchiveCorruptError("bundle manifest.json is not usable") from None
    if with_funding is not decoded["with_funding"] or not isinstance(declared, dict) or set(declared) != set(files) - {"manifest.json"}:
        raise ArchiveCorruptError("archive inventory differs from the bundle's own manifest.json")
    for name, entry in declared.items():
        if entry != {"sha256": by_name[name][1], "bytes": by_name[name][0]}:
            raise ArchiveCorruptError(f"archive entry {name} differs from the bundle's own manifest.json")
    return files, anomalies


def verify_dataset(root, bundle_manifest_sha256, limits: Limits = DEFAULT_LIMITS) -> Report:
    """Re-verify an archived bundle: manifest, exact inventory, every object re-hashed, cross-check with manifest.json.

    Reports per item (the archive manifest and each entry) as verified, missing, corrupt or unsafe. The archive is
    byte-preserved only; this does not replay the bundle and does not prove authenticity.
    """
    _check_hex(bundle_manifest_sha256, "bundle manifest sha256")
    rootfd = _open_root(root)
    try:
        label = f"datasets/{bundle_manifest_sha256}.json"
        head = _item(label, lambda: _load_dataset_manifest(rootfd, bundle_manifest_sha256, limits))
        if head.status != STATUS_VERIFIED:
            return _report([head])
        decoded, _ = _load_dataset_manifest(rootfd, bundle_manifest_sha256, limits)
        items = [head] + [_item(p, lambda s=s, h=h, p=p: _get_object(rootfd, h, _dataset_limit(p, limits), s)) for p, s, h in decoded["entries"]]
        if all(i.status == STATUS_VERIFIED for i in items):
            items.append(_item("inventory", lambda: (_dataset_files(rootfd, bundle_manifest_sha256, limits), ())))
        return _report(items)
    finally:
        os.close(rootfd)


def read_dataset_files(root, bundle_manifest_sha256, limits: Limits = DEFAULT_LIMITS) -> Dict[str, bytes]:
    """Return {file name: exact bytes} for a fully verified archive. Raises the typed error otherwise."""
    rootfd = _open_root(root)
    try:
        return _dataset_files(rootfd, bundle_manifest_sha256, limits)[0]
    finally:
        os.close(rootfd)
