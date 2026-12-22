#!/usr/bin/env python3
"""Offline adversarial tests for durable backtest run storage (backtest.runstore). Synthetic fixtures only.

Nothing here touches the network or an exchange. Temporary directories only. The strategies are
test fixtures that exercise storage, not trading signals.
"""
import copy
import dataclasses
import errno
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import runstore  # noqa: E402
import backtest_repro as repro  # noqa: E402
from backtest.engine import RunConfig, run_backtest  # noqa: E402
from backtest.runstore import (  # noqa: E402
    RunExistsError, RunIntegrityError, RunNotFoundError, RunStoreError, RunUnsupportedError, load_run, save_run)
from test_backtest_engine import FLAT, TradeMechanicsTest, cfg, close_is, doc, load  # noqa: E402
from test_backtest_engine import candle  # noqa: E402,F401


def trade_result():
    return TradeMechanicsTest().run_long((111, 125, 110, 120))


def open_result():
    rows = TradeMechanicsTest().long_rows((111, 112, 109, 111))
    return run_backtest(doc(entry_long=close_is(110), stop={"percent": "50"}), load(rows), cfg(len(rows)))


def no_result():
    return run_backtest(doc(entry_long=close_is(110)), load([FLAT] * 4), RunConfig(D(1), D(0), D(0), 0, 0))


def tamper(result, **changes):
    return dataclasses.replace(result, **changes)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.result = trade_result()

    def path(self, name):
        return os.path.join(self.root, name)

    def save(self, result=None):
        return save_run(self.root, result or self.result, format_version=2)

    def raw(self, run_id):
        with open(self.path(run_id + ".json"), "rb") as handle:
            return handle.read()

    def write_raw(self, run_id, data):
        with open(self.path(run_id + ".json"), "wb") as handle:
            handle.write(data)

    def listing(self):
        return sorted(os.listdir(self.root))


