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
the window (``O_NOFOLLOW`` where available, then ``fstat`` identity compared
with the earlier ``lstat``) but cannot close it. Symlink and special-file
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


def _lstat(p: str) -> os.stat_result:
    try:
        return os.lstat(p)
    except FileNotFoundError:
        raise SourceIdentityError("missing: %s" % (p,)) from None
    except OSError as exc:
        raise SourceIdentityError("cannot stat %s: %s" % (p, exc)) from None


def _hash_file(root: str, rel: str) -> Tuple[str, int]:
    cur = root
    parts = rel.split("/")
    for i, seg in enumerate(parts):
        cur = os.path.join(cur, seg)
        st = _lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            raise SourceIdentityError("symlink in path refused: %s" % (rel,))
        last = i == len(parts) - 1
        if last and not stat.S_ISREG(st.st_mode):
            raise SourceIdentityError("not a regular file: %s" % (rel,))
        if not last and not stat.S_ISDIR(st.st_mode):
            raise SourceIdentityError("not a directory: %s" % (cur,))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(cur, flags)
    except OSError as exc:
        raise SourceIdentityError("cannot open %s: %s" % (rel, exc)) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (
            st.st_dev,
            st.st_ino,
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
    root_st = _lstat(root)
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise SourceIdentityError("root must be a real directory")
    paths = [check_relative_path(p) for p in rel_paths]
    if not paths:
        raise SourceIdentityError("empty path list refused")
    if len(set(paths)) != len(paths):
        raise SourceIdentityError("duplicate path refused")
    entries = []
    for p in sorted(paths, key=lambda s: s.encode("utf-8")):
        digest, size = _hash_file(root, p)
        entries.append(ManifestEntry(p, digest, size))
    body = "".join("%s %d %s\n" % (e.sha256, e.size, e.path) for e in entries)
    manifest_bytes = body.encode("ascii")
    digest = hashlib.sha256(DOMAIN + b"\x00" + manifest_bytes).hexdigest()
    return SourceManifest(SCHEME, tuple(entries), manifest_bytes, digest)
