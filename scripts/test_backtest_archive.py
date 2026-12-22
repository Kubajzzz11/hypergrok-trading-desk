#!/usr/bin/env python3
"""Offline adversarial tests for the Stage 2 R2 content-addressed preservation store (backtest_archive).

Synthetic fixtures and temporary directories only. Nothing here touches the network, an exchange or a run
record. The store is L1 (byte preservation) evidence: these tests prove nothing about replay or trading.
"""
import ast
import errno
import hashlib
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import backtest_archive as arc  # noqa: E402
import dataset_core as core  # noqa: E402
from backtest import engine as eng  # noqa: E402
from backtest import runstore  # noqa: E402
from backtest.dataset import FILE_LIMITS  # noqa: E402
from test_research_dataset import complete_reader, parameters, write_bundle  # noqa: E402

LINUX = sys.platform.startswith("linux")
REAL_FSYNC, REAL_OPEN, REAL_LINK, REAL_WRITE = os.fsync, os.open, os.link, os.write


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "store")
        os.mkdir(self.root)

    def bundle(self, with_funding=False):
        directory = tempfile.mkdtemp(dir=self.tmp.name)
        write_bundle(directory, parameters(with_funding=with_funding), complete_reader(funding=with_funding))
        return directory

    def store(self, with_funding=False):
        directory = self.bundle(with_funding)
        return directory, arc.store_dataset(self.root, directory)

    def obj(self, digest):
        return os.path.join(self.root, "objects", "sha256", digest[:2], digest)

    def manifest_path(self, digest):
        return os.path.join(self.root, "datasets", digest + ".json")

    def rewrite(self, path, data):
        with open(path, "wb") as handle:
            handle.write(data)


@unittest.skipUnless(LINUX, "the store supports Linux local filesystems only")
class RoundTripTest(Base):
    def test_source_closures_round_trip_with_separate_identities(self):
        s = arc.store_sources(self.root)
        engine_entries, engine_digest = eng._engine_sources()
        loader_entries, loader_digest = eng.loader_sources(engine_entries)
        storage_entries, storage_digest = eng.storage_sources()
        self.assertEqual((s.engine, s.engine_digest), (engine_entries, engine_digest))
        self.assertEqual((s.loader, s.loader_digest), (loader_entries, loader_digest))
        self.assertEqual((s.storage, s.storage_digest), (storage_entries, storage_digest))
        self.assertEqual(len({s.engine_digest, s.loader_digest, s.storage_digest}), 3)
        self.assertEqual(len(s.puts), 7)
        for path, digest in s.engine + s.storage:
            self.assertEqual(arc.read_object(self.root, digest), (Path(HERE) / path).read_bytes())
        for entries in (s.engine, s.loader, s.storage):
            self.assertTrue(arc.verify_sources(self.root, entries).verified)
        self.assertEqual(sorted(os.listdir(self.root)), [".archive.lock", "objects"])  # no archive manifest, no runs/ change

    def test_archive_module_is_not_part_of_any_source_identity(self):
        names = set(eng.ENGINE_SOURCE_PATHS) | set(eng.STORAGE_SOURCE_PATHS)
        self.assertNotIn("backtest_archive.py", names)
        self.assertEqual((runstore.FORMAT_VERSION, runstore.SUPPORTED_VERSIONS), (3, (1, 2, 3)))

    def test_three_and_four_file_bundles_round_trip_exactly(self):
        for with_funding, names in ((False, ["candles.csv", "manifest.json", "sources.json"]),
                                    (True, ["candles.csv", "funding.csv", "manifest.json", "sources.json"])):
            with self.subTest(with_funding=with_funding):
                directory, archive = self.store(with_funding)
                self.assertEqual([p for p, _, _ in archive.entries], names)
                self.assertEqual(archive.with_funding, with_funding)
                self.assertEqual(archive.manifest_outcome.outcome, arc.OUTCOME_PUBLISHED)
                files = arc.read_dataset_files(self.root, archive.bundle_manifest_sha256)
                self.assertEqual(sorted(files), names)
                for name, data in files.items():
                    self.assertEqual(data, (Path(directory) / name).read_bytes())
                self.assertEqual(archive.bundle_manifest_sha256, sha((Path(directory) / "manifest.json").read_bytes()))
                self.assertTrue(arc.verify_dataset(self.root, archive.bundle_manifest_sha256).verified)
                self.assertFalse(os.path.exists(os.path.join(self.root, "runs")))

    def test_manifest_is_deterministic_and_relocatable(self):
        directory, first = self.store()
        data = Path(self.manifest_path(first.bundle_manifest_sha256)).read_bytes()
        other = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(other)
        second = arc.store_dataset(other, directory)
        self.assertEqual(data, Path(os.path.join(other, "datasets", second.bundle_manifest_sha256 + ".json")).read_bytes())
        self.assertNotIn(self.tmp.name.encode(), data)
        moved = os.path.join(self.tmp.name, "moved")
        os.rename(self.root, moved)
        self.assertTrue(arc.verify_dataset(moved, first.bundle_manifest_sha256).verified)

    def test_dedup_and_idempotent_restore_rehash(self):
        directory, first = self.store()
        again = arc.store_dataset(self.root, directory)
        self.assertTrue(all(p.outcome == arc.OUTCOME_PRESENT for p in again.puts))
        self.assertEqual(again.manifest_outcome.outcome, arc.OUTCOME_PRESENT)
        data = b"shared bytes"
        self.assertEqual(arc.put_object(self.root, data).outcome, arc.OUTCOME_PUBLISHED)
        self.assertEqual(arc.put_object(self.root, data).outcome, arc.OUTCOME_PRESENT)
        self.assertEqual(sum(len(f) for _, _, f in os.walk(os.path.join(self.root, "objects"))), 4)

    def test_existing_object_with_other_bytes_is_never_overwritten(self):
        data = b"original"
        arc.put_object(self.root, data)
        path = self.obj(sha(data))
        self.rewrite(path, b"tampered")
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.put_object(self.root, data)
        self.assertEqual(Path(path).read_bytes(), b"tampered")
        self.assertEqual(arc.check_object(self.root, sha(data)).status, arc.STATUS_CORRUPT)

    def test_runs_directory_is_untouched(self):
        runs = os.path.join(self.root, "runs")
        os.mkdir(runs)
        Path(runs, "run-" + "0" * 32 + ".json").write_bytes(b"{}")
        self.store()
        arc.store_sources(self.root)
        self.assertEqual(os.listdir(runs), ["run-" + "0" * 32 + ".json"])