class RoundTripTest(Base):
    def test_round_trip_is_exact_including_decimal_text_and_integers(self):
        for result in (trade_result(), open_result(), no_result()):
            root = tempfile.mkdtemp()
            run_id = save_run(root, result, format_version=2)
            stored = load_run(root, run_id)
            self.assertEqual(stored.result, result)
            self.assertEqual(stored.run_id, run_id)
            self.assertEqual([str(t.net_pnl) for t in stored.result.trades], [str(t.net_pnl) for t in result.trades])
            self.assertEqual([(a, str(b)) for a, b in stored.result.equity_curve], [(a, str(b)) for a, b in result.equity_curve])
            self.assertEqual([str(v) for _, v in stored.result.metrics], [str(v) for _, v in result.metrics])
            self.assertEqual(stored.result.config, result.config)

    def test_decimal_precision_exponent_sign_and_large_timestamps_survive(self):
        result = trade_result()
        odd = [D("1E+2"), D("0.10"), D("-0"), D("123456789012345678901234567890.123456789012345678901234567890"), D("1E-28")]
        trade = dataclasses.replace(result.trades[0], quantity=odd[0], notional=odd[1], gross_pnl=odd[2], net_pnl=odd[3],
                                    exit_fee=odd[4], entry_open_time_ms=253402300799999, exit_bar_close_time_ms=2 ** 62)
        stored = load_run(self.root, self.save(tamper(result, trades=(trade,))))
        got = stored.result.trades[0]
        self.assertEqual([str(v) for v in (got.quantity, got.notional, got.gross_pnl, got.net_pnl, got.exit_fee)], [str(v) for v in odd])
        self.assertEqual((got.entry_open_time_ms, got.exit_bar_close_time_ms), (253402300799999, 2 ** 62))

    def test_full_strategy_config_and_provenance_are_persisted_not_truncated(self):
        r = self.result
        body = json.loads(self.raw(self.save()))["body"]["result"]
        self.assertEqual(body["strategy_content"], r.strategy_content)
        self.assertEqual(body["config"], [list(p) for p in r.config])
        self.assertEqual(body["dataset_files"], [list(p) for p in r.dataset_files])
        self.assertEqual(body["engine_source_files"], [list(p) for p in r.engine_source_files])
        for name in ("config_sha256", "strategy_sha256", "manifest_sha256", "engine_source_sha256"):
            self.assertEqual(body[name], getattr(r, name))
        self.assertEqual(body["runtime"], [list(p) for p in r.runtime])
        self.assertEqual(body["limitations"], list(r.limitations))
        self.assertTrue(r.dataset_files and r.engine_source_files and r.strategy_content)

    def test_git_commit_is_unavailable_and_nothing_claims_replay_or_approval(self):
        stored = load_run(self.root, self.save())
        self.assertEqual(stored.git_commit_status, "unavailable")
        self.assertIn("child processes are prohibited", stored.git_commit_reason)
        body = json.loads(self.raw(stored.run_id))["body"]
        self.assertEqual(body["git_commit"]["status"], "unavailable")
        self.assertEqual(set(body["git_commit"]), {"status", "reason"})  # no commit id is ever recorded
        evidence = body["source_evidence"]
        self.assertEqual((evidence["kind"], evidence["complete_source_snapshot"], evidence["replayable_from_record_alone"]),
                         ("source_hashes_only", False, False))
        text = " ".join(stored.storage_limitations).lower()
        for needle in ("not tamper-proof", "first-read", "not a risk pass", "not a complete source snapshot", "append-only"):
            self.assertIn(needle, text)

    def test_storage_status_is_separate_from_the_engine_g7_status(self):
        original = self.result.g7_status
        stored = runstore.store_run(self.root, self.result, format_version=2)
        raw = json.loads(self.raw(stored.run_id))
        self.assertEqual(raw["body"]["result"]["g7_status"], original)  # engine evidence is not rewritten
        self.assertNotIn("durably_stored", original)
        self.assertEqual(raw["body"]["storage_status"]["status"], "pending_publication")  # a record cannot attest its own publication
        self.assertNotIn("durably_stored", self.raw(stored.run_id).decode())
        self.assertNotIn("storage_status", raw["body"]["result"])
        self.assertEqual(stored.storage_status, "durably_stored")
        self.assertEqual(stored.result.g7_status, original)
        loaded = load_run(self.root, stored.run_id)
        self.assertEqual((loaded.storage_status, loaded.result.g7_status), ("published", original))
        self.assertEqual(runstore.decode_record(self.raw(stored.run_id)).storage_status, "unverified_bytes")
        self.assertEqual(self.result.g7_status, original)

    def test_no_durable_status_when_publication_fails(self):
        run_id = self.save()
        with self.assertRaises(RunExistsError):
            runstore.store_run(self.root, self.result, format_version=2)
        os.unlink(self.path(run_id + ".json"))
        with patch.object(runstore.os, "fsync", side_effect=OSError(errno.EIO, "x")):
            with self.assertRaises(RunStoreError):
                runstore.store_run(self.root, self.result, format_version=2)

    def test_forged_or_missing_storage_status_is_rejected(self):
        tree = json.loads(self.raw(self.save()))
        meaning = runstore.STORAGE_RECORD_STATUS["meaning"]
        forged = ({"status": "durably_stored", "meaning": meaning}, "durably_stored", None, {"status": "pending_publication"})
        for value in forged + (runstore,):  # `runstore` marks the deleted-field case
            t = copy.deepcopy(tree)
            if value is runstore:
                del t["body"]["storage_status"]
            else:
                t["body"]["storage_status"] = value
            t["body_sha256"] = runstore._sha256_bytes(runstore._canonical_bytes(t["body"]))
            t["run_id"] = "run-" + t["body_sha256"][:32]
            with self.assertRaises(RunIntegrityError):
                runstore.decode_record(runstore._canonical_bytes(t))

    def test_serialization_and_run_id_are_deterministic(self):
        other = tempfile.mkdtemp()
        a, b = self.save(), save_run(other, self.result, format_version=2)
        self.assertEqual(a, b)
        with open(os.path.join(other, b + ".json"), "rb") as handle:
            self.assertEqual(handle.read(), self.raw(a))
        data = self.raw(a)
        self.assertEqual(data, json.dumps(json.loads(data), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())
        self.assertNotIn(b"\n", data)
        self.assertRegex(a, r"^run-[0-9a-f]{32}$")
        self.assertNotEqual(a, save_run(other, open_result(), format_version=2))  # a different run has a different identity
        self.assertEqual(a, "run-" + json.loads(data)["body_sha256"][:32])

    def test_no_float_appears_in_the_record(self):
        def walk(node):
            self.assertNotIsInstance(node, float)
            for child in (node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()):
                walk(child)
        walk(json.loads(self.raw(self.save())))

    def test_save_rejects_values_it_cannot_store_exactly_and_internally_inconsistent_hashes(self):
        r = self.result
        for bad in (tamper(r, equity_curve=((1, D("NaN")),)), tamper(r, equity_curve=((1, 1.5),)), tamper(r, decisions=True),
                    tamper(r, strategy_sha256="0" * 64), tamper(r, config_sha256="0" * 64), tamper(r, engine_source_sha256="0" * 64),
                    tamper(r, engine_source_sha256=None), tamper(r, manifest_sha256="ABC"), tamper(r, verdict=3), "not a result", None):
            with self.assertRaises(RunIntegrityError, msg=repr(bad)[:60]):
                save_run(self.root, bad, format_version=2)
        self.assertEqual(self.listing(), [])


class PublicationTest(Base):
    def test_second_save_of_the_same_run_is_a_collision_not_an_overwrite(self):
        run_id = self.save()
        before = self.raw(run_id)
        before_stat = os.stat(self.path(run_id + ".json"))
        with self.assertRaises(RunExistsError):
            self.save()
        self.assertEqual(self.raw(run_id), before)
        self.assertEqual(os.stat(self.path(run_id + ".json")).st_ino, before_stat.st_ino)
        self.assertEqual(self.listing(), [run_id + ".json"])  # no temp name left behind

    def final_name(self):
        return runstore._encode_record(self.result, 2)[0] + ".json"

    def test_preexisting_empty_directory_is_not_replaced(self):
        os.mkdir(self.path(self.final_name()))
        with self.assertRaises(RunExistsError):
            self.save()
        self.assertTrue(os.path.isdir(self.path(self.final_name())))
        self.assertEqual(os.listdir(self.path(self.final_name())), [])
        self.assertEqual(self.listing(), [self.final_name()])

    def test_preexisting_non_empty_directory_is_not_replaced(self):
        os.mkdir(self.path(self.final_name()))
        with open(os.path.join(self.path(self.final_name()), "keep"), "w") as handle:
            handle.write("evidence")
        with self.assertRaises(RunExistsError):
            self.save()
        with open(os.path.join(self.path(self.final_name()), "keep")) as handle:
            self.assertEqual(handle.read(), "evidence")

    def test_preexisting_file_of_any_content_is_not_replaced(self):
        for content in (b"", b"garbage", b"{}"):
            root = tempfile.mkdtemp()
            with open(os.path.join(root, self.final_name()), "wb") as handle:
                handle.write(content)
            with self.assertRaises(RunExistsError):
                save_run(root, self.result, format_version=2)
            with open(os.path.join(root, self.final_name()), "rb") as handle:
                self.assertEqual(handle.read(), content)

    def test_symlink_collisions_are_refused_and_never_followed(self):
        final = self.final_name()
        other = self.path("target.txt")
        with open(other, "w") as handle:
            handle.write("untouched")
        victim_dir = self.path("victim")
        os.mkdir(victim_dir)
        for target in (other, self.path("does-not-exist"), victim_dir, self.root):
            if os.path.lexists(self.path(final)):
                os.unlink(self.path(final))
            os.symlink(target, self.path(final))
            with self.assertRaises(RunExistsError, msg=target):
                self.save()
            self.assertTrue(os.path.islink(self.path(final)))
        with open(other) as handle:
            self.assertEqual(handle.read(), "untouched")
        self.assertEqual(os.listdir(victim_dir), [])
        self.assertFalse([n for n in self.listing() if n.startswith(".tmp-")])

    def test_root_must_be_an_existing_directory_and_is_never_created_or_followed(self):
        missing = self.path("missing")
        with self.assertRaises(RunStoreError):
            save_run(missing, self.result, format_version=2)
        self.assertFalse(os.path.exists(missing))
        link = self.path("link")
        os.mkdir(self.path("real"))
        os.symlink(self.path("real"), link)
        with self.assertRaises(RunStoreError):
            save_run(link, self.result, format_version=2)
        self.assertEqual(os.listdir(self.path("real")), [])
        with open(self.path("file"), "w"):
            pass
        for bad in (self.path("file"), "", 5, None, "a\0b"):
            with self.assertRaises(RunStoreError):
                save_run(bad, self.result, format_version=2)
            with self.assertRaises(RunStoreError):
                load_run(bad, "run-" + "0" * 32)

    def test_concurrent_writers_of_one_run_have_exactly_one_winner(self):
        for _ in range(5):
            root = tempfile.mkdtemp()
            count = 12
            barrier = threading.Barrier(count)
            outcomes = []

            def worker():
                barrier.wait()
                try:
                    outcomes.append(("ok", save_run(root, self.result, format_version=2)))
                except RunExistsError:
                    outcomes.append(("exists", None))
                except BaseException as exc:  # noqa: BLE001 - recorded so the assertion shows it
                    outcomes.append(("error", repr(exc)))

            threads = [threading.Thread(target=worker) for _ in range(count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(k for k, _ in outcomes), ["exists"] * (count - 1) + ["ok"], outcomes)
            (run_id,) = [v for k, v in outcomes if k == "ok"]
            self.assertEqual(os.listdir(root), [run_id + ".json"])
            self.assertEqual(load_run(root, run_id).result, self.result)

    def test_concurrent_writers_of_different_runs_do_not_collide(self):
        results = [trade_result(), open_result(), no_result()]
        barrier = threading.Barrier(len(results))
        ids = []

        def worker(result):
            barrier.wait()
            ids.append(save_run(self.root, result, format_version=2))

        threads = [threading.Thread(target=worker, args=(r,)) for r in results]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(os.listdir(self.root)), sorted(i + ".json" for i in ids))
        self.assertEqual(len(set(ids)), 3)

    def test_platform_evidence_rename_replaces_an_empty_directory_but_link_does_not(self):
        """Why rename is not the publication primitive: on this platform it replaces an empty destination directory."""
        os.mkdir(self.path("src"))
        os.mkdir(self.path("dst"))
        os.rename(self.path("src"), self.path("dst"))  # succeeds: the destination was replaced
        self.assertFalse(os.path.exists(self.path("src")))
        with open(self.path("f"), "w"):
            pass
        os.mkdir(self.path("empty"))
        with self.assertRaises(FileExistsError):
            os.link(self.path("f"), self.path("empty"))
        with open(self.path("g"), "w"):
            pass
        with self.assertRaises(FileExistsError):
            os.link(self.path("f"), self.path("g"))


class Crash(BaseException):
    """Simulates the process being killed: not an Exception, so no cleanup handler may swallow it."""


class InterruptionTest(Base):
    def final_id(self):
        return runstore._encode_record(self.result, 2)[0]

    def test_crash_while_writing_the_temp_file_leaves_no_loadable_run(self):
        real_write = os.write
        calls = []

        def partial(fd, data):
            calls.append(1)
            real_write(fd, bytes(data)[: len(data) // 2])
            raise Crash()

        with patch.object(os, "unlink", lambda *a, **k: None), patch.object(os, "write", partial):  # a kill runs no cleanup
            with self.assertRaises(Crash):
                self.save()
        self.assertTrue(calls)
        names = self.listing()
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].startswith(".tmp-"))
        with self.assertRaises(RunNotFoundError):
            load_run(self.root, self.final_id())
        run_id = self.save()  # the orphan neither blocks nor is touched by a later save
        self.assertEqual(run_id, self.final_id())
        self.assertIn(names[0], self.listing())
        self.assertEqual(load_run(self.root, run_id).result, self.result)

    def test_failure_before_publication_cleans_up_and_publishes_nothing(self):
        for target in ("fsync", "link"):
            root = tempfile.mkdtemp()
            with patch.object(os, target, side_effect=OSError(errno.EIO, "boom")):
                with self.assertRaises(RunStoreError):
                    save_run(root, self.result, format_version=2)
            self.assertEqual(os.listdir(root), [], target)

    def test_crash_after_publication_before_cleanup_leaves_a_complete_valid_run(self):
        with patch.object(os, "unlink", side_effect=Crash()):
            with self.assertRaises(Crash):
                self.save()
        names = self.listing()
        self.assertEqual(len(names), 2)  # the published name and an orphan temp name
        self.assertEqual(load_run(self.root, self.final_id()).result, self.result)
        with self.assertRaises(RunExistsError):
            self.save()

    def test_directory_fsync_failure_is_reported_but_the_run_is_complete(self):
        real_fsync = os.fsync
        state = {"n": 0}

        def flaky(fd):
            state["n"] += 1
            if state["n"] == 2:  # the second fsync is the directory
                raise OSError(errno.EIO, "boom")
            return real_fsync(fd)

        with patch.object(os, "fsync", flaky):
            with self.assertRaises(RunStoreError) as ctx:
                self.save()
        self.assertIn("durability is unconfirmed", str(ctx.exception))
        self.assertEqual(load_run(self.root, self.final_id()).result, self.result)

    def test_root_directory_fsync_failure_after_publication_is_not_durable(self):
        """Failure point B: the temp-file fsync succeeds, the link publishes, the root-dir fsync raises EIO."""
        real_fsync = os.fsync
        seen = []

        def dir_fails(fd):
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            seen.append("dir" if is_dir else "file")
            if is_dir:
                raise OSError(errno.EIO, "boom")
            return real_fsync(fd)

        with patch.object(os, "fsync", dir_fails):
            with self.assertRaises(RunStoreError) as ctx:
                runstore.store_run(self.root, self.result, format_version=2)  # raises, so no StoredRun can be returned
        self.assertEqual(seen, ["file", "dir"])  # the file fsync ran first and succeeded
        self.assertNotIsInstance(ctx.exception, (RunExistsError, RunUnsupportedError, RunIntegrityError))
        message = str(ctx.exception)
        self.assertIn("published, but the directory fsync failed", message)
        self.assertIn("EIO", message)
        self.assertIn("durability is unconfirmed", message)
        # The run may already be published: exactly the final file remains, and the temp name is cleaned up.
        self.assertEqual(self.listing(), [self.final_id() + ".json"])
        loaded = load_run(self.root, self.final_id())
        self.assertEqual(loaded.result, self.result)
        self.assertEqual(loaded.storage_status, "published")
        self.assertNotEqual(loaded.storage_status, "durably_stored")
        # A retry is a collision, never an overwrite, and never durably_stored.
        with self.assertRaises(RunExistsError):
            runstore.store_run(self.root, self.result, format_version=2)

    def test_temp_file_fsync_failure_before_publication_publishes_nothing(self):
        """Failure point A: the temp-file fsync itself raises EIO, so nothing is linked and nothing remains."""
        seen = []

        def file_fails(fd):
            seen.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            raise OSError(errno.EIO, "boom")

        with patch.object(os, "fsync", file_fails):
            with self.assertRaises(RunStoreError) as ctx:
                runstore.store_run(self.root, self.result, format_version=2)
        self.assertEqual(seen, ["file"])  # the directory fsync is never reached
        self.assertNotIn("published, but", str(ctx.exception))
        self.assertEqual(os.listdir(self.root), [])
        with self.assertRaises(RunNotFoundError):
            load_run(self.root, self.final_id())

    def test_temp_and_partial_names_are_never_loadable(self):
        run_id = self.save()
        data = self.raw(run_id)
        os.rename(self.path(run_id + ".json"), self.path(".tmp-" + "ab" * 8))
        with self.assertRaises(RunNotFoundError):
            load_run(self.root, run_id)
        for bad in (".tmp-abcdabcdabcdabcd", "../x", "run-", run_id + ".json", run_id.upper(), "run-" + "0" * 31, "run-" + "g" * 32, run_id + "\n", 7, None):
            with self.assertRaises(RunStoreError):
                load_run(self.root, bad)
        self.assertEqual(self.raw_tmp(), data)

    def raw_tmp(self):
        with open(self.path(".tmp-" + "ab" * 8), "rb") as handle:
            return handle.read()

    def test_truncated_final_file_is_rejected_at_every_cut_point(self):
        run_id = self.save()
        data = self.raw(run_id)
        cuts = sorted(set(list(range(0, 80)) + [len(data) // 3, len(data) // 2, len(data) - 2, len(data) - 1]))
        for cut in cuts:
            self.write_raw(run_id, data[:cut])
            with self.assertRaises(RunIntegrityError, msg=str(cut)):
                load_run(self.root, run_id)


class IntegrityTest(Base):
    def setUp(self):
        super().setUp()
        self.run_id = self.save()
        self.tree = json.loads(self.raw(self.run_id))

    def put(self, tree):
        self.write_raw(self.run_id, json.dumps(tree, sort_keys=True, separators=(",", ":")).encode())

    def expect(self, tree=None, error=RunIntegrityError, data=None):
        if data is not None:
            self.write_raw(self.run_id, data)
        else:
            self.put(tree)
        with self.assertRaises(error) as ctx:
            load_run(self.root, self.run_id)
        text = str(ctx.exception)
        self.assertNotIn(self.root, text)
        self.assertNotIn("Traceback", text)
        return text

    def leaves(self, node, path=()):
        if isinstance(node, dict):
            for k, v in node.items():
                yield from self.leaves(v, path + (k,))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                yield from self.leaves(v, path + (i,))
        else:
            yield path, node

    def at(self, tree, path):
        for step in path[:-1]:
            tree = tree[step]
        return tree

    def test_unmodified_record_verifies(self):
        self.assertEqual(load_run(self.root, self.run_id).result, self.result)

    def test_every_persisted_leaf_is_covered_by_the_hash(self):
        count = 0
        for path, value in self.leaves(self.tree):
            tree = copy.deepcopy(self.tree)
            holder, key = self.at(tree, path), path[-1]
            if isinstance(value, bool):
                holder[key] = not value
            elif isinstance(value, int):
                holder[key] = value + 1
            elif value is None:
                holder[key] = "x"
            else:
                holder[key] = value + "0"
            self.expect(tree, RunStoreError)  # a changed format_version is reported as unsupported, the rest as corrupt
            count += 1
        self.assertGreater(count, 150)  # trades, equity curve, metrics, provenance and limitations are all leaves

    def test_every_object_rejects_a_missing_extra_or_unknown_field(self):
        def objects(node, path=()):
            if isinstance(node, dict):
                yield path
                for k, v in node.items():
                    yield from objects(v, path + (k,))
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    yield from objects(v, path + (i,))

        seen = 0
        for path in objects(self.tree):
            node_keys = list((self.at(self.tree, path + ("_",)) if path else self.tree).keys())
            for key in node_keys:
                tree = copy.deepcopy(self.tree)
                del (self.at(tree, path + ("_",)) if path else tree)[key]
                self.expect(tree)
            tree = copy.deepcopy(self.tree)
            (self.at(tree, path + ("_",)) if path else tree)["unknown_extra"] = 1
            self.expect(tree)
            seen += 1
        self.assertGreater(seen, 5)

    def test_extra_and_missing_fields_are_reported_even_with_a_consistent_hash(self):
        def rehash(tree):
            tree["body_sha256"] = runstore._sha256_bytes(runstore._canonical_bytes(tree["body"]))
            tree["run_id"] = "run-" + tree["body_sha256"][:32]
            return tree

        extra = rehash(copy.deepcopy(self.tree))
        extra["body"]["result"]["trades"][0]["surprise"] = 1
        extra = rehash(extra)
        self.assertIn("unknown field 'surprise'", self.expect_at(extra))
        missing = copy.deepcopy(self.tree)
        del missing["body"]["result"]["limitations"]
        self.assertIn("missing field 'limitations'", self.expect_at(rehash(missing)))
        wrong = copy.deepcopy(self.tree)
        wrong["body"]["result"]["decisions"] = "3"
        self.assertIn("body.result.decisions: must be an integer", self.expect_at(rehash(wrong)))
        bad_decimal = copy.deepcopy(self.tree)
        bad_decimal["body"]["result"]["trades"][0]["net_pnl"] = {"decimal": "1.50e0"}
        self.assertIn("body.result.trades[0].net_pnl", self.expect_at(rehash(bad_decimal)))
        git = copy.deepcopy(self.tree)
        git["body"]["git_commit"] = {"status": "asserted", "reason": "x", "commit": "a" * 40}
        self.assertIn("body.git_commit", self.expect_at(rehash(git)))

    def expect_at(self, tree):
        """The (rehashed) tree is stored under the file name of its own id so only the validator can reject it."""
        run_id = tree["run_id"]
        self.write_raw(run_id, json.dumps(tree, sort_keys=True, separators=(",", ":")).encode())
        with self.assertRaises(RunIntegrityError) as ctx:
            load_run(self.root, run_id)
        return str(ctx.exception)

    def test_consistent_rewrite_is_not_detected_documented_limit(self):
        """Hash chains and local files are not tamper-proof: a rewrite with recomputed hashes verifies."""
        tree = copy.deepcopy(self.tree)
        tree["body"]["result"]["verdict"] = "EXPLORATORY"
        tree["body"]["result"]["metrics"][4][1] = {"decimal": "999999"}
        tree["body_sha256"] = runstore._sha256_bytes(runstore._canonical_bytes(tree["body"]))
        tree["run_id"] = "run-" + tree["body_sha256"][:32]
        self.write_raw(tree["run_id"], runstore._canonical_bytes(tree))
        forged = load_run(self.root, tree["run_id"])  # accepted: this module cannot tell
        self.assertEqual(forged.result.verdict, "EXPLORATORY")
        self.assertNotEqual(forged.run_id, self.run_id)

    def test_file_name_and_run_id_must_agree(self):
        other = "run-" + "1" * 32
        self.write_raw(other, self.raw(self.run_id))
        self.assertIn("record.run_id", self.expect_named(other))

    def expect_named(self, run_id):
        with self.assertRaises(RunIntegrityError) as ctx:
            load_run(self.root, run_id)
        return str(ctx.exception)

    def test_unknown_or_malformed_versions_are_unsupported(self):
        for version in (0, 4, 99, -1, "1", 1.0, True, None, [1]):
            tree = copy.deepcopy(self.tree)
            tree["format_version"] = version
            self.expect(tree, RunIntegrityError if isinstance(version, float) else RunUnsupportedError)  # a float never parses
        tree = copy.deepcopy(self.tree)
        del tree["format_version"]
        self.assertIn("format_version", self.expect(tree))
        tree = copy.deepcopy(self.tree)
        tree["format_version"] = 4
        tree["something"] = "from the future"
        self.expect(tree, RunUnsupportedError)  # a future shape is reported as unsupported, not as a corrupt v1 record

    def test_envelope_fields_are_checked(self):
        for key, value in (("run_id", "run-" + "2" * 32), ("run_id", 5), ("body_sha256", "0" * 64), ("body_sha256", "xyz"), ("body_sha256", None)):
            tree = copy.deepcopy(self.tree)
            tree[key] = value
            self.expect(tree)

    def test_non_canonical_encodings_are_rejected(self):
        canonical = self.raw(self.run_id)
        variants = [canonical + b"\n", canonical + b" ", b" " + canonical, canonical.replace(b",", b", ", 1), b"\xef\xbb\xbf" + canonical,
                    json.dumps(self.tree, indent=2, sort_keys=True).encode(), json.dumps(self.tree, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-16"),
                    canonical.replace(b'"run_id"', b'"run\\u005fid"', 1)]
        for variant in variants:
            self.expect(data=variant)

    def test_malformed_json_duplicate_keys_nan_floats_and_deep_nesting(self):
        canonical = self.raw(self.run_id)
        cases = {
            b"": "record", b"null": "must be a JSON object", b"[]": "must be a JSON object", b"{": "not valid JSON", b"\xff\xfe": "UTF-8",
            canonical[:-1] + b',"run_id":"run-' + b"0" * 32 + b'"}': "duplicate key",
            canonical.replace(b'"decisions":', b'"decisions":NaN,"x":', 1): "non-finite",
            canonical.replace(b'"format_version":2', b'"format_version":2.0'): "floating-point",
            b"[" * 100000 + b"]" * 100000: None,  # the message differs by Python version: a list root, or too deep
            b'{"format_version":1,"run_id":"run-' + b"0" * 32 + b'","body_sha256":"' + b"0" * 64 + b'","body":' + b"[" * 100000 + b"]" * 100000 + b"}": None,
            b"{" * 100000: None,
        }
        for data, expected in cases.items():
            text = self.expect(data=data)
            if expected:
                self.assertIn(expected, text)
        huge = b'{"format_version":1,"x":' + b"9" * 20000 + b"}"
        self.expect(data=huge)  # an over-long integer is rejected, not parsed unbounded

    def test_size_limit_is_enforced_before_and_while_reading(self):
        data = self.raw(self.run_id)
        with patch.object(runstore, "MAX_RECORD_BYTES", len(data) - 1):
            with self.assertRaises(RunIntegrityError) as ctx:
                load_run(self.root, self.run_id)
            self.assertIn("larger than", str(ctx.exception))
            with self.assertRaises(RunIntegrityError):
                runstore.decode_record(data)
        with patch.object(runstore, "MAX_RECORD_BYTES", len(data)):
            self.assertEqual(load_run(self.root, self.run_id).run_id, self.run_id)
        with patch.object(runstore, "MAX_RECORD_BYTES", 10):
            with patch.object(runstore, "_read_bounded", wraps=runstore._read_bounded) as spy:
                with self.assertRaises(RunIntegrityError):
                    load_run(self.root, self.run_id)
                self.assertTrue(spy.called)
            with self.assertRaises(RunIntegrityError):
                runstore._read_bounded(os.open(self.path(self.run_id + ".json"), os.O_RDONLY), 0)

    def test_save_refuses_a_record_over_the_size_limit_without_writing(self):
        with patch.object(runstore, "MAX_RECORD_BYTES", 1000):
            with self.assertRaises(RunIntegrityError):
                save_run(self.root, open_result(), format_version=2)
        self.assertEqual(self.listing(), [self.run_id + ".json"])

    def test_unsafe_filesystem_entries_are_rejected_on_load(self):
        run_id = "run-" + "3" * 32
        name = self.path(run_id + ".json")
        os.symlink(self.path(self.run_id + ".json"), name)  # a symlink to a valid record is still refused
        self.assertIn("symlink", self.expect_named(run_id))
        os.unlink(name)
        os.mkdir(name)
        self.assertIn("not a regular file", self.expect_named(run_id))
        os.rmdir(name)
        os.mkfifo(name)  # must not block
        self.assertIn("not a regular file", self.expect_named(run_id))
        os.unlink(name)
        with self.assertRaises(RunNotFoundError):
            load_run(self.root, run_id)
        os.symlink("nowhere", name)
        self.assertIn("symlink", self.expect_named(run_id))

    def test_errors_are_deterministic_and_bounded(self):
        data = self.raw(self.run_id)
        first = []
        for _ in range(2):
            texts = []
            for cut in (5, 100, len(data) // 2):
                self.write_raw(self.run_id, data[:cut])
                with self.assertRaises(RunIntegrityError) as ctx:
                    load_run(self.root, self.run_id)
                texts.append(str(ctx.exception))
            first.append(texts)
        self.assertEqual(first[0], first[1])
        for text in first[0]:
            self.assertLess(len(text), 200)

    def test_strings_with_control_and_non_ascii_characters_round_trip(self):
        weird = tamper(self.result, reasons=("tab\t newline\n quote\" backslash\\ é 中 \U0001f600 \ud800",), strategy_name="é")
        root = tempfile.mkdtemp()
        run_id = save_run(root, weird, format_version=2)
        self.assertEqual(load_run(root, run_id).result.reasons, weird.reasons)
        with open(os.path.join(root, run_id + ".json"), "rb") as handle:
            handle.read().decode("ascii")


class HygieneTest(Base):
    def test_storage_path_makes_no_network_process_or_environment_access(self):
        def forbidden(*a, **k):
            raise AssertionError("forbidden call")

        with patch.object(socket, "socket", forbidden), patch.object(socket, "create_connection", forbidden), \
                patch.object(socket, "getaddrinfo", forbidden), patch.object(os, "system", forbidden), \
                patch.object(os, "popen", forbidden), patch.object(os, "putenv", forbidden), \
                patch.object(os, "fork", forbidden), patch.object(os, "execv", forbidden), patch("os.getenv", forbidden):
            import subprocess
            with patch.object(subprocess, "Popen", forbidden), patch.object(type(os.environ), "get", forbidden):
                run_id = self.save()
                self.assertEqual(load_run(self.root, run_id).result, self.result)

    def test_source_has_no_dynamic_import_pickle_or_cli(self):
        with open(os.path.join(HERE, "backtest", "runstore.py"), encoding="utf-8") as handle:
            text = handle.read()
        for needle in ("pickle", "marshal", "importlib", "__import__", "eval(", "exec(", "subprocess", "socket", "environ", "getenv", "argparse", "__main__", "shelve", "ctypes"):
            self.assertNotIn(needle, text, needle)

    def test_files_are_created_private(self):
        run_id = self.save()
        mode = stat.S_IMODE(os.stat(self.path(run_id + ".json")).st_mode)
        self.assertEqual(mode & 0o077, 0)

    def test_unsupported_platform_fails_closed_with_no_fallback(self):
        with patch.object(os, "supports_dir_fd", set()):
            with self.assertRaises(RunUnsupportedError):
                self.save()
            with self.assertRaises(RunUnsupportedError):
                load_run(self.root, "run-" + "0" * 32)
        self.assertEqual(self.listing(), [])
        with patch.object(os, "link", side_effect=OSError(errno.EPERM, "no hard links")):
            with self.assertRaises(RunUnsupportedError):
                self.save()
        self.assertEqual(self.listing(), [])  # nothing stored, nothing left behind, no rename fallback

    def test_trade_and_open_position_tables_match_the_engine_types(self):
        from backtest.engine import OpenPosition, Trade
        self.assertEqual(set(runstore._TRADE_KINDS), {f.name for f in dataclasses.fields(Trade)})
        self.assertEqual(set(runstore._OPEN_KINDS), {f.name for f in dataclasses.fields(OpenPosition)})


# A format_version 1 record written by the code before source identity v2 (engine_version stage1-pr5-v1), verbatim.
LEGACY_V1_RECORD = (
    '{"body":{"git_commit":{"reason":"child processes are prohibited in Stage 1, so the git commit cannot be read","status":"unavailable"},"record_kind":"hypergrok.backtest.run","result":{"config":[["initial_equity","1"],["taker_fee_bps","0"],["slippage_bps","0"],["score_start_ms","0"],["score_end_ms","0"]],"config_sha256":null,"counters":[],"dataset_files":[["candles.csv","db9bb4fd0d2c6dda7396c0e8020b758b90a0c26773187f6079219a0b74e34139"],["manifest.json","6c0713df65eab272600fd93de4e3594b316a452809c55bc03ee1082a06aab894"],["sources.json","bab13673755c361c48272b1213cb5e2833364e76e083af2041dce886f92bde08"]],"decisions":0,"engine_source_files":[["engine.py","326e8d98f6b3036fa87c47fda477bb413ad59af06be563450169499a884d62c3"],["evaluator.py","e6aec2c4e2f765bfbe494489ceebddf25f354f47c23a9cf8d8e0dabca2b8c457"],["dsl.py","0a041caa2e12ee3d222e9ed47cd862679eb2d64ad399da2e0c2300029e5824b9"],["dataset.py","0e4ea2804ef3d87a9c82ec1968c1e8c99b541870847c9df55ff55af685eb6ed2"]],"engine_source_sha256":"0b26de18fe01b63ec2b2942a27039aa037cac261da93c1d1461a9850e80f7c1a","engine_version":"stage1-pr5-v1","equity_curve":[],"g7_status":"run evidence returned in memory only; durable run-directory storage and the engine git commit are a follow-up requirement","limitations":["Funding cash flow not modelled; funding_rate is a signal input only (docs/STAGE1_DECISIONS.md 3.1).","Fee schedule and slippage are the explicit inputs given; neither is verified against any exchange.","OHLC ambiguity: when one bar touches both stop and target the stop is assumed first. Stop and target fills have no known time inside their bar.","Candles do not reconstruct spreads, liquidity, queue position, partial fills or latency. Fills are not claimed to be realistic.","No exchange liquidation, margin or leverage is modelled. Entries that cannot be funded from realised equity are rejected.","No lot-size or tick rounding. Decimal arithmetic uses the evaluator\'s 50-digit context.","Max drawdown is sampled at simulated bar closes on marked equity; intrabar drawdown is not seen.","A position open at the end of the scoring interval is marked at the last simulated close, not closed, and is excluded from completed-trade statistics.","The whole scoring interval is a single fold. No holdout or out-of-sample split exists, so the 100-trade threshold is not evaluated and the highest verdict is EXPLORATORY.","Hashes show internal consistency only. G-7 is not fully satisfied: results are not durably stored and no git commit is recorded (follow-up requirement).","A backtest describes this data under these assumptions. It does not show future profitability."],"manifest_sha256":"6c0713df65eab272600fd93de4e3594b316a452809c55bc03ee1082a06aab894","metrics":[],"open_position":null,"reasons":["score_start_ms must be less than score_end_ms"],"runtime":[["python_version","3.14.4"],["python_implementation","cpython"],["decimal_precision","50"],["decimal_rounding","ROUND_HALF_EVEN"]],"simulated_bars":0,"strategy_content":"{\\"bar_lookback\\":0,\\"definitions\\":[],\\"dsl_version\\":1,\\"entry_long\\":{\\"op\\":\\"eq\\",\\"operands\\":[{\\"op\\":\\"bar\\",\\"operands\\":[],\\"params\\":[[\\"field\\",\\"close\\"],[\\"offset\\",0]]},{\\"op\\":\\"const\\",\\"operands\\":[],\\"params\\":[[\\"value\\",{\\"decimal\\":\\"110\\"}]]}],\\"params\\":[]},\\"entry_short\\":null,\\"exit\\":null,\\"funding_lookback\\":0,\\"name\\":\\"fixture\\",\\"node_count\\":3,\\"sizing\\":{\\"mode\\":\\"fixed_notional\\",\\"value\\":{\\"decimal\\":\\"1000\\"}},\\"stop\\":{\\"kind\\":\\"percent\\",\\"value\\":{\\"decimal\\":\\"5\\"},\\"window\\":null},\\"take_profit\\":null}","strategy_name":"fixture","strategy_sha256":"d4ecbd6439c15d359fe1692f479a0a695723213d5e3967d5aabb4f274afcdeeb","trades":[],"verdict":"NO RESULT / INSUFFICIENT DATA"},"source_evidence":{"complete_source_snapshot":false,"covers":["engine.py","evaluator.py","dsl.py","dataset.py"],"dataset_bytes_stored":false,"kind":"source_hashes_only","replayable_from_record_alone":false},"storage_limitations":["This record is local-file bookkeeping. It is not tamper-proof and cannot prove trusted first-read provenance: anyone who can write the directory can delete a run or rewrite it with consistent hashes.","Append-only behaviour is not enforced. Only accidental overwrite is refused, and only inconsistent edits are detected.","The git commit is unavailable (child processes are prohibited in Stage 1). The engine source hash covers only the listed engine files and is not a complete source snapshot.","The dataset bytes and the engine source are not stored. Replay needs the dataset bundle matching the stored hashes and the engine source matching the stored hash.","A stored run is evidence about one dataset under stated assumptions. It is not a Risk PASS or trade approval and does not show future profitability."],"storage_status":{"meaning":"written before atomic publication; this record cannot attest its own publication or durability","status":"pending_publication"}},"body_sha256":"5e19997c606c7844598ac3b0fcb849f753ec680e134fc32dd46078f98ad36f96","format_version":1,"run_id":"run-5e19997c606c7844598ac3b0fcb849f7"}'
).encode("ascii")
LEGACY_V1_RUN_ID = "run-5e19997c606c7844598ac3b0fcb849f7"
LEGACY_V1_DIGEST = "0b26de18fe01b63ec2b2942a27039aa037cac261da93c1d1461a9850e80f7c1a"


def rehash(tree):
    """Re-seal an edited record so only the field under test can be the reason it is refused."""
    body = runstore._canonical_bytes(tree["body"])
    tree["body_sha256"] = runstore._sha256_bytes(body)
    tree["run_id"] = "run-" + tree["body_sha256"][:32]
    return runstore._canonical_bytes(tree)


def flip(h):
    return ("0" if h[0] != "0" else "1") + h[1:]


class SourceIdentityV2Test(Base):
    def tree(self):
        return json.loads(self.raw(self.save()))

    def refused(self, mutate, error=RunIntegrityError):
        tree = self.tree()
        mutate(tree["body"])
        with self.assertRaises(error):
            runstore.decode_record(rehash(tree))
        for name in self.listing():
            os.unlink(self.path(name))

    def test_new_records_are_v2_with_separate_engine_loader_and_storage_identities(self):
        stored = load_run(self.root, self.save())
        self.assertEqual((stored.format_version, stored.source_scheme), (2, "hypergrok.engine-source.v2"))
        self.assertEqual({n for n, _ in stored.source_components}, {"dataset_loader", "storage"})
        body = json.loads(self.raw(stored.run_id))["body"]
        comps = body["source_identity"]["components"]
        self.assertEqual([p for p, _ in comps["storage"]["files"]], ["backtest/runstore.py"])
        self.assertEqual([p for p, _ in comps["dataset_loader"]["files"]], ["backtest/dataset.py", "dataset_core.py"])
        engine_paths = [p for p, _ in body["result"]["engine_source_files"]]
        self.assertIn("dataset_core.py", engine_paths)
        self.assertNotIn("backtest/runstore.py", engine_paths)
        self.assertTrue(body["source_evidence"]["identity_is_not_replayability"])
        self.assertFalse(body["source_evidence"]["replayable_from_record_alone"])
        self.assertEqual(runstore.compare_local_source(stored), ())

    def test_storage_only_change_moves_storage_identity_and_not_the_engine_identity(self):
        first = load_run(self.root, self.save())
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda path: original(path) + (b" " if path.name == "runstore.py" else b"")):
            with tempfile.TemporaryDirectory() as other:
                second = load_run(other, save_run(other, self.result, format_version=2))
            self.assertTrue(runstore.compare_local_source(first))  # local storage source now differs from the record
        a, b = dict(first.source_components), dict(second.source_components)
        self.assertEqual(a["dataset_loader"], b["dataset_loader"])
        self.assertNotEqual(a["storage"], b["storage"])
        self.assertEqual(first.result.engine_source_sha256, second.result.engine_source_sha256)

    def test_local_source_comparison_reports_each_changed_path_without_invalidating_the_record(self):
        stored = load_run(self.root, self.save())
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda path: original(path) + (b" " if path.name == "dataset_core.py" else b"")):
            problems = runstore.compare_local_source(stored)
        self.assertIn("dataset_core.py: local bytes differ from the recorded hash", problems)
        self.assertTrue(any(line.startswith("dataset_loader:") for line in problems))
        self.assertEqual(len(problems), 2)
        self.assertEqual(load_run(self.root, stored.run_id).result, self.result)

    def test_v2_tampering_with_manifest_components_or_scheme_is_refused(self):
        def comp(b, name):
            return b["source_identity"]["components"][name]
        cases = {
            "engine file hash": lambda b: b["result"]["engine_source_files"][0].__setitem__(1, flip(b["result"]["engine_source_files"][0][1])),
            "engine digest": lambda b: b["result"].__setitem__("engine_source_sha256", flip(b["result"]["engine_source_sha256"])),
            "engine path": lambda b: b["result"]["engine_source_files"][0].__setitem__(0, "backtest/__init__.pyc"),
            "engine duplicate": lambda b: b["result"]["engine_source_files"].append(list(b["result"]["engine_source_files"][-1])),
            "engine unsorted": lambda b: b["result"]["engine_source_files"].reverse(),
            "engine dropped file": lambda b: b["result"]["engine_source_files"].pop(),
            "engine v1 formula": lambda b: b["result"].__setitem__("engine_source_sha256", runstore._engine.legacy_source_digest(
                [tuple(e) for e in b["result"]["engine_source_files"]])),
            "loader digest": lambda b: comp(b, "dataset_loader").__setitem__("sha256", flip(comp(b, "dataset_loader")["sha256"])),
            "loader file not in engine": lambda b: comp(b, "dataset_loader")["files"].__setitem__(0, ["backtest/other.py", "a" * 64]),
            "loader empty": lambda b: comp(b, "dataset_loader").__setitem__("files", []),
            "storage digest": lambda b: comp(b, "storage").__setitem__("sha256", flip(comp(b, "storage")["sha256"])),
            "storage file hash": lambda b: comp(b, "storage")["files"][0].__setitem__(1, flip(comp(b, "storage")["files"][0][1])),
            "storage inside engine": lambda b: comp(b, "storage").update(
                files=[b["result"]["engine_source_files"][0]], sha256=runstore._engine.source_manifest_digest(
                    runstore._engine.STORAGE_SCHEME, [tuple(b["result"]["engine_source_files"][0])])),
            "storage null": lambda b: b["source_identity"]["components"].__setitem__("storage", None),
            "loader null": lambda b: b["source_identity"]["components"].__setitem__("dataset_loader", None),
            "extra component": lambda b: b["source_identity"]["components"].__setitem__("extra", None),
            "missing component": lambda b: b["source_identity"]["components"].pop("storage"),
            "source_identity missing": lambda b: b.pop("source_identity"),
            "source_identity extra key": lambda b: b["source_identity"].__setitem__("note", "x"),
            "evidence is the v1 statement": lambda b: b.__setitem__("source_evidence", dict(runstore.SOURCE_EVIDENCE_V1)),
            "evidence claims replayable": lambda b: b["source_evidence"].__setitem__("replayable_from_record_alone", True),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.refused(mutate)

    def test_unknown_scheme_versions_are_unsupported_not_corrupt(self):
        self.refused(lambda b: b["source_identity"].__setitem__("scheme", "hypergrok.engine-source.v3"), RunUnsupportedError)
        self.refused(lambda b: b["source_identity"]["components"]["storage"].__setitem__("scheme", "hypergrok.storage-source.v2"), RunUnsupportedError)
        self.refused(lambda b: b["source_identity"]["components"]["dataset_loader"].__setitem__("scheme", "x"), RunUnsupportedError)

    def test_a_result_without_engine_identity_must_have_null_components(self):
        failed = tamper(self.result, engine_source_files=(), engine_source_sha256=None)
        stored = load_run(self.root, save_run(self.root, failed, format_version=2))
        self.assertEqual(stored.source_components, ())
        tree = json.loads(runstore._encode_record(failed, 2)[1])
        donor = json.loads(runstore._encode_record(self.result, 2)[1])
        tree["body"]["source_identity"]["components"]["storage"] = donor["body"]["source_identity"]["components"]["storage"]
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))

    def test_save_refuses_a_result_that_is_not_the_current_engine_manifest_or_when_storage_cannot_be_hashed(self):
        short = self.result.engine_source_files[:-1]
        stale = tamper(self.result, engine_source_files=short,
                       engine_source_sha256=runstore._engine.source_manifest_digest(runstore._engine.ENGINE_SCHEME, short))
        with self.assertRaises(RunStoreError):
            save_run(self.root, stale, format_version=2)
        with patch.object(runstore._engine, "storage_sources", side_effect=OSError("gone")):
            with self.assertRaises(RunStoreError):
                save_run(self.root, self.result, format_version=2)
        self.assertEqual(self.listing(), [])


class SourceIdentityCorrectionsTest(Base):
    """Audit findings 1 and 2: exact loader/engine and storage manifest relationships. Offline, synthetic."""
    def comp(self, b, name):
        return b["source_identity"]["components"][name]

    def set_files(self, b, name, files):
        scheme = runstore._engine.LOADER_SCHEME if name == "dataset_loader" else runstore._engine.STORAGE_SCHEME
        c = self.comp(b, name)
        c["files"] = files
        c["sha256"] = runstore._engine.source_manifest_digest(scheme, [tuple(e) for e in files])  # internally consistent digest

    def refused(self, mutate, error=RunIntegrityError):
        tree = json.loads(self.raw(self.save()))
        mutate(tree["body"])
        with self.assertRaises(error):
            runstore.decode_record(rehash(tree))
        for name in self.listing():
            os.unlink(self.path(name))

    def test_loader_manifest_must_equal_the_engine_entries_exactly(self):
        def digest_changed(b):  # same paths, one digest differs from the engine entry, component digest recomputed
            files = [list(e) for e in self.comp(b, "dataset_loader")["files"]]
            files[0][1] = flip(files[0][1])
            self.set_files(b, "dataset_loader", files)

        def omitted(b):
            self.set_files(b, "dataset_loader", self.comp(b, "dataset_loader")["files"][:1])

        def added(b):  # a real engine entry that is not a declared loader path
            extra = next(e for e in b["result"]["engine_source_files"] if e[0] == "backtest/dsl.py")
            self.set_files(b, "dataset_loader", sorted(self.comp(b, "dataset_loader")["files"] + [extra]))

        def duplicated(b):
            files = self.comp(b, "dataset_loader")["files"]
            c = self.comp(b, "dataset_loader")
            c["files"] = files + [files[-1]]
            c["sha256"] = "0" * 64
        cases = {"digest mismatch": digest_changed, "path omitted": omitted, "path added": added, "duplicate": duplicated,
                 "swapped": lambda b: self.comp(b, "dataset_loader").update(files=self.comp(b, "dataset_loader")["files"][::-1])}
        for name, mutate in cases.items():
            with self.subTest(name):
                self.refused(mutate)

    def set_engine_files(self, b, files):
        b["result"]["engine_source_files"] = files
        try:  # internally consistent digest where the scheme allows one; otherwise a bogus one (refused either way)
            digest = runstore._engine.source_manifest_digest(runstore._engine.ENGINE_SCHEME, [tuple(e) for e in files])
        except Exception:
            digest = "0" * 64
        b["result"]["engine_source_sha256"] = digest

    def test_engine_manifest_must_be_exactly_the_declared_paths(self):
        paths = runstore._engine.ENGINE_SOURCE_PATHS
        engine = lambda b: [list(e) for e in b["result"]["engine_source_files"]]
        cases = {}
        for i, path in enumerate(paths):
            cases["omitted " + path] = lambda b, i=i: self.set_engine_files(b, engine(b)[:i] + engine(b)[i + 1:])
        cases["extra path"] = lambda b: self.set_engine_files(b, sorted(engine(b) + [["zz_extra.py", "a" * 64]]))
        cases["renamed path"] = lambda b: self.set_engine_files(b, [["aa_" + e[0], e[1]] if k == 0 else e for k, e in enumerate(engine(b))])
        cases["duplicate"] = lambda b: self.set_engine_files(b, engine(b) + [engine(b)[-1]])
        cases["unsorted"] = lambda b: self.set_engine_files(b, engine(b)[::-1])
        cases["empty"] = lambda b: self.set_engine_files(b, [])
        for name, mutate in cases.items():
            with self.subTest(name):
                self.refused(mutate)
        stored = load_run(self.root, self.save())  # an ordinary valid v2 record still saves, decodes and loads
        self.assertEqual((stored.format_version, stored.result), (2, self.result))

    def test_storage_manifest_must_be_the_declared_one(self):
        runstore_entry = lambda b: self.comp(b, "storage")["files"][0]
        dsl_entry = lambda b: next(e for e in b["result"]["engine_source_files"] if e[0] == "backtest/dsl.py")
        cases = {
            "omitted": lambda b: self.comp(b, "storage").update(files=[], sha256="0" * 64),
            "added": lambda b: self.set_files(b, "storage", [runstore_entry(b), ["zz_extra.py", "a" * 64]]),
            "renamed": lambda b: self.set_files(b, "storage", [["backtest/other.py", runstore_entry(b)[1]]]),
            "engine file instead": lambda b: self.set_files(b, "storage", [dsl_entry(b)]),
            "digest mismatch": lambda b: self.comp(b, "storage").__setitem__("sha256", flip(self.comp(b, "storage")["sha256"])),
            "malformed path": lambda b: self.comp(b, "storage").__setitem__("files", [["../runstore.py", "a" * 64]]),
            "duplicate": lambda b: self.comp(b, "storage").__setitem__("files", [runstore_entry(b), runstore_entry(b)]),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.refused(mutate)

    def test_save_builds_only_from_the_declared_storage_manifest(self):
        eng = runstore._engine
        for declared in ((), ("backtest/dsl.py", "backtest/runstore.py"), ("backtest/evaluator.py",), ("backtest/runstore.py", "backtest/nope.py")):
            with self.subTest(declared):
                with patch.object(eng, "STORAGE_SOURCE_PATHS", declared):
                    with self.assertRaises((RunStoreError, RunIntegrityError)):
                        save_run(self.root, self.result, format_version=2)
                self.assertEqual(self.listing(), [])
        stored = load_run(self.root, self.save())  # an ordinary valid v2 record still saves, decodes and loads
        self.assertEqual((stored.format_version, stored.result), (2, self.result))

    def test_local_comparison_uses_the_current_declared_manifests_and_reports_each_path(self):
        eng = runstore._engine
        stored = load_run(self.root, self.save())
        self.assertEqual(runstore.compare_local_source(stored), ())
        with patch.object(eng, "STORAGE_SOURCE_PATHS", ("backtest/dsl.py", "backtest/runstore.py")):
            self.assertIn("storage: backtest/dsl.py: in the current manifest but missing from the record", runstore.compare_local_source(stored))
        with patch.object(eng, "STORAGE_SOURCE_PATHS", ("backtest/evaluator.py",)):
            self.assertIn("storage: backtest/runstore.py: in the record but not in the current manifest", runstore.compare_local_source(stored))
        with patch.object(eng, "LOADER_SOURCE_PATHS", ("backtest/dataset.py",)):
            self.assertIn("dataset_loader: dataset_core.py: in the record but not in the current manifest", runstore.compare_local_source(stored))
        with patch.object(eng, "ENGINE_SOURCE_PATHS", eng.ENGINE_SOURCE_PATHS + ("backtest/new_module.py",)):
            self.assertIn("engine: backtest/new_module.py: in the current manifest but missing from the record", runstore.compare_local_source(stored))
        omitted = dataclasses.replace(stored, source_component_files=tuple((n, ()) for n, _ in stored.source_component_files))
        lines = runstore.compare_local_source(omitted)  # a record with its storage file omitted is reported, not accepted
        self.assertIn("storage: backtest/runstore.py: in the current manifest but missing from the record", lines)

    def test_local_comparison_reports_a_changed_or_unreadable_local_storage_file(self):
        stored = load_run(self.root, self.save())
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda path: original(path) + (b" " if path.name == "runstore.py" else b"")):
            self.assertIn("backtest/runstore.py: local bytes differ from the recorded hash", runstore.compare_local_source(stored))
        with patch.object(Path, "is_file", lambda path: False):
            lines = runstore.compare_local_source(stored)
        self.assertIn("backtest/runstore.py: unreadable or not a regular local file", lines)
        self.assertFalse([l for l in lines if str(Path(__file__).parent) in l])


class LegacyV1Test(unittest.TestCase):
    def test_a_stored_v1_record_decodes_and_verifies_exactly_as_before(self):
        stored = runstore.decode_record(LEGACY_V1_RECORD, LEGACY_V1_RUN_ID)
        self.assertEqual((stored.format_version, stored.run_id, stored.source_scheme), (1, LEGACY_V1_RUN_ID, "legacy-v1"))
        self.assertEqual(stored.source_components, ())
        self.assertEqual(stored.result.engine_source_sha256, LEGACY_V1_DIGEST)
        self.assertEqual([n for n, _ in stored.result.engine_source_files], ["engine.py", "evaluator.py", "dsl.py", "dataset.py"])
        self.assertEqual(stored.result.engine_version, "stage1-pr5-v1")
        self.assertEqual(runstore._canonical_bytes(json.loads(LEGACY_V1_RECORD)), LEGACY_V1_RECORD)  # byte-canonical, never rewritten

    def test_a_v1_record_loads_from_disk_and_is_not_given_a_v2_identity(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, LEGACY_V1_RUN_ID + ".json"), "wb") as handle:
                handle.write(LEGACY_V1_RECORD)
            stored = load_run(root, LEGACY_V1_RUN_ID)
        self.assertEqual(stored.source_scheme, "legacy-v1")
        self.assertNotIn(b"source_identity", LEGACY_V1_RECORD)
        self.assertNotIn(b"dataset_core", LEGACY_V1_RECORD)
        problems = runstore.compare_local_source(stored)  # legacy names map to backtest/<name>; the sources have moved on
        self.assertTrue(any(line.startswith("backtest/engine.py:") for line in problems))

    def test_v1_verification_is_not_loosened_or_reinterpreted(self):
        def refused(mutate):
            tree = json.loads(LEGACY_V1_RECORD)
            mutate(tree["body"])
            with self.assertRaises(RunIntegrityError):
                runstore.decode_record(rehash(tree))
        refused(lambda b: b["result"].__setitem__("engine_source_sha256", "0" * 64))
        refused(lambda b: b["result"]["engine_source_files"][0].__setitem__(1, "0" * 64))
        refused(lambda b: b["result"]["engine_source_files"].reverse())  # the original order is part of the v1 contract
        refused(lambda b: b.__setitem__("source_evidence", dict(runstore.SOURCE_EVIDENCE_V2)))
        refused(lambda b: b.__setitem__("source_identity", {}))
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(LEGACY_V1_RECORD, "run-" + "0" * 32)
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(LEGACY_V1_RECORD[:-1] + b" }")

    def test_a_record_cannot_be_relabelled_between_v1_and_v2(self):
        tree = json.loads(runstore._encode_record(trade_result(), 2)[1])
        tree["format_version"] = 1
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))
        tree = json.loads(LEGACY_V1_RECORD)
        tree["format_version"] = 2
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))


