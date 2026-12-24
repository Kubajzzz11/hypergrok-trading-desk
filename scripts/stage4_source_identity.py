"""Stage 4 source-manifest primitive (S4-3c-0).

This module is a deterministic hashing primitive ONLY. It is not a verifier,
does not resolve imports, does not inspect loaded modules, does not sandbox
anything, and registers nothing (no R0 registry entry is produced or implied).

Inputs: a caller-supplied ``root`` directory and an explicit list of relative
source paths below it. Nothing is discovered, followed or imported.

Path rules (each violation raises ``SourceIdentityError``): a path is a ``str``
of POSIX segments joined by ``/``; each segment matches ``[A-Za-z0-9._-]+`` and
is not ``.`` or ``..``; no leading, trailing or doubled ``/``; ASCII only; no
backslash, NUL, space, tab or newline; duplicates are rejected, never merged.

File rules: every path component below ``root`` must be a real directory (not
a symlink) and the final component a regular file (not a symlink, FIFO,
device or directory). ``root`` itself must be an existing real directory and
not a symlink. Missing files are an error.

Manifest bytes (version tag ``SCHEME``): entries sorted by the UTF-8 bytes of
the path, then for each entry one line
``<sha256-hex of exact file bytes> <decimal size> <path>\\n``
(single ASCII spaces; lowercase hex). File contents are hashed exactly as
stored: no newline, encoding or whitespace normalisation.

Digest: ``sha256(DOMAIN + b"\\x00" + manifest_bytes)`` as lowercase hex, where
``DOMAIN = SCHEME`` encoded as ASCII. The digest therefore cannot collide with
a bare file hash or a digest made under a different scheme tag.

Threat model and limits (stated honestly): this detects accidental or
after-the-fact drift in the listed files' bytes. It does NOT prove that the
listed files are the code that actually ran, that the list is complete, or
that imports resolve to these files. A concurrent writer can swap a file or
directory between the checks and the read (TOCTOU); the implementation narrows
the window (root pinned by descriptor; every component opened relative to the
parent descriptor with ``O_NOFOLLOW``, directories with ``O_DIRECTORY``; the
final ``fstat`` identity is compared with the earlier no-follow ``stat``;
build fails closed if these capabilities are missing) but cannot close it. Symlink and special-file
refusal depends on OS semantics. Import-resolution enforcement and trusted
verifier registration remain separate, unsolved prerequisites.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from typing import Iterable, Tuple

SCHEME = "hypergrok.s4.source-manifest.v1"
DOMAIN = SCHEME.encode("ascii")

_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")
_CHUNK = 1 << 16


class SourceIdentityError(ValueError):
    """Raised for any input or filesystem condition that fails closed."""


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class SourceManifest:
    scheme: str
    entries: Tuple[ManifestEntry, ...]
    manifest_bytes: bytes
    digest: str


def check_relative_path(path: object) -> str:
    """Return ``path`` if canonical, else raise ``SourceIdentityError``."""
    if not isinstance(path, str) or not path:
        raise SourceIdentityError("path must be a non-empty str")
    if not path.isascii():
        raise SourceIdentityError("path must be ASCII: %r" % (path,))
    if path.startswith("/"):
        raise SourceIdentityError("absolute path refused: %r" % (path,))
    for seg in path.split("/"):
        if seg in ("", ".", ".."):
            raise SourceIdentityError("non-canonical path: %r" % (path,))
        if _SEGMENT_RE.fullmatch(seg) is None:
            raise SourceIdentityError("invalid path segment in %r" % (path,))
    return path


def _have_capabilities() -> bool:
    """True only if the descriptor-relative walk is fully supported here."""
    for name in ("O_DIRECTORY", "O_NOFOLLOW"):
        if not hasattr(os, name):
            return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
    )


def _lstat(p: str) -> os.stat_result:
    try:
        return os.lstat(p)
    except FileNotFoundError:
        raise SourceIdentityError("missing: %s" % (p,)) from None
    except OSError as exc:
        raise SourceIdentityError("cannot stat %s: %s" % (p, exc)) from None


def _open_dir(name: str, dir_fd: int | None, label: str) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if dir_fd is None:
            fd = os.open(name, flags)
        else:
            fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise SourceIdentityError("missing: %s" % (label,)) from None
    except OSError as exc:
        raise SourceIdentityError(
            "cannot open directory %s (symlink or not a directory): %s" % (label, exc)
        ) from None
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise SourceIdentityError("not a directory: %s" % (label,))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _hash_file(root_fd: int, rel: str) -> Tuple[str, int]:
    """Hash ``rel`` by walking from the pinned ``root_fd`` descriptor-relative."""
    parts = rel.split("/")
    cur = os.dup(root_fd)
    try:
        for seg in parts[:-1]:
            nxt = _open_dir(seg, cur, rel)
            os.close(cur)
            cur = nxt
        name = parts[-1]
        try:
            pre = os.stat(name, dir_fd=cur, follow_symlinks=False)
        except FileNotFoundError:
            raise SourceIdentityError("missing: %s" % (rel,)) from None
        except OSError as exc:
            raise SourceIdentityError("cannot stat %s: %s" % (rel, exc)) from None
        if stat.S_ISLNK(pre.st_mode):
            raise SourceIdentityError("symlink in path refused: %s" % (rel,))
        if not stat.S_ISREG(pre.st_mode):
            raise SourceIdentityError("not a regular file: %s" % (rel,))
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(name, flags, dir_fd=cur)
        except OSError as exc:
            raise SourceIdentityError("cannot open %s: %s" % (rel, exc)) from None
    finally:
        os.close(cur)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (
            pre.st_dev,
            pre.st_ino,
        ):
            raise SourceIdentityError("file changed or not regular: %s" % (rel,))
        h = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, _CHUNK)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    return h.hexdigest(), size


def build_manifest(root: str, rel_paths: Iterable[str]) -> SourceManifest:
    """Build the version-tagged manifest for ``rel_paths`` under ``root``."""
    if not isinstance(root, str) or not root:
        raise SourceIdentityError("root must be a non-empty str")
    if isinstance(rel_paths, (str, bytes)):
        raise SourceIdentityError("rel_paths must be an iterable of str")
    if not _have_capabilities():
        raise SourceIdentityError(
            "required descriptor-relative capabilities unavailable; failing closed"
        )
    root_st = _lstat(root)
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise SourceIdentityError("root must be a real directory")
    paths = [check_relative_path(p) for p in rel_paths]
    if not paths:
        raise SourceIdentityError("empty path list refused")
    if len(set(paths)) != len(paths):
        raise SourceIdentityError("duplicate path refused")
    entries = []
    root_fd = _open_dir(root, None, "root")
    try:
        fst = os.fstat(root_fd)
        if (fst.st_dev, fst.st_ino) != (root_st.st_dev, root_st.st_ino):
            raise SourceIdentityError("root changed during pinning")
        for p in sorted(paths, key=lambda s: s.encode("utf-8")):
            digest, size = _hash_file(root_fd, p)
            entries.append(ManifestEntry(p, digest, size))
    finally:
        os.close(root_fd)
    body = "".join("%s %d %s\n" % (e.sha256, e.size, e.path) for e in entries)
    manifest_bytes = body.encode("ascii")
    digest = hashlib.sha256(DOMAIN + b"\x00" + manifest_bytes).hexdigest()
    return SourceManifest(SCHEME, tuple(entries), manifest_bytes, digest)