@unittest.skipUnless(LINUX, "Linux only")
class CorruptionTest(Base):
    def setUp(self):
        super().setUp()
        self.directory, self.archive = self.store(True)
        self.digest = self.archive.bundle_manifest_sha256
        self.entries = {p: (s, h) for p, s, h in self.archive.entries}

    def status(self):
        return arc.verify_dataset(self.root, self.digest)

    def test_one_byte_corruption_truncation_and_missing(self):
        size, h = self.entries["candles.csv"]
        path = self.obj(h)
        original = Path(path).read_bytes()
        self.rewrite(path, bytes([original[0] ^ 1]) + original[1:])
        self.assertEqual(self.status().status, arc.STATUS_CORRUPT)
        self.rewrite(path, original[:-1])
        report = self.status()
        self.assertEqual(report.status, arc.STATUS_CORRUPT)
        self.assertEqual([i.status for i in report.items if i.name == "candles.csv"], [arc.STATUS_CORRUPT])
        self.rewrite(path, original)
        self.assertTrue(self.status().verified)
        os.unlink(path)
        report = self.status()
        self.assertEqual(report.status, arc.STATUS_MISSING)
        self.assertNotEqual(report.status, arc.STATUS_VERIFIED)

    def test_missing_archive_manifest_and_unknown_digest(self):
        os.unlink(self.manifest_path(self.digest))
        self.assertEqual(self.status().status, arc.STATUS_MISSING)
        self.assertEqual(arc.verify_dataset(self.root, "f" * 64).status, arc.STATUS_MISSING)
        self.assertEqual(arc.check_object(self.root, "f" * 64).status, arc.STATUS_MISSING)

    def test_malformed_digests_are_refused_before_any_path_is_built(self):
        for bad in ("../" * 3 + "a" * 58, "A" * 64, "a" * 63, "a" * 64 + "\n", "", None, 5):
            with self.assertRaises(arc.ArchiveUnsafeError):
                arc.read_object(self.root, bad)
            with self.assertRaises(arc.ArchiveUnsafeError):
                arc.verify_dataset(self.root, bad)

    def tamper_manifest(self, mutate):
        value = json.loads(Path(self.manifest_path(self.digest)).read_bytes())
        mutate(value)
        self.rewrite(self.manifest_path(self.digest), json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        return self.status()

    def test_manifest_entry_tampering_is_detected(self):
        original = Path(self.manifest_path(self.digest)).read_bytes()

        def reset():
            self.rewrite(self.manifest_path(self.digest), original)

        mutations = {
            "missing entry": lambda v: v["entries"].pop(0),
            "extra entry": lambda v: v["entries"].append({"path": "zzz.csv", "size": 1, "sha256": "0" * 64}),
            "duplicate entry": lambda v: v["entries"].insert(1, dict(v["entries"][0])),
            "changed digest": lambda v: v["entries"][0].update(sha256="1" * 64),
            "changed size": lambda v: v["entries"][0].update(size=v["entries"][0]["size"] + 1),
            "changed entries_digest": lambda v: v.update(entries_digest="2" * 64),
            "changed bundle digest": lambda v: v.update(bundle_manifest_sha256="3" * 64),
            "wrong scheme": lambda v: v.update(scheme="hypergrok.archive.source.v1"),
            "extra field": lambda v: v.update(extra=1),
            "flipped with_funding": lambda v: v.update(with_funding=False),
        }
        for label, mutate in mutations.items():
            with self.subTest(label):
                self.assertEqual(self.tamper_manifest(mutate).status, arc.STATUS_CORRUPT)
                reset()
        self.assertTrue(self.status().verified)

    def test_noncanonical_manifest_bytes_are_refused(self):
        original = Path(self.manifest_path(self.digest)).read_bytes()
        for data in (original.rstrip(b"\n"), original.replace(b",", b", ", 1), b" " + original, original + b"\n", b"\xef\xbb\xbf" + original,
                     original.replace(b'"with_funding":true', b'"with_funding":1')):
            self.rewrite(self.manifest_path(self.digest), data)
            self.assertEqual(self.status().status, arc.STATUS_CORRUPT, data[:20])

    def test_hostile_manifests_oversized_deep_and_duplicate_keys(self):
        for data in (b"[" * 50000, b"x" * (arc.MAX_MANIFEST_BYTES + 1), b'{"kind":"a","kind":"b"}', b"NaN", b"1.5", b"\xff\xfe", b""):
            with self.assertRaises(arc.ArchiveCorruptError):
                arc.decode_dataset_manifest(data)
        self.rewrite(self.manifest_path(self.digest), b"[" * 50000)
        self.assertEqual(self.status().status, arc.STATUS_CORRUPT)

    def test_recomputed_manifest_tampering_is_a_documented_trust_limitation(self):
        files = arc.read_dataset_files(self.root, self.digest)
        forged = dict(files)
        forged["candles.csv"] = files["candles.csv"].replace(b"2000", b"3000", 1)
        self.assertNotEqual(forged["candles.csv"], files["candles.csv"])
        bundle = json.loads(files["manifest.json"])
        bundle["files"]["candles.csv"] = {"sha256": sha(forged["candles.csv"]), "bytes": len(forged["candles.csv"])}
        forged["manifest.json"] = core.json_bytes(bundle)
        entries = [(n, len(forged[n]), sha(forged[n])) for n in sorted(forged)]
        for data in forged.values():
            arc.put_object(self.root, data)
        forged_digest = sha(forged["manifest.json"])
        os.makedirs(os.path.join(self.root, "datasets"), exist_ok=True)
        self.rewrite(self.manifest_path(forged_digest), arc.encode_dataset_manifest(forged_digest, True, entries))
        # A writer who can rewrite objects and recompute every manifest produces an archive that verifies under
        # its own new name. SHA-256 consistency is not authenticity; only the original name still points at the original.
        self.assertTrue(arc.verify_dataset(self.root, forged_digest).verified)
        self.assertTrue(self.status().verified)
        self.assertNotEqual(forged_digest, self.digest)

    def test_inconsistent_rewrite_that_keeps_the_bundle_name_is_detected(self):
        files = arc.read_dataset_files(self.root, self.digest)
        evil = files["candles.csv"] + b"x"
        arc.put_object(self.root, evil)
        entries = [(p, s, h) for p, s, h in self.archive.entries]
        entries = [(p, len(evil), sha(evil)) if p == "candles.csv" else (p, s, h) for p, s, h in entries]
        self.rewrite(self.manifest_path(self.digest), arc.encode_dataset_manifest(self.digest, True, entries))
        report = self.status()
        self.assertEqual(report.status, arc.STATUS_CORRUPT)
        self.assertEqual(report.items[-1].name, "inventory")

    def test_extra_and_missing_bundle_files_are_refused_at_store_time(self):
        directory = self.bundle(False)
        Path(directory, "funding.csv").write_bytes(b"t\n")
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)
        directory = self.bundle(True)
        os.unlink(os.path.join(directory, "funding.csv"))
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)
        directory = self.bundle(False)
        Path(directory, "notes.txt").write_bytes(b"x")
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)
        directory = self.bundle(False)
        Path(directory, "candles.csv").write_bytes(Path(directory, "candles.csv").read_bytes() + b" ")
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)