# A format_version 2 record written by the code on main before Stage 2 R3 (default writer was v2), verbatim and frozen.
LEGACY_V2_RUN_ID = 'run-8df0e91755d407057f124d8ed10ca15a'
LEGACY_V2_RECORD = ('{"body":{"git_commit":{"reason":"child processes are prohibited in Stage 1, so the git commit cannot be read","status":"unavailable"},"record_kind":"hypergrok.backtest.run","result":{"config":[["initial_equity","1"],["taker_fee_bps","0"],["slippage_bps","0"],["score_start_ms","0"],["score_end_ms","0"]],"config_sha256":null,"counters":[],"dataset_files":[["candles.csv","db9bb4fd0d2c6dda7396c0e8020b758b90a0c26773187f6079219a0b74e34139"],["manifest.json","6c0713df65eab272600fd93de4e3594b316a452809c55bc03ee1082a06aab894"],["sources.json","bab13673755c361c48272b1213cb5e2833364e76e083af2041dce886f92bde08"]],"decisions":0,"engine_source_files":[["backtest/__init__.py","42525b528a9f019d0b3a07911495de26dfebe63aef017b28a37ba7ec253bcc87"],["backtest/dataset.py","0e4ea2804ef3d87a9c82ec1968c1e8c99b541870847c9df55ff55af685eb6ed2"],["backtest/dsl.py","0a041caa2e12ee3d222e9ed47cd862679eb2d64ad399da2e0c2300029e5824b9"],["backtest/engine.py","ba8e535466bf70d01fceefb61a53b3357c1614a89a463dd30b5d8a738c92ce55"],["backtest/evaluator.py","e6aec2c4e2f765bfbe494489ceebddf25f354f47c23a9cf8d8e0dabca2b8c457"],["dataset_core.py","87feb978f5f89efa548e3b8144da8a5ef81d78dccb36b9270c5f3c9beb7aa958"]],"engine_source_sha256":"0f9688ff7026c7d4e63cd5d0e71c40b506f5224282357b25d4df94d8caff50b5","engine_version":"stage1-source-identity-v2","equity_curve":[],"g7_status":"run evidence returned in memory only; durable run-directory storage and the engine git commit are a follow-up requirement","limitations":["Funding cash flow not modelled; funding_rate is a signal input only (docs/STAGE1_DECISIONS.md 3.1).","Fee schedule and slippage are the explicit inputs given; neither is verified against any exchange.","OHLC ambiguity: when one bar touches both stop and target the stop is assumed first. Stop and target fills have no known time inside their bar.","Candles do not reconstruct spreads, liquidity, queue position, partial fills or latency. Fills are not claimed to be realistic.","No exchange liquidation, margin or leverage is modelled. Entries that cannot be funded from realised equity are rejected.","No lot-size or tick rounding. Decimal arithmetic uses the evaluator\'s 50-digit context.","Max drawdown is sampled at simulated bar closes on marked equity; intrabar drawdown is not seen.","A position open at the end of the scoring interval is marked at the last simulated close, not closed, and is excluded from completed-trade statistics.","The whole scoring interval is a single fold. No holdout or out-of-sample split exists, so the 100-trade threshold is not evaluated and the highest verdict is EXPLORATORY.","Hashes show internal consistency only. G-7 is not fully satisfied: results are not durably stored and no git commit is recorded (follow-up requirement).","A backtest describes this data under these assumptions. It does not show future profitability."],"manifest_sha256":"6c0713df65eab272600fd93de4e3594b316a452809c55bc03ee1082a06aab894","metrics":[],"open_position":null,"reasons":["score_start_ms must be less than score_end_ms"],"runtime":[["python_version","3.14.4"],["python_implementation","cpython"],["decimal_precision","50"],["decimal_rounding","ROUND_HALF_EVEN"]],"simulated_bars":0,"strategy_content":"{\\"bar_lookback\\":0,\\"definitions\\":[],\\"dsl_version\\":1,\\"entry_long\\":{\\"op\\":\\"eq\\",\\"operands\\":[{\\"op\\":\\"bar\\",\\"operands\\":[],\\"params\\":[[\\"field\\",\\"close\\"],[\\"offset\\",0]]},{\\"op\\":\\"const\\",\\"operands\\":[],\\"params\\":[[\\"value\\",{\\"decimal\\":\\"110\\"}]]}],\\"params\\":[]},\\"entry_short\\":null,\\"exit\\":null,\\"funding_lookback\\":0,\\"name\\":\\"fixture\\",\\"node_count\\":3,\\"sizing\\":{\\"mode\\":\\"fixed_notional\\",\\"value\\":{\\"decimal\\":\\"1000\\"}},\\"stop\\":{\\"kind\\":\\"percent\\",\\"value\\":{\\"decimal\\":\\"5\\"},\\"window\\":null},\\"take_profit\\":null}","strategy_name":"fixture","strategy_sha256":"d4ecbd6439c15d359fe1692f479a0a695723213d5e3967d5aabb4f274afcdeeb","trades":[],"verdict":"NO RESULT / INSUFFICIENT DATA"},"source_evidence":{"complete_source_snapshot":false,"dataset_bytes_stored":false,"hashes_are_not_tamper_proof":true,"identity_is_not_replayability":true,"kind":"source_hashes_only","replayable_from_record_alone":false},"source_identity":{"components":{"dataset_loader":{"files":[["backtest/dataset.py","0e4ea2804ef3d87a9c82ec1968c1e8c99b541870847c9df55ff55af685eb6ed2"],["dataset_core.py","87feb978f5f89efa548e3b8144da8a5ef81d78dccb36b9270c5f3c9beb7aa958"]],"scheme":"hypergrok.dataset-loader.v1","sha256":"09a16ea9dacb01fa877764a45c8bee987ef43e9163b1c8e13f6aa84a44dbe7a7"},"storage":{"files":[["backtest/runstore.py","9b65553515eadbf229ae92cfa48e4c9d88ee1b1c4017368ea69ab476af8b3ae4"]],"scheme":"hypergrok.storage-source.v1","sha256":"8b3b38d070bb9d0c5f06affef5fbb86b2038b2bcab9c4a0de69d0bab159bc7c8"}},"scheme":"hypergrok.engine-source.v2"},"storage_limitations":["This record is local-file bookkeeping. It is not tamper-proof and cannot prove trusted first-read provenance: anyone who can write the directory can delete a run or rewrite it with consistent hashes.","Append-only behaviour is not enforced. Only accidental overwrite is refused, and only inconsistent edits are detected.","The git commit is unavailable (child processes are prohibited in Stage 1). The engine source hash covers only the listed engine files and is not a complete source snapshot.","The dataset bytes and the engine source are not stored. Replay needs the dataset bundle matching the stored hashes and the engine source matching the stored hash.","A stored run is evidence about one dataset under stated assumptions. It is not a Risk PASS or trade approval and does not show future profitability."],"storage_status":{"meaning":"written before atomic publication; this record cannot attest its own publication or durability","status":"pending_publication"}},"body_sha256":"8df0e91755d407057f124d8ed10ca15a9bcc4fb441d4499887ab34d2b6f31e0f","format_version":2,"run_id":"run-8df0e91755d407057f124d8ed10ca15a"}').encode("ascii")


