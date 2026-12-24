"""Tests for stage4_source_identity using only temporary synthetic trees."""

import hashlib
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import stage4_source_identity as si  # noqa: E402


def _write(root, rel, data):
    p = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


class SourceIdentityTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = os.path.join(self._td.name, "scripts")
        os.mkdir(self.root)
        _write(self.root, "a.py", b"alpha\r\n")
        _write(self.root, "sub/b.py", b"beta")

    def test_recipe_and_known_answer(self):
        m = si.build_manifest(self.root, ["sub/b.py", "a.py"])
        ha = hashlib.sha256(b"alpha\r\n").hexdigest()
        hb = hashlib.sha256(b"beta").hexdigest()
        body = ("%s 7 a.py\n%s 4 sub/b.py\n" % (ha, hb)).encode("ascii")
        self.assertEqual(m.manifest_bytes, body)
        want = hashlib.sha256(
            b"hypergrok.s4.source-manifest.v1\x00" + body
        ).hexdigest()
        self.assertEqual(m.digest, want)
        self.assertEqual([e.path for e in m.entries], ["a.py", "sub/b.py"])
        self.assertEqual(m.scheme, si.SCHEME)

    def test_order_independent_and_content_sensitive(self):
        d1 = si.build_manifest(self.root, ["a.py", "sub/b.py"]).digest
        d2 = si.build_manifest(self.root, ["sub/b.py", "a.py"]).digest
        self.assertEqual(d1, d2)
        _write(self.root, "a.py", b"alpha\n")  # no content normalisation
        self.assertNotEqual(si.build_manifest(self.root, ["a.py", "sub/b.py"]).digest, d1)

    def test_domain_separation(self):
        m = si.build_manifest(self.root, ["a.py"])
        self.assertNotEqual(m.digest, hashlib.sha256(m.manifest_bytes).hexdigest())

    def test_missing_file(self):
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["nope.py"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(os.path.join(self.root, "absent"), ["a.py"])

    def test_bad_paths(self):
        bad = [
            "/etc/passwd", "../x.py", "sub/../a.py", "./a.py", "a//b.py",
            "sub/", "", "a b.py", "a\\b.py", "a\nb.py", "a\x00b.py",
            "é.py", "..", ".", 5, None, b"a.py",
        ]
        for p in bad:
            with self.subTest(p=p), self.assertRaises(si.SourceIdentityError):
                si.build_manifest(self.root, [p])

    def test_duplicates_and_empty(self):
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["a.py", "a.py"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, [])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, "a.py")

    def test_directory_is_not_a_file(self):
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["sub"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["a.py/x"])

    def test_symlinks_refused(self):
        outside = os.path.join(self._td.name, "outside.py")
        with open(outside, "wb") as f:
            f.write(b"x")
        try:
            os.symlink(outside, os.path.join(self.root, "link.py"))
            os.symlink(self.root, os.path.join(self._td.name, "rootlink"))
            os.symlink(os.path.join(self.root, "sub"), os.path.join(self.root, "dlink"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unsupported")
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["link.py"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["dlink/b.py"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(os.path.join(self._td.name, "rootlink"), ["a.py"])

    def test_non_regular_file(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unsupported")
        os.mkfifo(os.path.join(self.root, "fifo.py"))
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["fifo.py"])

    def test_root_must_be_directory(self):
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(os.path.join(self.root, "a.py"), ["a.py"])
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest("", ["a.py"])

    def test_root_containment(self):
        _write(self._td.name, "sibling.py", b"s")
        for p in ("../sibling.py", "sub/../../sibling.py"):
            with self.assertRaises(si.SourceIdentityError):
                si.build_manifest(self.root, [p])

    def test_fails_closed_without_capabilities(self):
        with mock.patch.object(si, "_have_capabilities", return_value=False):
            with self.assertRaises(si.SourceIdentityError):
                si.build_manifest(self.root, ["a.py"])
        with mock.patch.object(si.os, "supports_dir_fd", set()):
            self.assertFalse(si._have_capabilities())
            with self.assertRaises(si.SourceIdentityError):
                si.build_manifest(self.root, ["a.py"])

    def test_walk_uses_pinned_root_descriptor(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            moved = self.root + "_moved"
            os.rename(self.root, moved)
            other = self.root
            os.mkdir(other)
            _write(other, "a.py", b"EVIL")
            digest, size = si._hash_file(fd, "a.py")
        finally:
            os.close(fd)
        self.assertEqual(digest, hashlib.sha256(b"alpha\r\n").hexdigest())
        self.assertEqual(size, 7)

    def test_intermediate_symlink_dir_refused(self):
        try:
            os.symlink(os.path.join(self.root, "sub"), os.path.join(self.root, "dl"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unsupported")
        with self.assertRaises(si.SourceIdentityError):
            si.build_manifest(self.root, ["dl/b.py"])

    def test_final_symlink_and_dangling_refused(self):
        try:
            os.symlink("a.py", os.path.join(self.root, "fl.py"))
            os.symlink("nowhere", os.path.join(self.root, "dangling.py"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unsupported")
        for p in ("fl.py", "dangling.py"):
            with self.subTest(p=p), self.assertRaises(si.SourceIdentityError):
                si.build_manifest(self.root, [p])

    def test_fifo_refused_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unsupported")
        os.mkfifo(os.path.join(self.root, "q.py"))
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(si.SourceIdentityError):
                si._hash_file(fd, "q.py")
        finally:
            os.close(fd)

    def test_identity_mismatch_refused(self):
        real = os.stat

        def fake(name, *a, **k):
            r = real(name, *a, **k)
            return SimpleNamespace(
                st_mode=r.st_mode, st_dev=r.st_dev, st_ino=r.st_ino + 1
            )

        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(si.os, "stat", fake):
                with self.assertRaises(si.SourceIdentityError):
                    si._hash_file(fd, "a.py")
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