@unittest.skipUnless(LINUX, "Linux only")
class PathRuleTest(Base):
    def entry(self, path, size=1, digest="a" * 64):
        return (path, size, digest)

    def test_unsafe_and_noncanonical_paths_are_rejected_never_normalized(self):
        for path in ("/abs.csv", "../x.csv", "a/../b.csv", "a\\b.csv", "café.csv", "Ａ.csv", "A.csv", "a//b.csv", "./a.csv", "a.csv/",
                     "a\0.csv", "a b.csv", "noext", ".hidden", "a/.csv", "", " a.csv"):
            with self.subTest(path=path), self.assertRaises(arc.ArchiveCorruptError):
                arc.check_entries([self.entry(path)])

    def test_duplicates_order_and_collisions(self):
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([self.entry("a.csv"), self.entry("a.csv")])
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([self.entry("b.csv"), self.entry("a.csv")])
        with self.assertRaisesRegex(arc.ArchiveCorruptError, "collision"):
            arc.check_entries([self.entry("a.csv"), self.entry("A.csv")])
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([self.entry("a.csv", digest="A" * 64)])
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([self.entry("a.csv", size=-1)])
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([self.entry("a.csv", size=True)])
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries([])
        self.assertEqual(arc.check_entries([self.entry("a.csv"), self.entry("b/c.csv")]), (self.entry("a.csv"), self.entry("b/c.csv")))

    def test_dataset_inventory_must_be_exact(self):
        good = [("candles.csv", 1, "a" * 64), ("manifest.json", 1, "b" * 64), ("sources.json", 1, "c" * 64)]
        arc.encode_dataset_manifest("b" * 64, False, good)
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.encode_dataset_manifest("b" * 64, True, good)  # funding requested but not listed
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.encode_dataset_manifest("b" * 64, False, good + [("funding.csv", 1, "d" * 64)])  # invented extra
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.encode_dataset_manifest("9" * 64, False, good)  # name does not match the manifest.json entry

    def test_entry_count_limit(self):
        many = [self.entry(f"f{i:02d}.csv") for i in range(arc.MAX_ENTRIES + 1)]
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries(many)
        self.assertEqual(len(arc.check_entries(many[:arc.MAX_ENTRIES])), arc.MAX_ENTRIES)
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.check_entries(many[:3], limits=arc.Limits(max_entries=2))