class LegacyV2FixtureTest(unittest.TestCase):
    def test_the_committed_v2_record_decodes_to_exactly_the_same_values_and_bytes(self):
        stored = runstore.decode_record(LEGACY_V2_RECORD, LEGACY_V2_RUN_ID)
        self.assertEqual((stored.format_version, stored.run_id, stored.source_scheme), (2, LEGACY_V2_RUN_ID, "hypergrok.engine-source.v2"))
        self.assertEqual(stored.body_sha256, json.loads(LEGACY_V2_RECORD)["body_sha256"])
        self.assertEqual(stored.body_sha256[:32], LEGACY_V2_RUN_ID[4:])
        self.assertEqual(runstore._canonical_bytes(json.loads(LEGACY_V2_RECORD)), LEGACY_V2_RECORD)
        self.assertIsNone(stored.reproducibility)
        self.assertEqual(stored.storage_limitations, tuple(runstore.STORAGE_LIMITATIONS))
        self.assertEqual(json.loads(LEGACY_V2_RECORD)["body"]["source_evidence"], runstore.SOURCE_EVIDENCE_V2)
        self.assertNotIn(b"reproducibility", LEGACY_V2_RECORD)

    def test_v2_strict_key_sets_are_unchanged_and_a_reproducibility_key_is_refused(self):
        tree = json.loads(LEGACY_V2_RECORD)
        tree["body"]["reproducibility"] = {"scheme": runstore.REPRODUCIBILITY_SCHEME}
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))
        for key in list(json.loads(LEGACY_V2_RECORD)["body"]):
            tree = json.loads(LEGACY_V2_RECORD)
            del tree["body"][key]
            with self.assertRaises(RunIntegrityError, msg=key):
                runstore.decode_record(rehash(tree))
        tree = json.loads(LEGACY_V2_RECORD)
        tree["body"]["extra"] = 1
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))
        tree = json.loads(LEGACY_V2_RECORD)
        tree["body"]["source_evidence"] = dict(runstore.SOURCE_EVIDENCE_V3)
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))

    def test_default_writer_switch_changes_neither_v1_nor_v2_bytes(self):
        self.assertEqual(runstore.FORMAT_VERSION, 3)
        stored = runstore.decode_record(LEGACY_V2_RECORD)
        again = runstore._encode_record(no_result(), 2)  # the explicit v2 writer is unchanged except for the host runtime values
        self.assertEqual(json.loads(again[1])["body"]["source_evidence"], json.loads(LEGACY_V2_RECORD)["body"]["source_evidence"])
        self.assertEqual(sorted(json.loads(again[1])["body"]), sorted(json.loads(LEGACY_V2_RECORD)["body"]))
        self.assertEqual(runstore.decode_record(LEGACY_V2_RECORD), stored)
        self.assertEqual(runstore.decode_record(LEGACY_V1_RECORD, LEGACY_V1_RUN_ID).format_version, 1)


def _archive_module():
    import backtest_archive
    return backtest_archive


class V3Base(unittest.TestCase):
    """A real R2 archive (sources and one dataset bundle) next to a run store, all in temporary directories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.arc = _archive_module()
        self.root = os.path.join(self.tmp.name, "runs")
        self.store = os.path.join(self.tmp.name, "store")
        os.mkdir(self.root)
        os.mkdir(self.store)
        rows = TradeMechanicsTest().long_rows((111, 125, 110, 120))
        self.bundle = os.path.join(self.tmp.name, "bundle")
        os.mkdir(self.bundle)
        from test_research_dataset import FixtureReader, META, parameters, write_bundle
        from test_backtest_engine import candle
        from backtest.dataset import load_dataset
        write_bundle(self.bundle, parameters(len(rows)), FixtureReader(META, [candle(i, *r) for i, r in enumerate(rows)]))
        self.result = run_backtest(doc(entry_long=close_is(110), stop={"percent": "5"}, take_profit={"percent": "10"}),
                                   load_dataset(self.bundle), cfg(len(rows)))
        self.sources = self.arc.store_sources(self.store)
        self.dataset = self.arc.store_dataset(self.store, self.bundle)

    def save(self, result=None):
        return repro.store_run(self.root, result or self.result, self.store)

    def tree(self):
        return json.loads(runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store))[1])

    def refused(self, mutate, error=RunIntegrityError):
        tree = self.tree()
        mutate(tree["body"])
        with self.assertRaises(error):
            runstore.decode_record(rehash(tree))

    def nothing_written(self):
        self.assertEqual(os.listdir(self.root), [])


class V3WriterTest(V3Base):
    def test_default_writer_is_v3_and_round_trips_with_verified_archive_references(self):
        stored = repro.store_run(self.root, self.result, self.store)
        self.assertEqual((stored.format_version, stored.storage_status), (3, runstore.STATUS_DURABLY_STORED))
        loaded = load_run(self.root, stored.run_id)
        self.assertEqual(loaded.result, self.result)
        block = loaded.reproducibility
        self.assertEqual(block["replay"], {"status": "not_attempted"})
        self.assertEqual(block["dataset_archive"]["bundle_manifest_sha256"], self.dataset.bundle_manifest_sha256)
        self.assertEqual(block["dataset_archive"]["entries"], [list(e) for e in self.dataset.entries])
        self.assertEqual(block["dataset_archive"]["entries_digest"], self.arc.entries_digest(self.dataset.entries))
        self.assertEqual(block["source_archive"]["engine"]["sha256"], self.sources.engine_digest)
        self.assertEqual(block["source_archive"]["dataset_loader"]["sha256"], self.sources.loader_digest)
        self.assertEqual(block["source_archive"]["storage"]["sha256"], self.sources.storage_digest)
        self.assertEqual(loaded.source_scheme, "hypergrok.engine-source.v2")
        self.assertEqual(loaded.storage_limitations, runstore.STORAGE_LIMITATIONS_V3)
        self.assertEqual(runstore.compare_local_source(loaded), ())

    def test_v3_evidence_statement_keeps_the_truthful_limits(self):
        e = runstore.SOURCE_EVIDENCE_V3
        self.assertEqual((e["replay_status"], e["replayable_from_record_alone"], e["signed"], e["external_timestamp"]), ("not_attempted", False, False, False))
        self.assertTrue(e["hashes_are_not_tamper_proof"] and e["authenticity_not_established"] and e["identity_is_not_replayability"])
        text = " ".join(runstore.STORAGE_LIMITATIONS_V3)
        for phrase in ("not authenticity", "not_attempted", "Risk PASS", "not tamper-proof"):
            self.assertIn(phrase, text)
        self.assertNotIn("L2", json.dumps(runstore.SOURCE_EVIDENCE_V3))

    def test_the_run_store_cannot_be_the_only_witness_so_no_archive_root_fails_closed(self):
        with self.assertRaises(RunStoreError):
            runstore.store_run(self.root, self.result)  # the default writer is v3 and needs verified evidence
        with self.assertRaises(RunStoreError):
            runstore.save_run(self.root, self.result, 3, runstore.Reproducibility({"scheme": "forged"}))
        with self.assertRaises(RunStoreError):
            runstore.save_run(self.root, self.result, 3, {"scheme": runstore.REPRODUCIBILITY_SCHEME})  # not a Reproducibility
        with self.assertRaises(RunStoreError):
            repro.store_run(self.root, self.result, None)
        self.nothing_written()

    def test_explicit_v2_needs_no_archive_and_remains_available(self):
        stored = runstore.store_run(self.root, self.result, format_version=2)
        self.assertEqual((stored.format_version, stored.reproducibility), (2, None))

    def test_unsupported_writer_versions_are_refused(self):
        evidence = repro.build_reproducibility(self.result, self.store)
        for version in (0, 1, 4, True, "3"):
            with self.assertRaises(RunUnsupportedError, msg=version):
                runstore.store_run(self.root, self.result, version, evidence)
        self.nothing_written()

    def test_missing_corrupt_or_wrong_archive_evidence_fails_closed_and_writes_nothing(self):
        arc = self.arc
        # a missing source object
        engine_digest = dict(self.sources.engine)["backtest/engine.py"]
        path = os.path.join(self.store, "objects", "sha256", engine_digest[:2], engine_digest)
        with open(path, "rb") as handle:
            data = handle.read()
        os.unlink(path)
        with self.assertRaises(RunStoreError) as ctx:
            self.save()
        self.assertIn("missing", str(ctx.exception))
        self.nothing_written()
        # a corrupt source object
        with open(path, "wb") as handle:
            handle.write(data + b"x")
        with self.assertRaises(RunStoreError) as ctx:
            self.save()
        self.assertIn("corrupt", str(ctx.exception))
        self.nothing_written()
        with open(path, "wb") as handle:
            handle.write(data)
        self.assertTrue(self.save().run_id)

    def test_absent_dataset_or_wrong_bundle_or_wrong_source_closure_fails_closed(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.mkdir(empty)
        with self.assertRaises(RunStoreError):  # nothing preserved at all
            repro.store_run(self.root, self.result, empty)
        other = os.path.join(self.tmp.name, "other")  # sources preserved, bundle not
        os.mkdir(other)
        self.arc.store_sources(other)
        with self.assertRaises(RunStoreError):
            repro.store_run(self.root, self.result, other)
        wrong_bundle = dataclasses.replace(self.result, manifest_sha256="1" * 64)  # a bundle that is not the archived one
        with self.assertRaises(RunStoreError):
            self.save(wrong_bundle)
        third = os.path.join(self.tmp.name, "third")  # dataset preserved, but sources of a different (modified) closure
        os.mkdir(third)
        copy = os.path.join(self.tmp.name, "scripts_copy")
        shutil.copytree(HERE, copy, ignore=shutil.ignore_patterns("__pycache__", "golden"))
        with open(os.path.join(copy, "backtest", "runstore.py"), "ab") as handle:
            handle.write(b"\n# modified\n")
        self.arc.store_sources(third, copy)
        self.arc.store_dataset(third, self.bundle)
        with self.assertRaises(RunStoreError):
            repro.store_run(self.root, self.result, third)
        self.nothing_written()

    def test_a_result_without_dataset_or_engine_identity_cannot_be_v3(self):
        for changes in ({"manifest_sha256": None}, {"engine_source_sha256": None, "engine_source_files": ()}):
            with self.assertRaises((RunStoreError, RunIntegrityError)):
                self.save(dataclasses.replace(self.result, **changes))
        self.nothing_written()

    def test_a_result_from_another_interpreter_or_decimal_context_is_refused(self):
        for index, value in ((0, "2.7.18"), (1, "pypy"), (2, "28"), (3, "ROUND_UP")):
            runtime = [list(p) for p in self.result.runtime]
            runtime[index][1] = value
            with self.assertRaises(RunStoreError, msg=value):
                self.save(dataclasses.replace(self.result, runtime=tuple(tuple(p) for p in runtime)))
        self.nothing_written()

    def test_runtime_block_matches_the_actual_interpreter_and_evaluator_context(self):
        import decimal
        from backtest.evaluator import DECIMAL_CONTEXT
        block = json.loads(runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store))[1])["body"]["reproducibility"]
        rt = block["runtime"]
        self.assertTrue(rt["python_version"].startswith("%d.%d" % sys.version_info[:2]))
        self.assertEqual(rt["python_implementation"], sys.implementation.name)
        c = rt["decimal_context"]
        self.assertEqual((c["prec"], c["rounding"], c["emin"], c["emax"], c["capitals"], c["clamp"]),
                         (DECIMAL_CONTEXT.prec, DECIMAL_CONTEXT.rounding, DECIMAL_CONTEXT.Emin, DECIMAL_CONTEXT.Emax, DECIMAL_CONTEXT.capitals, DECIMAL_CONTEXT.clamp))
        self.assertEqual(c["traps"], sorted(s.__name__ for s in (decimal.InvalidOperation, decimal.DivisionByZero, decimal.Overflow)))
        c_backend = "_decimal" in sys.modules and decimal.Decimal.__module__ == "decimal" and type(decimal.Decimal(1)).__name__ == "Decimal"
        self.assertEqual(rt["decimal_backend"], "libmpdec" if c_backend and getattr(sys.modules["_decimal"], "Decimal", None) is decimal.Decimal else "pydecimal")
        self.assertEqual(block["informational"]["informational_only"], True)
        self.assertEqual(block["informational"]["architecture"], os.uname().machine)
        self.assertEqual((rt["python_version"], rt["python_implementation"], str(c["prec"]), c["rounding"]),
                         tuple(v for _, v in self.result.runtime))

    def test_forged_reproducibility_cannot_create_an_archive_verified_record_without_an_archive(self):
        """The audit forgery: a block whose digests match the record's own result, built with no archive root at all."""
        genuine = repro.build_reproducibility(self.result, self.store).block
        forged_block = json.loads(json.dumps(genuine))
        with self.assertRaises(RunStoreError):
            runstore.Reproducibility(forged_block)  # public construction is refused
        with self.assertRaises(RunStoreError):
            runstore.Reproducibility(forged_block, object())  # a guessed token is refused
        class Duck:  # same shape, never issued
            block = forged_block
        class Sub(runstore.Reproducibility):
            def __init__(self):
                object.__setattr__(self, "block", forged_block)
        for forged in (Duck(), forged_block, Sub()):
            with self.assertRaises(RunStoreError):
                runstore.save_run(self.root, self.result, 3, forged)
        shell = object.__new__(runstore.Reproducibility)  # bypass __init__: still nothing to set
        with self.assertRaises(AttributeError):
            shell.block = forged_block
        with self.assertRaises(AttributeError):
            repro.build_reproducibility(self.result, self.store).block = forged_block
        self.nothing_written()
        # An archive that does not verify yields no issued object either, so the supported path stays closed.
        with self.assertRaises(RunStoreError):
            repro.build_reproducibility(self.result, os.path.join(self.tmp.name, "no-such-archive"))
        self.nothing_written()

    def test_decimal_context_mutated_between_run_and_store_is_refused(self):
        from backtest.evaluator import DECIMAL_CONTEXT
        import decimal
        for attr, value in (("Emax", DECIMAL_CONTEXT.Emax - 1), ("Emin", DECIMAL_CONTEXT.Emin + 1), ("capitals", 0), ("clamp", 1)):
            original = getattr(DECIMAL_CONTEXT, attr)
            setattr(DECIMAL_CONTEXT, attr, value)  # precision and rounding, the only bound pairs, stay equal
            try:
                with self.assertRaises(RunStoreError):
                    self.save()
            finally:
                setattr(DECIMAL_CONTEXT, attr, original)
        DECIMAL_CONTEXT.traps[decimal.Inexact] = True
        try:
            with self.assertRaises(RunStoreError):
                self.save()
        finally:
            DECIMAL_CONTEXT.traps[decimal.Inexact] = False
        self.nothing_written()
        self.save()  # restored context writes normally

    def test_only_four_runtime_pairs_are_bound_to_the_run_and_the_rest_is_labelled_observed_at_write(self):
        self.assertEqual([k for k, _ in self.result.runtime], ["python_version", "python_implementation", "decimal_precision", "decimal_rounding"])
        rt = self.tree()["body"]["reproducibility"]["runtime"]
        self.assertEqual(rt["observed_at_write_only"], ["decimal_backend", "decimal_context.emin", "decimal_context.emax",
                                                        "decimal_context.capitals", "decimal_context.clamp", "decimal_context.traps"])
        self.assertIn("observed when the record was written", " ".join(runstore.STORAGE_LIMITATIONS_V3))
        self.refused(lambda b: b["reproducibility"]["runtime"].pop("observed_at_write_only"))
        self.refused(lambda b: b["reproducibility"]["runtime"].__setitem__("observed_at_write_only", []))
        # A result handed to a writer whose full context differs: the four bound pairs match, so the record is written but
        # states the other fields as observed at write, never as the run's own.
        loaded = load_run(self.root, self.save().run_id)
        self.assertEqual(loaded.reproducibility["runtime"]["observed_at_write_only"][0], "decimal_backend")

    def test_result_handed_to_a_writer_with_a_different_backend_and_context_is_labelled_observed_at_write_only(self):
        """Simulates another writer process: same four bound pairs, different backend and unbound Decimal fields.

        The writer cannot detect this (the result carries only four runtime pairs), so the record is written. The test
        shows the stored values are the writer's, differ from the computing process's, and are all labelled as such."""
        import copy
        real = repro.collect_runtime_evidence()
        other = copy.deepcopy(real)
        other["decimal_backend"] = "pydecimal" if real["decimal_backend"] == "libmpdec" else "libmpdec"
        ctx = other["decimal_context"]
        ctx.update(emin=ctx["emin"] + 7, emax=ctx["emax"] - 7, capitals=1 - ctx["capitals"], clamp=1 - ctx["clamp"],
                   traps=sorted(set(ctx["traps"]) | {"Inexact"}))
        # The four result-bound pairs are unchanged, so the writer has nothing to refuse on.
        self.assertEqual((ctx["prec"], ctx["rounding"]), (real["decimal_context"]["prec"], real["decimal_context"]["rounding"]))
        self.assertEqual(dict(self.result.runtime)["decimal_precision"], str(ctx["prec"]))
        self.assertEqual(dict(self.result.runtime)["decimal_rounding"], ctx["rounding"])
        self.assertNotEqual(other["decimal_backend"], real["decimal_backend"])
        self.assertNotEqual(ctx, real["decimal_context"])
        # The other process would have imported backtest_repro with its own context, so its import snapshot matches it.
        with patch.object(repro, "collect_runtime_evidence", return_value=other), \
                patch.object(repro, "_IMPORT_DECIMAL_CONTEXT", ctx):
            stored = self.save()
        loaded = load_run(self.root, stored.run_id)
        rt = loaded.reproducibility["runtime"]
        # Exact stored values are the writer's, not the computing process's.
        self.assertEqual(rt["decimal_backend"], other["decimal_backend"])
        self.assertEqual(rt["decimal_context"], ctx)
        self.assertNotEqual(rt["decimal_backend"], real["decimal_backend"])
        self.assertNotEqual(rt["decimal_context"], real["decimal_context"])
        # Bound pairs still come from the result and agree with the record.
        self.assertEqual((rt["python_version"], rt["python_implementation"]), (dict(self.result.runtime)["python_version"], dict(self.result.runtime)["python_implementation"]))
        # Every unbound field is named in the marker list, and the limitation text says so.
        self.assertEqual(rt["observed_at_write_only"], ["decimal_backend", "decimal_context.emin", "decimal_context.emax",
                                                        "decimal_context.capitals", "decimal_context.clamp", "decimal_context.traps"])
        self.assertEqual(set(rt["decimal_context"]) - {"prec", "rounding"}, {"emin", "emax", "capitals", "clamp", "traps"})
        self.assertIn("The Decimal backend, Emin, Emax, capitals, clamp and traps were observed when the record was written, "
                      "may not be those of the process that computed the result, and are listed in runtime.observed_at_write_only",
                      " ".join(loaded.storage_limitations))
        # The marker cannot be dropped or emptied to imply the values describe the run.
        self.refused(lambda b: b["reproducibility"]["runtime"].pop("observed_at_write_only"))

    def test_collection_does_not_live_in_the_engine_and_the_engine_identity_is_unchanged(self):
        import backtest.engine as engine
        text = Path(HERE, "backtest", "engine.py").read_text()
        for needle in ("decimal_backend", "reproducibility", "uname", "architecture"):
            self.assertNotIn(needle, text)
        self.assertEqual(engine.ENGINE_VERSION, "stage1-source-identity-v2")
        self.assertEqual(engine.STORAGE_SOURCE_PATHS, ("backtest/runstore.py",))
        self.assertEqual(self.result.runtime, engine._runtime())

    def test_failed_publication_never_yields_a_durable_status(self):
        with patch.object(os, "link", side_effect=OSError(errno.EPERM, "no hard links")):
            with self.assertRaises(RunUnsupportedError):
                self.save()
        self.nothing_written()
        first = self.save()
        with self.assertRaises(RunExistsError):
            self.save()
        self.assertEqual(load_run(self.root, first.run_id).run_id, first.run_id)