@unittest.skipUnless(LINUX, "Linux only")
class FilesystemSafetyTest(Base):
    def setUp(self):
        super().setUp()
        self.data = b"content addressed"
        self.digest = sha(self.data)
        arc.put_object(self.root, self.data)
        self.path = self.obj(self.digest)

    def test_symlinked_object_dangling_link_and_nonregular_files(self):
        target = os.path.join(self.tmp.name, "outside")
        Path(target).write_bytes(self.data)
        os.unlink(self.path)
        os.symlink(target, self.path)
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, self.data)
        self.assertTrue(os.path.islink(self.path))
        os.unlink(target)  # dangling
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, self.data)
        os.unlink(self.path)
        os.mkfifo(self.path)  # opening it for read would block if it were not refused first
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)
        os.unlink(self.path)
        os.mkdir(self.path)
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)

    def test_device_file_is_unsafe(self):
        os.unlink(self.path)
        try:
            os.mknod(self.path, stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except PermissionError:
            self.skipTest("creating a device node needs privileges")
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)

    def test_symlinked_directory_components(self):
        shard = os.path.dirname(self.path)
        moved = shard + "-real"
        os.rename(shard, moved)
        os.symlink(moved, shard)
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, self.data)
        os.unlink(shard)
        os.rename(moved, shard)
        objects = os.path.join(self.root, "objects")
        os.rename(objects, objects + "-real")
        os.symlink(objects + "-real", objects)
        self.assertEqual(arc.check_object(self.root, self.digest).status, arc.STATUS_UNSAFE)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, b"another")
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.store_sources(self.root)

    def test_symlinked_datasets_directory_is_refused(self):
        directory = self.bundle(False)
        real = os.path.join(self.tmp.name, "real-datasets")
        os.mkdir(real)
        os.symlink(real, os.path.join(self.root, "datasets"))
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.store_dataset(self.root, directory)
        self.assertEqual(os.listdir(real), [])

    def test_hard_link_anomaly_is_reported_not_failed(self):
        os.link(self.path, os.path.join(self.tmp.name, "second-name"))
        report = arc.check_object(self.root, self.digest)
        self.assertEqual(report.status, arc.STATUS_VERIFIED)
        self.assertEqual(report.anomalies, ("hard_link_count=2",))
        self.assertEqual(arc.put_object(self.root, self.data).anomalies, ("hard_link_count=2",))

    def test_oversized_existing_object_is_corrupt_not_read(self):
        self.rewrite(self.path, b"x" * 100)
        self.assertEqual(arc.check_object(self.root, self.digest, limits=arc.Limits(max_object_bytes=10)).status, arc.STATUS_CORRUPT)

    def test_source_tree_symlinks_are_refused(self):
        copy = os.path.join(self.tmp.name, "scripts")
        for rel in sorted(set(eng.ENGINE_SOURCE_PATHS) | set(eng.STORAGE_SOURCE_PATHS)):
            os.makedirs(os.path.dirname(os.path.join(copy, rel)), exist_ok=True)
            Path(copy, rel).write_bytes(Path(HERE, rel).read_bytes())
        arc.store_sources(self.root, copy)
        victim = os.path.join(copy, "dataset_core.py")
        os.rename(victim, victim + ".real")
        os.symlink(victim + ".real", victim)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.store_sources(self.root, copy)
        os.unlink(victim)
        os.rename(victim + ".real", victim)
        os.rename(os.path.join(copy, "backtest"), os.path.join(copy, "backtest-real"))
        os.symlink(os.path.join(copy, "backtest-real"), os.path.join(copy, "backtest"))
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.store_sources(self.root, copy)

    def test_modified_source_changes_only_its_own_identities(self):
        copy = os.path.join(self.tmp.name, "scripts")
        for rel in sorted(set(eng.ENGINE_SOURCE_PATHS) | set(eng.STORAGE_SOURCE_PATHS)):
            os.makedirs(os.path.dirname(os.path.join(copy, rel)), exist_ok=True)
            Path(copy, rel).write_bytes(Path(HERE, rel).read_bytes())
        base = arc.store_sources(self.root)
        Path(copy, "backtest", "runstore.py").write_bytes(Path(HERE, "backtest", "runstore.py").read_bytes() + b"\n#\n")
        changed = arc.store_sources(self.root, copy)
        self.assertEqual((changed.engine_digest, changed.loader_digest), (base.engine_digest, base.loader_digest))
        self.assertNotEqual(changed.storage_digest, base.storage_digest)

    def test_retention_never_deletes(self):
        with self.assertRaises(arc.ArchiveRetentionError):
            arc.delete_object(self.root, self.digest)
        self.assertTrue(os.path.exists(self.path))
        self.assertFalse(any(name in dir(arc) for name in ("collect_garbage", "gc", "prune", "cleanup")))


@unittest.skipUnless(LINUX, "Linux only")
class QuotaTest(Base):
    def test_per_object_limit_applies_before_any_write(self):
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.put_object(self.root, b"x" * 11, limits=arc.Limits(max_object_bytes=10))
        self.assertEqual(os.listdir(self.root), [])  # not even a directory was created
        self.assertEqual(arc.put_object(self.root, b"x" * 10, limits=arc.Limits(max_object_bytes=10)).size, 10)

    def test_store_byte_and_object_quotas(self):
        limits = arc.Limits(max_store_bytes=10, max_store_objects=100)
        arc.put_object(self.root, b"aaaaaa", limits=limits)
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.put_object(self.root, b"bbbbbb", limits=limits)
        self.assertEqual(arc.put_object(self.root, b"aaaaaa", limits=limits).outcome, arc.OUTCOME_PRESENT)  # no new bytes
        limits = arc.Limits(max_object_bytes=10, max_store_objects=2)
        arc.put_object(self.root, b"c", limits=limits)
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.put_object(self.root, b"d", limits=limits)

    def test_dataset_quotas_leave_no_manifest(self):
        directory = self.bundle(True)
        for limits in (arc.Limits(max_object_bytes=100), arc.Limits(max_bundle_bytes=100), arc.Limits(max_store_objects=2),
                       arc.Limits(max_store_bytes=100), arc.Limits(max_manifest_bytes=10), arc.Limits(max_store_objects=4)):
            with self.subTest(limits=limits), self.assertRaises(arc.ArchiveQuotaError):
                arc.store_dataset(self.root, directory, limits)
            self.assertFalse(os.path.exists(os.path.join(self.root, "datasets")) and os.listdir(os.path.join(self.root, "datasets")))

    def test_source_quotas(self):
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.store_sources(self.root, limits=arc.Limits(max_bundle_bytes=1000))
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.store_sources(self.root, limits=arc.Limits(max_entries=3))
        with self.assertRaises(arc.ArchiveQuotaError):
            arc.store_sources(self.root, limits=arc.Limits(max_store_objects=3))

    def test_dataset_loader_limits_and_inventory_are_reapplied(self):
        self.assertEqual({n: arc._dataset_limit(n, arc.DEFAULT_LIMITS) for n in FILE_LIMITS},
                         {"manifest.json": 1 << 20, "sources.json": 64 << 20, "candles.csv": 4 << 20, "funding.csv": 32 << 20})
        directory = self.bundle(False)
        Path(directory, "manifest.json").write_bytes(b" " * ((1 << 20) + 1))
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)
        directory = self.bundle(False)
        os.unlink(os.path.join(directory, "candles.csv"))
        with self.assertRaises(arc.ArchiveCorruptError):
            arc.store_dataset(self.root, directory)
        self.assertEqual(os.listdir(self.root), [])

    def test_limits_reject_nonpositive_values(self):
        for bad in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                arc.Limits(max_entries=bad)