class V3DecoderTest(V3Base):
    def test_every_v3_object_rejects_a_missing_or_extra_field(self):
        base = self.tree()["body"]["reproducibility"]
        paths = [(), ("runtime",), ("runtime", "decimal_context"), ("informational",), ("source_archive",), ("source_archive", "engine"),
                 ("source_archive", "dataset_loader"), ("source_archive", "storage"), ("dataset_archive",), ("replay",)]
        for path in paths:
            node = base
            for key in path:
                node = node[key]
            for key in list(node):
                self.refused(lambda b, path=path, key=key: self._walk(b["reproducibility"], path).pop(key))
            self.refused(lambda b, path=path: self._walk(b["reproducibility"], path).__setitem__("unknown", 1))
        self.refused(lambda b: b.pop("reproducibility"))
        self.refused(lambda b: b.__setitem__("unknown", 1))

    @staticmethod
    def _walk(node, path):
        for key in path:
            node = node[key]
        return node

    def test_malformed_hashes_runtime_fields_and_mismatches_are_refused(self):
        def edit(path, value):
            def go(b):
                node = self._walk(b["reproducibility"], path[:-1])
                node[path[-1]] = value
            return go
        bad = [
            (("source_archive", "engine", "sha256"), "ABC"), (("source_archive", "engine", "sha256"), "0" * 64),
            (("source_archive", "storage", "sha256"), "0" * 64), (("source_archive", "dataset_loader", "sha256"), 5),
            (("source_archive", "engine", "scheme"), "hypergrok.engine-source.v1"), (("source_archive", "object_scheme"), "other"),
            (("dataset_archive", "bundle_manifest_sha256"), "0" * 64), (("dataset_archive", "bundle_manifest_sha256"), "xyz"),
            (("dataset_archive", "entries_digest"), "0" * 64), (("dataset_archive", "with_funding"), True), (("dataset_archive", "with_funding"), 1),
            (("dataset_archive", "scheme"), "hypergrok.archive.dataset.v2"), (("dataset_archive", "entries"), []),
            (("runtime", "python_version"), "3.0.0"), (("runtime", "python_version"), ""), (("runtime", "python_version"), 3),
            (("runtime", "python_implementation"), "pypy"), (("runtime", "decimal_backend"), "gmp"),
            (("runtime", "decimal_context", "prec"), 28), (("runtime", "decimal_context", "prec"), "50"), (("runtime", "decimal_context", "prec"), 0),
            (("runtime", "decimal_context", "prec"), True), (("runtime", "decimal_context", "rounding"), "ROUND_UP"),
            (("runtime", "decimal_context", "rounding"), "NOPE"), (("runtime", "decimal_context", "emin"), 5), (("runtime", "decimal_context", "emax"), -1),
            (("runtime", "decimal_context", "capitals"), 2), (("runtime", "decimal_context", "clamp"), -1),
            (("runtime", "decimal_context", "traps"), ["Overflow", "Overflow"]), (("runtime", "decimal_context", "traps"), ["Overflow", "DivisionByZero"]),
            (("runtime", "decimal_context", "traps"), ["Nope"]), (("runtime", "decimal_context", "traps"), "Overflow"),
            (("informational", "os"), ""), (("informational", "os"), "x" * 65), (("informational", "architecture"), "é"), (("informational", "informational_only"), False),
            (("replay", "status"), "replayed"), (("replay", "status"), "attempted"), (("replay", "status"), None), (("scheme",), "hypergrok.reproducibility.v4"),
        ]
        for path, value in bad:
            with self.subTest(path=path, value=value):
                error = RunUnsupportedError if path == ("scheme",) else RunIntegrityError
                self.refused(edit(path, value), error)

    def test_entries_must_match_digest_inventory_and_result_files(self):
        def entries(b):
            return b["reproducibility"]["dataset_archive"]["entries"]
        self.refused(lambda b: entries(b)[0].__setitem__(2, "0" * 64))
        self.refused(lambda b: entries(b)[0].__setitem__(1, entries(b)[0][1] + 1))  # size changes the entries digest
        self.refused(lambda b: entries(b).reverse())
        self.refused(lambda b: entries(b).pop())
        self.refused(lambda b: entries(b).append(entries(b)[0]))
        self.refused(lambda b: entries(b)[0].append(1))
        self.refused(lambda b: entries(b)[0].__setitem__(0, "../candles.csv"))
        arc = self.arc

        def resealed(b):  # consistent digest and manifest.json hash, but not the result's dataset_files
            es = entries(b)
            es[0][2] = "2" * 64
            b["reproducibility"]["dataset_archive"]["entries_digest"] = arc.entries_digest([tuple(e) for e in es])
        self.refused(resealed)

    def test_v3_with_missing_identity_or_dataset_or_runtime_disagreement_is_refused(self):
        self.refused(lambda b: b["result"].__setitem__("manifest_sha256", None))
        self.refused(lambda b: b["source_identity"]["components"].update({"storage": None}))
        self.refused(lambda b: b["result"]["runtime"][0].__setitem__(1, "3.0.0"))
        self.refused(lambda b: b["source_evidence"].__setitem__("replay_status", "replayed"))
        self.refused(lambda b: b.__setitem__("source_evidence", dict(runstore.SOURCE_EVIDENCE_V2)))
        self.refused(lambda b: b["storage_limitations"].append("an extra limitation"))
        self.refused(lambda b: b.__setitem__("storage_limitations", list(runstore.STORAGE_LIMITATIONS)))

    def test_v3_and_v2_cannot_be_relabelled(self):
        tree = self.tree()
        tree["format_version"] = 2
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))
        v2 = json.loads(runstore._encode_record(self.result, 2)[1])
        v2["format_version"] = 3
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(v2))
        v2 = json.loads(LEGACY_V2_RECORD)
        v2["format_version"] = 3
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(v2))
        tree = self.tree()
        tree["format_version"] = 1
        with self.assertRaises(RunIntegrityError):
            runstore.decode_record(rehash(tree))

    def test_unsupported_versions_and_a_pre_v3_reader_answer_with_rununsupportederror(self):
        for version in (0, 4, 5, 99, -3, "3", 3.0, None, True):
            tree = self.tree()
            tree["format_version"] = version
            with self.assertRaises((RunUnsupportedError, RunIntegrityError)):
                runstore.decode_record(runstore._canonical_bytes(tree))
        data = runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store))[1]
        with patch.object(runstore, "SUPPORTED_VERSIONS", (1, 2)):  # exactly what a reader before R3 does with version 3
            with self.assertRaises(RunUnsupportedError):
                runstore.decode_record(data)
        self.assertEqual(runstore.decode_record(data).format_version, 3)

    def test_decoding_is_pure_and_needs_no_archive_or_local_source(self):
        data = runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store))[1]
        shutil.rmtree(self.store)
        self.assertEqual(runstore.decode_record(data).format_version, 3)

    def test_serialization_is_deterministic_and_has_no_float_or_absolute_path(self):
        a, b = runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store)), runstore._encode_record(self.result, 3, repro.build_reproducibility(self.result, self.store))
        self.assertEqual(a, b)
        self.assertNotIn(self.store.encode(), a[1])
        self.assertNotIn(self.tmp.name.encode(), a[1])