@unittest.skipUnless(LINUX, "Linux only")
class RootTest(Base):
    def test_root_must_exist_and_is_never_created(self):
        missing = os.path.join(self.tmp.name, "absent")
        for call in (lambda: arc.put_object(missing, b"x"), lambda: arc.store_sources(missing), lambda: arc.check_object(missing, "a" * 64)):
            with self.assertRaises(arc.ArchiveRootError):
                call()
        self.assertFalse(os.path.exists(missing))

    def test_wrong_type_symlinked_and_malformed_roots(self):
        file_root = os.path.join(self.tmp.name, "file")
        Path(file_root).write_bytes(b"x")
        with self.assertRaises(arc.ArchiveRootError):
            arc.put_object(file_root, b"x")
        link = os.path.join(self.tmp.name, "link")
        os.symlink(self.root, link)
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(link, b"x")
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(os.path.join(link, "."), b"x")  # a symlinked component
        os.mkdir(os.path.join(self.root, "sub"))
        os.symlink(os.path.join(self.root, "sub"), os.path.join(self.root, "viasub"))
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(os.path.join(self.root, "viasub"), b"x")
        for bad in ("", "a\0b", None, 3, os.path.join(self.root, "..", "store")):
            with self.assertRaises((arc.ArchiveRootError, TypeError)):
                arc.put_object(bad, b"x")
        self.assertEqual(sorted(os.listdir(self.root)), ["sub", "viasub"])

    @unittest.skipIf(not LINUX or os.geteuid() == 0, "permission bits do not bind root")
    def test_permission_failures_fail_closed_and_publish_nothing(self):
        os.chmod(self.root, 0o500)
        self.addCleanup(os.chmod, self.root, 0o700)
        with self.assertRaises(arc.ArchiveIOError):
            arc.put_object(self.root, b"x")
        with self.assertRaises(arc.ArchiveIOError):
            arc.store_dataset(self.root, self.bundle(False))
        os.chmod(self.root, 0o700)
        self.assertEqual(os.listdir(self.root), [])
        arc.put_object(self.root, b"x")
        os.chmod(os.path.join(self.root, "objects"), 0)
        self.addCleanup(os.chmod, os.path.join(self.root, "objects"), 0o700)
        with self.assertRaises(arc.ArchiveIOError):
            arc.put_object(self.root, b"y")

    def test_unsupported_platforms_are_refused(self):
        for platform in ("win32", "darwin"):
            with patch.object(sys, "platform", platform), self.assertRaises(arc.ArchiveUnsupportedError):
                arc.put_object(self.root, b"x")


def dir_fsync_fails(real=REAL_FSYNC, skip=0):
    state = {"seen": 0}

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            state["seen"] += 1
            if state["seen"] > skip:
                raise OSError(errno.EIO, "injected")
        return real(fd)
    return fsync