class ClassificationTest(V3Base):
    def test_old_records_without_archives_are_identity_only_and_never_replayable(self):
        for record, rid in ((LEGACY_V1_RECORD, LEGACY_V1_RUN_ID), (LEGACY_V2_RECORD, LEGACY_V2_RUN_ID)):
            stored = runstore.decode_record(record, rid)
            before = runstore.decode_record(record, rid)
            verdict = repro.classify_run(stored)
            self.assertEqual((verdict.level, verdict.verified, verdict.replayable), (repro.CLASS_IDENTITY_ONLY, False, False))
            self.assertEqual(stored, before)  # classification never touches the record
            other = repro.classify_run(stored, self.store)  # an archive that holds none of its artifacts
            self.assertEqual((other.level, other.verified, other.replayable), (repro.CLASS_IDENTITY_ONLY, False, False))
            self.assertTrue(other.problems)

    def test_a_v2_record_with_supplied_hash_verified_artifacts_is_only_the_limited_supplied_state(self):
        stored = runstore.decode_record(runstore._encode_record(self.result, 2)[1])
        data = runstore._encode_record(self.result, 2)[1]
        verdict = repro.classify_run(stored, self.store)
        self.assertEqual((verdict.level, verdict.verified, verdict.replayable), (repro.CLASS_SUPPLIED_VERIFIED, True, False))
        self.assertIn("no replay", verdict.statement)
        self.assertEqual(runstore._encode_record(self.result, 2)[1], data)
        self.assertEqual(runstore.decode_record(data), stored)  # the original record is untouched

    def test_v3_levels(self):
        stored = self.save()
        loaded = load_run(self.root, stored.run_id)
        self.assertEqual(repro.classify_run(loaded).level, repro.CLASS_ARCHIVE_REFERENCED)
        self.assertFalse(repro.classify_run(loaded).verified)
        verdict = repro.classify_run(loaded, self.store)
        self.assertEqual((verdict.level, verdict.verified, verdict.replayable), (repro.CLASS_ARCHIVE_VERIFIED, True, False))
        digest = self.dataset.entries[0][2]
        path = os.path.join(self.store, "objects", "sha256", digest[:2], digest)
        with open(path, "ab") as handle:
            handle.write(b"x")
        failed = repro.classify_run(loaded, self.store)
        self.assertEqual((failed.level, failed.verified), (repro.CLASS_ARCHIVE_FAILED, False))
        self.assertTrue(failed.problems)
        self.assertEqual(load_run(self.root, stored.run_id), loaded)  # the stored record is not modified or invalidated