@unittest.skipUnless(LINUX, "Linux only")
class FailureInjectionTest(Base):
    def assert_no_published_manifest(self):
        datasets = os.path.join(self.root, "datasets")
        self.assertEqual(os.listdir(datasets) if os.path.isdir(datasets) else [], [])

    def assert_no_temp_orphans(self):
        for base, _, names in os.walk(self.root):
            self.assertEqual([n for n in names if n.startswith(".tmp-")], [], base)

    def test_failures_before_publication_publish_nothing(self):
        data = b"inject"
        digest = sha(data)

        def open_fails(path, flags, *a, **k):
            if flags & os.O_EXCL:
                raise OSError(errno.ENOSPC, "injected")
            return REAL_OPEN(path, flags, *a, **k)

        def write_fails(fd, data):
            raise OSError(errno.ENOSPC, "injected")

        def file_fsync_fails(fd):
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "injected")
            return REAL_FSYNC(fd)

        def link_fails(*a, **k):
            raise OSError(errno.EIO, "injected")

        for label, target, replacement in (("create", "open", open_fails), ("write", "write", write_fails),
                                           ("file fsync", "fsync", file_fsync_fails), ("link", "link", link_fails)):
            with self.subTest(label), patch.object(os, target, replacement):
                with self.assertRaises(arc.ArchiveIOError):
                    arc.put_object(self.root, data)
            self.assertFalse(os.path.exists(self.obj(digest)), label)
            self.assert_no_temp_orphans()
        self.assertEqual(arc.check_object(self.root, digest).status, arc.STATUS_MISSING)
        self.assertEqual(arc.put_object(self.root, data).outcome, arc.OUTCOME_PUBLISHED)  # a clean retry works

    def test_link_unsupported_is_reported_as_unsupported(self):
        def link_fails(*a, **k):
            raise OSError(errno.EPERM, "injected")
        with patch.object(os, "link", link_fails), self.assertRaises(arc.ArchiveUnsupportedError):
            arc.put_object(self.root, b"x")

    def test_directory_fsync_failure_after_link_is_published_but_unconfirmed(self):
        data = b"durability"
        os.makedirs(os.path.dirname(self.obj(sha(data))))  # so the only directory fsync is the post-link one
        with patch.object(os, "fsync", dir_fsync_fails()):
            with self.assertRaises(arc.ArchiveUnconfirmedError) as caught:
                arc.put_object(self.root, data)
        self.assertEqual(caught.exception.published, sha(data))
        self.assertIn("durability is unconfirmed", str(caught.exception))
        self.assertEqual(Path(self.obj(sha(data))).read_bytes(), data)  # not rolled back
        self.assertEqual(arc.check_object(self.root, sha(data)).status, arc.STATUS_VERIFIED)
        self.assertEqual(arc.put_object(self.root, data).outcome, arc.OUTCOME_PRESENT)  # a retry confirms it

    def test_unconfirmed_object_blocks_the_dataset_manifest(self):
        directory = self.bundle(False)
        with patch.object(os, "fsync", dir_fsync_fails(skip=0)):
            with self.assertRaises((arc.ArchiveUnconfirmedError, arc.ArchiveIOError)):
                arc.store_dataset(self.root, directory)
        self.assert_no_published_manifest()

    def test_every_directory_fsync_failure_point_never_leaves_a_dangling_manifest(self):
        directory = self.bundle(True)
        raised = 0
        for skip in range(0, 14):
            root = os.path.join(self.tmp.name, f"store{skip}")
            os.mkdir(root)
            with patch.object(os, "fsync", dir_fsync_fails(skip=skip)):
                try:
                    archive = arc.store_dataset(root, directory)
                except (arc.ArchiveUnconfirmedError, arc.ArchiveIOError):
                    raised += 1
                    archive = None
            names = os.listdir(os.path.join(root, "datasets")) if os.path.isdir(os.path.join(root, "datasets")) else []
            self.assertLessEqual(len(names), 1)
            for name in names:  # any published manifest is complete: every object it names exists and verifies
                self.assertTrue(arc.verify_dataset(root, name[:-5]).verified, f"skip={skip}")
            if archive is not None:
                self.assertEqual(len(names), 1)
        self.assertGreater(raised, 5)

    def test_manifest_directory_fsync_failure_is_unconfirmed_but_verifies(self):
        directory = self.bundle(False)
        arc.store_dataset(self.root, directory)
        for name in os.listdir(os.path.join(self.root, "datasets")):
            os.unlink(os.path.join(self.root, "datasets", name))
        with patch.object(os, "fsync", dir_fsync_fails(skip=3)):  # three object directories confirm, the datasets one fails
            with self.assertRaises(arc.ArchiveUnconfirmedError) as caught:
                arc.store_dataset(self.root, directory)
        self.assertTrue(caught.exception.published.endswith(".json"))
        self.assertEqual(os.listdir(os.path.join(self.root, "datasets")), [caught.exception.published])  # not rolled back
        self.assertTrue(arc.verify_dataset(self.root, caught.exception.published[:-5]).verified)

    def test_read_back_mismatch_is_corruption_not_success(self):
        real = arc._read_file
        calls = []

        def lying(dirfd, name, max_bytes, label=None):
            calls.append(name)
            if len(calls) == 2:  # the read-back after publication
                return b"not what was written", 1
            return real(dirfd, name, max_bytes, label)

        with patch.object(arc, "_read_file", lying), self.assertRaises(arc.ArchiveCorruptError):
            arc.put_object(self.root, b"readback")

    def test_failure_on_a_later_object_leaves_only_harmless_unreferenced_objects(self):
        directory = self.bundle(True)
        count = {"n": 0}

        def link_fails_third(*a, **k):
            count["n"] += 1
            if count["n"] == 3:
                raise OSError(errno.EIO, "injected")
            return REAL_LINK(*a, **k)

        with patch.object(os, "link", link_fails_third), self.assertRaises(arc.ArchiveIOError):
            arc.store_dataset(self.root, directory)
        self.assert_no_published_manifest()
        self.assert_no_temp_orphans()
        again = arc.store_dataset(self.root, directory)  # recovery: earlier objects are re-hashed and reused
        self.assertEqual(sorted(p.outcome for p in again.puts), [arc.OUTCOME_PRESENT, arc.OUTCOME_PRESENT, arc.OUTCOME_PUBLISHED, arc.OUTCOME_PUBLISHED])


@unittest.skipUnless(LINUX, "Linux only")
class ConcurrencyTest(Base):
    def test_concurrent_writers_publish_exactly_once(self):
        data = b"contended object" * 1000
        barrier = threading.Barrier(8)
        results, errors = [], []

        def worker():
            try:
                barrier.wait()
                results.append(arc.put_object(self.root, data))
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r.outcome for r in results), [arc.OUTCOME_PRESENT] * 7 + [arc.OUTCOME_PUBLISHED])
        self.assertEqual(arc.read_object(self.root, sha(data)), data)
        self.assertEqual(os.listdir(os.path.dirname(self.obj(sha(data)))), [sha(data)])

    def test_concurrent_dataset_stores_agree(self):
        directory = self.bundle(True)
        barrier = threading.Barrier(4)
        results, errors = [], []

        def worker():
            try:
                barrier.wait()
                results.append(arc.store_dataset(self.root, directory))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len({r.bundle_manifest_sha256 for r in results}), 1)
        self.assertEqual(sum(r.manifest_outcome.outcome == arc.OUTCOME_PUBLISHED for r in results), 1)
        self.assertTrue(arc.verify_dataset(self.root, results[0].bundle_manifest_sha256).verified)


WORKER = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
import backtest_archive as arc
root, start, index, max_bytes, max_objects, size = sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7])
limits = arc.Limits(max_store_bytes=max_bytes, max_store_objects=max_objects)
while not os.path.exists(start):
    time.sleep(0.001)