class V3HygieneTest(unittest.TestCase):
    @staticmethod
    def imports(name):
        import ast
        tree = ast.parse(Path(HERE, name).read_text())
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                modules.add((node.module or "").split(".")[0])
        return modules

    def test_runstore_keeps_its_stdlib_only_imports_and_never_imports_the_archive(self):
        self.assertEqual(self.imports("backtest/runstore.py"), {"errno", "hashlib", "json", "os", "re", "stat", "dataclasses", "decimal", "typing", "backtest"})

    def test_repro_module_is_offline_and_adds_no_dependency(self):
        self.assertEqual(self.imports("backtest_repro.py"), {"hashlib", "os", "sys", "dataclasses", "typing", "backtest_archive", "backtest", "decimal"})
        text = Path(HERE, "backtest_repro.py").read_text()
        for needle in ("pickle", "marshal", "importlib", "__import__", "eval(", "exec(", "subprocess", "socket", "environ", "getenv", "urllib", "http", "open(", "ctypes"):
            self.assertFalse(needle in text, needle)

    def test_the_dataset_entries_digest_formula_is_identical_to_the_archive(self):
        entries = (("candles.csv", 5, "a" * 64), ("manifest.json", 7, "b" * 64), ("sources.json", 9, "c" * 64))
        self.assertEqual(runstore.dataset_entries_digest(entries), _archive_module().entries_digest(entries))
        self.assertEqual(runstore.DATASET_ARCHIVE_SCHEME, _archive_module().DATASET_SCHEME)

    def test_repro_module_is_in_no_source_identity(self):
        from backtest import engine
        names = set(engine.ENGINE_SOURCE_PATHS) | set(engine.STORAGE_SOURCE_PATHS)
        self.assertNotIn("backtest_repro.py", names)


if __name__ == "__main__":
    unittest.main()