data = (b"%04d" % index) * (size // 4)
try:
    print(arc.put_object(root, data, limits=limits).outcome)
except arc.ArchiveQuotaError:
    print("quota")
"""


def tree_usage(root):
    count = total = 0
    for top in ("objects", "datasets"):
        for base, _, names in os.walk(os.path.join(root, top)):
            for name in names:
                count += 1
                total += os.path.getsize(os.path.join(base, name))
    return count, total


@unittest.skipUnless(LINUX, "Linux only")
class ConcurrentQuotaTest(Base):
    N = 8

    def run_processes(self, max_bytes, max_objects, size):
        start = os.path.join(self.tmp.name, "go")
        procs = [subprocess.Popen([sys.executable, "-I", "-c", WORKER, HERE, self.root, start, str(i), str(max_bytes), str(max_objects), str(size)],
                                  stdout=subprocess.PIPE, text=True) for i in range(self.N)]
        open(start, "w").close()
        outs = []
        for proc in procs:
            out, _ = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0)
            outs.append(out.strip())
        return outs

    def test_processes_with_distinct_digests_cannot_exceed_the_byte_quota(self):
        outs = self.run_processes(max_bytes=100, max_objects=1000, size=40)  # exactly two 40-byte objects fit
        self.assertEqual(sorted(outs), ["published"] * 2 + ["quota"] * (self.N - 2))
        self.assertLessEqual(tree_usage(self.root)[1], 100)

    def test_processes_with_distinct_digests_cannot_exceed_the_object_quota(self):
        outs = self.run_processes(max_bytes=1 << 20, max_objects=3, size=4)
        self.assertEqual(sorted(outs), ["published"] * 3 + ["quota"] * (self.N - 3))
        self.assertLessEqual(tree_usage(self.root)[0], 3)

    def test_threads_with_distinct_digests_cannot_exceed_either_quota(self):
        for limits, expected in ((arc.Limits(max_store_bytes=100), 2), (arc.Limits(max_store_objects=3), 3)):
            with self.subTest(limits=limits):
                root = tempfile.mkdtemp(dir=self.tmp.name)
                barrier, results = threading.Barrier(self.N), []

                def worker(i):
                    barrier.wait()
                    try:
                        results.append(arc.put_object(root, (b"%04d" % i) * 10 if limits.max_store_bytes < 1000 else b"%d" % i, limits=limits).outcome)
                    except arc.ArchiveQuotaError:
                        results.append("quota")

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.N)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(sorted(results), ["published"] * expected + ["quota"] * (self.N - expected))
                count, total = tree_usage(root)
                self.assertLessEqual(count, limits.max_store_objects)
                self.assertLessEqual(total, limits.max_store_bytes)

    def test_a_held_store_lock_blocks_a_writer_until_released(self):
        arc.put_object(self.root, b"seed")
        fd = os.open(os.path.join(self.root, ".archive.lock"), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        done = threading.Event()
        thread = threading.Thread(target=lambda: (arc.put_object(self.root, b"blocked"), done.set()))
        thread.start()
        try:
            self.assertFalse(done.wait(0.3))
            self.assertFalse(os.path.exists(self.obj(sha(b"blocked"))))
        finally:
            os.close(fd)
        thread.join(30)
        self.assertTrue(done.is_set())
        self.assertEqual(arc.read_object(self.root, sha(b"blocked")), b"blocked")

    def test_lock_wait_times_out_instead_of_hanging(self):
        arc.put_object(self.root, b"seed")
        fd = os.open(os.path.join(self.root, ".archive.lock"), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        with patch.object(arc, "_LOCK_TIMEOUT", 0.1), self.assertRaises(arc.ArchiveIOError):
            arc.put_object(self.root, b"late")
        self.assertFalse(os.path.exists(self.obj(sha(b"late"))))

    def test_symlinked_or_non_regular_lock_is_refused(self):
        os.symlink("elsewhere", os.path.join(self.root, ".archive.lock"))
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, b"x")
        os.unlink(os.path.join(self.root, ".archive.lock"))
        os.mkfifo(os.path.join(self.root, ".archive.lock"))
        with self.assertRaises(arc.ArchiveUnsafeError):
            arc.put_object(self.root, b"x")

    def test_read_and_verify_never_create_the_lock(self):
        arc.put_object(self.root, b"seed")
        os.unlink(os.path.join(self.root, ".archive.lock"))
        arc.read_object(self.root, sha(b"seed"))
        self.assertTrue(arc.check_object(self.root, sha(b"seed")).status == arc.STATUS_VERIFIED)
        self.assertNotIn(".archive.lock", os.listdir(self.root))


@unittest.skipUnless(LINUX, "Linux only")
class FilesystemTypeTest(Base):
    REFUSED = {"nfs": 0x6969, "smb": 0x517B, "cifs": 0xFF534D42, "smb2": 0xFE534D42, "fuse": 0x65735546, "fuseblk": 0x65735546 + 1,
               "ceph": 0x00C36400, "unknown": 0x12345678, "tmpfs": 0x01021994, "overlayfs": 0x794C7630}

    def test_network_fuse_and_unknown_filesystems_are_refused_before_anything_is_written(self):
        for name, ftype in self.REFUSED.items():
            with self.subTest(fs=name), patch.object(arc, "_filesystem_type", return_value=ftype):
                for call in (lambda: arc.put_object(self.root, b"x"), lambda: arc.read_object(self.root, "0" * 64),
                             lambda: arc.store_dataset(self.root, self.bundle(False))):
                    with self.assertRaises(arc.ArchiveUnsupportedError):
                        call()
                self.assertEqual(os.listdir(self.root), [])

    def mounted(self, *rel_dirs, ftype=0x6969):
        """Simulate a disallowed filesystem mounted at the given store-relative directories."""
        real = arc._filesystem_type
        bad = {os.path.realpath(os.path.join(self.root, *rel.split("/"))) for rel in rel_dirs}

        def fake(fd):
            return ftype if os.path.realpath(os.readlink(f"/proc/self/fd/{fd}")) in bad else real(fd)
        return patch.object(arc, "_filesystem_type", side_effect=fake)

    def snapshot(self):
        return sorted(os.path.join(d, n) for d, ds, fs in os.walk(self.root) for n in ds + fs)

    def test_disallowed_filesystem_on_a_new_descendant_directory_is_refused_before_any_write(self):
        puts = lambda: arc.put_object(self.root, b"x")  # noqa: E731
        datasets = lambda: arc.store_dataset(self.root, self.bundle(False))  # noqa: E731
        for rel, call in (("objects", puts), ("objects/sha256", puts), ("datasets", datasets)):
            for name, ftype in self.REFUSED.items():
                with self.subTest(dir=rel, fs=name), self.mounted(rel, ftype=ftype):
                    with self.assertRaises(arc.ArchiveUnsupportedError):
                        call()
                    # at most the empty, just-created directories exist; no file was written anywhere
                    self.assertEqual([f for _, _, fs in os.walk(self.root) for f in fs if f != ".archive.lock"], [])
                    for sub in ("datasets", "objects"):
                        shutil.rmtree(os.path.join(self.root, sub), ignore_errors=True)

    def test_disallowed_filesystem_on_existing_directories_is_refused_for_every_operation(self):
        digest = arc.put_object(self.root, b"seed").name
        archive = arc.store_dataset(self.root, self.bundle(False))
        bundle = archive.bundle_manifest_sha256
        seed_calls = [lambda: arc.put_object(self.root, b"seed"), lambda: arc.read_object(self.root, digest),
                      lambda: arc.check_object(self.root, digest)]
        dataset_calls = [lambda: arc.verify_dataset(self.root, bundle), lambda: arc.read_dataset_files(self.root, bundle),
                         lambda: arc.store_dataset(self.root, self.bundle(False))]
        new_write = [lambda: arc.put_object(self.root, b"another")]  # quota scan walks objects/ and datasets/
        cases = {"objects": seed_calls + dataset_calls + new_write, "objects/sha256": seed_calls + dataset_calls + new_write,
                 f"objects/sha256/{digest[:2]}": seed_calls, "datasets": dataset_calls + new_write}
        for rel, calls in cases.items():
            for i, call in enumerate(calls):
                with self.subTest(dir=rel, call=i), self.mounted(rel):
                    before = self.snapshot()
                    try:
                        result = call()
                    except arc.ArchiveUnsupportedError:
                        pass
                    else:  # a report may fold the refusal into a status instead of raising
                        self.assertNotEqual(getattr(result, "status", None), arc.STATUS_VERIFIED)
                    # no file is written; an empty shard directory in an allowed parent may have been created first
                    new = set(self.snapshot()) - set(before)
                    self.assertEqual([p for p in new if not os.path.isdir(p)], [], (rel, i))

    def test_quota_scan_refuses_a_disallowed_filesystem_on_a_descendant(self):
        arc.put_object(self.root, b"seed")
        with self.mounted("datasets"):
            os.mkdir(os.path.join(self.root, "datasets"))
            self.addCleanup(os.rmdir, os.path.join(self.root, "datasets"))
            with self.assertRaises(arc.ArchiveUnsupportedError):
                arc.put_object(self.root, b"other")
        self.assertEqual(os.listdir(os.path.join(self.root, "datasets")), [])

    def test_allowed_local_types_are_accepted(self):
        for ftype in arc._LOCAL_FS:
            with self.subTest(fs=ftype), patch.object(arc, "_filesystem_type", return_value=ftype):
                arc.put_object(self.root, b"x")

    def test_allowlist_is_only_persistent_local_types(self):
        self.assertEqual(set(arc._LOCAL_FS), {0xEF53, 0x58465342, 0x9123683E, 0xF2F52010})

    def test_an_unreadable_filesystem_type_fails_closed(self):
        with patch("backtest_archive.ctypes.CDLL", side_effect=OSError("no libc")), self.assertRaises(arc.ArchiveUnsupportedError):
            arc.put_object(self.root, b"x")
        with patch("backtest_archive.ctypes.CDLL", return_value=object()), self.assertRaises(arc.ArchiveUnsupportedError):
            arc.put_object(self.root, b"x")
        self.assertEqual(os.listdir(self.root), [])

    def test_the_real_check_reads_this_roots_filesystem_type(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        ftype = arc._filesystem_type(fd)
        self.assertIsInstance(ftype, int)
        if ftype not in arc._LOCAL_FS:
            self.skipTest(f"temp dir is on an unlisted filesystem type 0x{ftype:x}; it is correctly refused")


class BoundaryTest(unittest.TestCase):
    ALLOWED = {"contextlib", "ctypes", "fcntl", "time", "errno", "hashlib", "json", "os", "re", "stat", "sys", "unicodedata", "dataclasses", "pathlib", "typing", "dataset_core", "backtest"}

    def test_module_is_stdlib_only_with_no_network_process_or_dynamic_execution(self):
        with open(os.path.join(HERE, "backtest_archive.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [(node.module or "").split(".")[0]]
            else:
                modules = []
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, {"eval", "exec", "compile", "__import__", "open"})
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, {"system", "popen", "Popen", "environ", "getenv", "urlopen", "socket", "symlink", "rename", "replace", "rmdir", "remove"})
            for module in modules:
                self.assertIn(module, self.ALLOWED)

    def test_run_formats_and_engine_identity_are_unchanged(self):
        self.assertEqual(runstore.FORMAT_VERSION, 3)
        self.assertEqual(runstore.SUPPORTED_VERSIONS, (1, 2, 3))
        self.assertEqual(eng.ENGINE_SOURCE_PATHS, ("backtest/__init__.py", "backtest/dataset.py", "backtest/dsl.py", "backtest/engine.py",
                                                    "backtest/evaluator.py", "dataset_core.py"))
        self.assertEqual(eng.STORAGE_SOURCE_PATHS, ("backtest/runstore.py",))


if __name__ == "__main__":
    unittest.main()
