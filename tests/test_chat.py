import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

CLI = Path(__file__).resolve().parents[1] / "scripts" / "chat.py"

BASE_SETTINGS = {
    "event_max_bytes": 2048,
    "inline_max_bytes": 512,
    "preview_bytes": 64,
    "segment_max_bytes": 4096,
    "retain_recent_segments": 8,
    "read_default_limit": 50,
    "read_default_max_bytes": 262144,
}


class ChatTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.room = Path(self.temp.name) / "room"
        self.init_room(self.room, BASE_SETTINGS)

    def tearDown(self):
        self.temp.cleanup()

    def init_room(self, room, settings):
        args = ["init", "--room", str(room), "--agent", "test-agent"]
        for key, value in settings.items():
            args += ["--" + key.replace("_", "-"), str(value)]
        proc = self.run_raw(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return json.loads(proc.stdout.decode("utf-8"))

    def run_raw(self, *args, stdin=b""):
        proc = subprocess.run(
            [sys.executable, str(CLI), *args],
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return proc

    def run_json(self, *args, stdin=b"", expect=0):
        proc = self.run_raw(*args, stdin=stdin)
        self.assertEqual(proc.returncode, expect, "args=" + repr(args) + " stderr=" + proc.stderr.decode("utf-8", "replace"))
        if expect == 0:
            return json.loads(proc.stdout.decode("utf-8"))
        return json.loads(proc.stderr.decode("utf-8"))

    def post(self, reader, session, sender, *extra, stdin=b"", expect=0):
        return self.run_json("post", "--room", str(self.room), "--reader", reader, "--session", session, "--from", sender, *extra, stdin=stdin, expect=expect)

    def read(self, reader, *extra, expect=0):
        return self.run_json("read", "--room", str(self.room), "--reader", reader, *extra, expect=expect)

    def ack(self, reader, token, expect=0):
        return self.run_json("ack", "--room", str(self.room), "--reader", reader, "--token", token, expect=expect)

    def tail(self, *extra, expect=0):
        return self.run_json("tail", "--room", str(self.room), *extra, expect=expect)

    def tail_all(self):
        return self.tail("--limit", "1000")["events"]

    def drain(self, reader, start=None):
        events = []
        first = True
        while True:
            extra = ["--limit", "50"]
            if first and start is not None:
                extra += ["--start", start]
            first = False
            batch = self.read(reader, *extra)
            batch_events = batch["events"]
            events.extend(batch_events)
            if not batch_events:
                break
            self.ack(reader, batch["ack_token"])
        return events

    def request(self, sender_reader="a1", sender="agent-a", target="b1", text="do the work"):
        return self.post(sender_reader, sender_reader, sender, "--intent", "request", "--target-reader", target, "--text", text)


class TestBasicProtocol(ChatTestCase):
    def test_first_read_requires_start_and_errors_are_json(self):
        error = self.read("b1", expect=3)
        self.assertEqual(error["error"]["code"], "cursor_error")
        self.assertIn("no cursor", error["error"]["message"])
        proc = self.run_raw("read", "--room", str(self.room), "--reader", "b1")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(json.loads(proc.stderr.decode("utf-8"))["error"]["code"], "cursor_error")

    def test_request_result_ack_and_idempotent_result(self):
        sent = self.request()
        request_id = sent["event_id"]
        batch = self.read("b1", "--start", "begin")
        self.assertEqual([e["id"] for e in batch["events"]], [request_id])
        self.assertEqual(batch["events"][0]["intent"], "request")
        self.assertTrue(batch["ack_token"])
        # reading again before ack returns the same batch
        again = self.read("b1")
        self.assertEqual(again["events"][0]["id"], request_id)
        acked = self.ack("b1", batch["ack_token"])
        self.assertFalse(acked["already_committed"])
        self.assertEqual(self.read("b1")["events"], [])
        result = self.post("b1", "b1", "agent-b", "--intent", "result", "--reply-to", request_id, "--text", "done")
        self.assertFalse(result["duplicate"])
        duplicate = self.post("b1", "b1", "agent-b", "--intent", "result", "--reply-to", request_id, "--text", "different")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["event_id"], result["event_id"])
        results = [entry for entry in self.tail_all() if entry["event"].get("intent") == "result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["event"]["id"], result["event_id"])
        batch = self.read("b1")
        self.assertEqual([e["id"] for e in batch["events"]], [result["event_id"]])
        self.ack("b1", batch["ack_token"])

    def test_stale_and_idempotent_ack(self):
        self.post("a1", "a1", "agent-a", "--text", "one")
        self.post("a1", "a1", "agent-a", "--text", "two")
        token1 = self.read("r1", "--start", "begin", "--limit", "1")["ack_token"]
        token2 = self.read("r1", "--limit", "2")["ack_token"]
        first = self.ack("r1", token2)
        self.assertFalse(first["already_committed"])
        second = self.ack("r1", token2)
        self.assertTrue(second["already_committed"])
        stale = self.ack("r1", token1, expect=4)
        self.assertEqual(stale["error"]["code"], "stale_ack")
        self.assertEqual(self.read("r1")["events"], [])

    def test_validation_rules(self):
        self.post("a1", "a1", "agent-a", "--intent", "request", "--text", "no target", expect=2)
        self.post("a1", "a1", "agent-a", "--intent", "request", "--to", "*", "--text", "broadcast request", expect=2)
        self.post("a1", "a1", "agent-a", "--intent", "result", "--text", "no reply_to", expect=2)
        self.post("a1", "a1", "agent-a", "--intent", "context", "--target-reader", "b1", "--text", "bad target", expect=2)
        self.post("a1", "a1", "agent-a", "--type", "tool_result", "--call-id", "c1", "--tool", "t", "--text", "no status", expect=2)
        error = self.run_json("read", "--room", str(self.room), "--reader", "b1", "--start", "bogus", expect=2)
        self.assertEqual(error["error"]["code"], "validation_error")

    def test_cursor_start_rules_and_tail(self):
        self.post("a1", "a1", "agent-a", "--text", "context message", "--to", "*")
        batch = self.read("r1", "--start", "begin")
        self.assertEqual(len(batch["events"]), 1)
        self.ack("r1", batch["ack_token"])
        error = self.read("r1", "--start", "end", expect=3)
        self.assertIn("already has a cursor", error["error"]["message"])
        tail = self.tail("--limit", "1")
        self.assertEqual(len(tail["events"]), 1)
        self.assertEqual(tail["events"][0]["event"]["type"], "message")
        self.assertFalse(tail["has_earlier"])

    def test_blob_round_trip_utf8(self):
        room2 = Path(self.temp.name) / "blob-room"
        settings = dict(BASE_SETTINGS)
        settings.update({"inline_max_bytes": 64, "preview_bytes": 9})
        self.init_room(room2, settings)
        text = "你好，世界 " * 100
        post = self.run_json("post", "--room", str(room2), "--reader", "r1", "--session", "s1", "--from", "me", "--text", text)
        self.assertFalse(post["duplicate"])
        batch = self.run_json("read", "--room", str(room2), "--reader", "r2", "--start", "begin")
        event = batch["events"][0]
        self.assertIn("blob", event)
        self.assertEqual(event["text_bytes"], len(text.encode("utf-8")))
        self.assertLess(len(event["text"].encode("utf-8")), event["text_bytes"])
        proc = self.run_raw("blob", "--room", str(room2), "get", "--ref", event["blob"]["ref"])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout, text.encode("utf-8"))


class TestRecoveryAndRotation(ChatTestCase):
    def result_get(self, reader, request_id):
        return self.run_json("result", "get", "--room", str(self.room), "--reader", reader, "--reply-to", request_id)

    def test_result_lookup_after_restart_with_result_outside_batch(self):
        request_id = self.request()["event_id"]
        batch = self.read("b1", "--start", "begin", "--limit", "1")
        self.assertEqual(self.result_get("b1", request_id), {"status": "absent"})
        result = self.post("b1", "b1", "agent-b", "--intent", "result", "--reply-to", request_id, "--text", "done")

        cursor_path = self.room / "cursors" / "b1.json"
        cursor_before = cursor_path.read_bytes()
        marker = next((self.room / "state" / "results").glob("*.json"))
        marker_before = marker.read_bytes()
        replay = self.read("b1", "--limit", "1")
        self.assertEqual([event["id"] for event in replay["events"]], [request_id])
        self.assertTrue(replay["batch"]["has_more"])
        found = self.result_get("b1", request_id)
        self.assertEqual(found["status"], "committed")
        for field in ("event_id", "seq", "start", "end"):
            self.assertEqual(found[field], result[field])
        self.assertEqual(self.result_get("b2", request_id), {"status": "absent"})
        self.assertEqual(cursor_path.read_bytes(), cursor_before)
        self.assertEqual(marker.read_bytes(), marker_before)
        self.ack("b1", batch["ack_token"])
        self.assertEqual(self.read("b1")["events"][0]["id"], result["event_id"])

    def test_begin_receives_targeted_request_older_than_tail(self):
        request_id = self.request(target="b2")["event_id"]
        self.request(target="b1")
        latest = self.tail("--intent", "request", "--limit", "1")
        self.assertTrue(latest["has_earlier"])
        self.assertNotEqual(latest["events"][0]["event"]["id"], request_id)
        self.assertEqual(self.read("b2", "--start", "begin", "--limit", "1")["events"][0]["id"], request_id)

    def test_keyed_request_retry_and_conflicts(self):
        flags = ("--intent", "request", "--idempotency-key", "dispatch-1")
        first = self.post("a1", "a1", "agent-a", *flags, "--target-reader", "b1", "--text", "work")
        retry = self.post("a1", "a1", "agent-a", *flags, "--target-reader", "b1", "--text", "work")
        self.assertFalse(first["duplicate"])
        self.assertEqual(retry, {**first, "duplicate": True})
        for target, text in (("b2", "work"), ("b1", "other")):
            conflict = self.post("a1", "a1", "agent-a", *flags, "--target-reader", target, "--text", text, expect=2)
            self.assertIn("different request", conflict["error"]["message"])
        with ThreadPoolExecutor(max_workers=3) as pool:
            retries = list(pool.map(lambda _: self.post("a2", "a2", "agent-a", *flags, "--target-reader", "b1", "--text", "work"), range(3)))
        self.assertEqual({reply["seq"] for reply in retries}, {2})
        self.assertEqual(sum(not reply["duplicate"] for reply in retries), 1)
        self.assertEqual(len(self.tail_all()), 2)
        self.post("a1", "a1", "agent-a", "--idempotency-key", "dispatch-2", "--text", "context", expect=2)

    def load_cli(self):
        spec = importlib.util.spec_from_file_location("groupchat_cli", CLI)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_uncommitted_request_and_result_reservations_recover(self):
        cli = self.load_cli()
        write_json = cli.atomic_write_json

        def fail_commit(path, obj):
            if path.name == "commit.json":
                raise PermissionError("injected failure before publishing commit")
            write_json(path, obj)

        def interrupted_post(reader, *args):
            argv = ["post", "--room", str(self.room), "--reader", reader, "--session", reader, "--from", reader, *args]
            with patch.object(cli, "atomic_write_json", fail_commit):
                with self.assertRaises(PermissionError):
                    cli.command_post(cli.build_parser().parse_args(argv))

        flags = ("--intent", "request", "--target-reader", "b1", "--idempotency-key", "dispatch-1", "--text", "work")
        interrupted_post("a1", *flags)
        self.assertEqual(self.tail_all(), [])
        self.post("a2", "a2", "a2", "--text", "another writer uses the reserved offset")
        request = self.post("a1", "a1", "a1", *flags)
        self.assertEqual(request["seq"], 2)
        result_flags = ("--intent", "result", "--reply-to", request["event_id"], "--text", "finished")
        interrupted_post("b1", *result_flags)
        self.assertEqual(self.result_get("b1", request["event_id"]), {"status": "absent"})
        result = self.post("b1", "b1", "b1", *result_flags)
        self.assertEqual(result["seq"], 3)
        self.assertEqual(self.result_get("b1", request["event_id"])["event_id"], result["event_id"])

    def test_rotation_retries_pruned_files_when_retention_floor_stays_fixed(self):
        cli = self.load_cli()
        room = Path(self.temp.name) / "cleanup-room"
        self.init_room(room, {**BASE_SETTINGS, "event_max_bytes": 1024, "segment_max_bytes": 1024, "retain_recent_segments": 1})
        self.room = room
        first = self.post("a1", "a1", "agent-a", "--intent", "request", "--target-reader", "b1", "--idempotency-key", "dispatch-1", "--text", "x" * 400)
        old_segment = room / "segments" / "00000001.jsonl"
        marker = next((room / "state" / "requests").glob("*.json"))
        unlink = Path.unlink

        def blocked_unlink(path, *args, **kwargs):
            if path in (old_segment, marker):
                raise PermissionError("injected Windows sharing violation")
            return unlink(path, *args, **kwargs)

        def post_filler():
            args = cli.build_parser().parse_args(["post", "--room", str(room), "--reader", "a1", "--session", "a1", "--from", "agent-a", "--text", "f" * 450])
            return cli.command_post(args)

        with patch.object(Path, "unlink", blocked_unlink):
            second = post_filler()
        self.assertEqual(first["start"]["segment"], 1)
        self.assertEqual(second["start"]["segment"], 2)
        self.assertEqual(len(second["warnings"]), 2)
        self.assertTrue(old_segment.exists())
        self.assertTrue(marker.exists())
        self.read("r1", "--start", "begin")  # Pin segment 2 so the next rotation cannot advance the floor.
        third = post_filler()
        commit = json.loads((room / "commit.json").read_text(encoding="utf-8"))
        self.assertEqual(third["start"]["segment"], 3)
        self.assertEqual(commit["earliest_segment"], 2)
        self.assertFalse(old_segment.exists())
        self.assertFalse(marker.exists())

    def test_concurrent_init_keeps_single_room_id(self):
        room = Path(self.temp.name) / "concurrent-init"
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.run_raw("init", "--room", str(room), "--agent", "init-agent"), range(5)))
        self.assertCountEqual([proc.returncode for proc in results], [0, 2, 2, 2, 2])
        winner = next(json.loads(proc.stdout) for proc in results if proc.returncode == 0)
        self.room = room
        request = self.request()
        self.assertEqual(request["seq"], 1)
        self.assertEqual(self.read("b1", "--start", "begin")["room_id"], winner["room_id"])

    def test_result_dedupe_before_ack(self):
        sent = self.request()
        request_id = sent["event_id"]
        batch = self.read("b1", "--start", "begin")
        self.assertEqual(batch["events"][0]["id"], request_id)
        # no ack yet; the request is still unread, but a result is already written
        first = self.post("b1", "b1", "agent-b", "--intent", "result", "--reply-to", request_id, "--text", "done")
        second = self.post("b1", "b1", "agent-b", "--intent", "result", "--reply-to", request_id, "--text", "retry")
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["event_id"], second["event_id"])
        results = [entry for entry in self.tail_all() if entry["event"].get("intent") == "result"]
        self.assertEqual(len(results), 1)
        # the unacked cursor still points at the request
        again = self.read("b1")
        self.assertEqual(again["events"][0]["id"], request_id)
        self.ack("b1", batch["ack_token"])

    def test_uncommitted_tail_and_orphan_segment_are_ignored(self):
        post = self.post("a1", "a1", "agent-a", "--text", "first")
        self.assertEqual(post["seq"], 1)
        active = self.room / "segments" / "00000001.jsonl"
        with open(active, "ab") as handle:
            handle.write(b"not an event and no newline")
        orphan = self.room / "segments" / "00000002.jsonl"
        orphan.write_bytes(b"orphan data\n")
        batch = self.read("r1", "--start", "begin")
        self.assertEqual(len(batch["events"]), 1)
        self.assertEqual(batch["events"][0]["text"], "first")
        second = self.post("a1", "a1", "agent-a", "--text", "second")
        self.assertEqual(second["seq"], 2)
        self.assertFalse(orphan.exists())
        commit = json.loads((self.room / "commit.json").read_text(encoding="utf-8"))
        self.assertEqual(active.stat().st_size, commit["offset"])
        self.assertEqual(len(self.tail_all()), 2)

    def test_concurrent_posts_keep_unique_seq_and_valid_lines(self):
        def writer(index):
            return self.run_raw("post", "--room", str(self.room), "--reader", "a1", "--session", "a1", "--from", "agent-a", "--text", "concurrent-" + str(index))
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(writer, range(5)))
        for proc in results:
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        seqs = sorted(json.loads(proc.stdout.decode("utf-8"))["seq"] for proc in results)
        self.assertEqual(seqs, [1, 2, 3, 4, 5])
        self.assertEqual(len(self.tail_all()), 5)

    def test_segment_rotation_cross_segment_read_and_retention(self):
        room = Path(self.temp.name) / "rotation-room"
        settings = {
            "event_max_bytes": 1024,
            "inline_max_bytes": 512,
            "preview_bytes": 64,
            "segment_max_bytes": 1024,
            "retain_recent_segments": 2,
            "read_default_limit": 50,
            "read_default_max_bytes": 262144,
        }
        self.init_room(room, settings)
        self.room = room
        # Initialize two readers at segment 1 without consuming, then produce many events.
        for reader in ("r1", "r2"):
            first = self.read(reader, "--start", "begin")
            self.assertEqual(first["events"], [])
        text = "x" * 200
        for index in range(14):
            self.post("a1", "a1", "agent-a", "--text", text + str(index))
        before = json.loads((room / "commit.json").read_text(encoding="utf-8"))
        self.assertGreater(before["active_segment"], 1)
        self.assertEqual(before["earliest_segment"], 1)
        self.assertTrue((room / "segments" / "00000001.jsonl").exists())
        # Drain both readers; this reads across segments and advances their cursors.
        for reader in ("r1", "r2"):
            events = self.drain(reader)
            self.assertEqual(len(events), 14)
        # Produce enough new events to rotate again; old unneeded segments become deletable.
        for index in range(14):
            self.post("a1", "a1", "agent-a", "--text", text + "n" + str(index))
        after = json.loads((room / "commit.json").read_text(encoding="utf-8"))
        self.assertGreater(after["earliest_segment"], 1)
        self.assertFalse((room / "segments" / "00000001.jsonl").exists())
        # A new reader starts at the retained floor, not the old segment 1.
        new_reader = self.read("r3", "--start", "begin")
        self.assertEqual(new_reader["batch"]["start"]["segment"], after["earliest_segment"])
        self.assertTrue(new_reader["events"])
        # Tail honors the retained range and does not require a cursor.
        tail = self.tail("--limit", "100")
        self.assertGreaterEqual(len(tail["events"]), 1)


class TestAdditionalFlows(ChatTestCase):
    def test_three_readers_exchange_request_and_result_in_existing_room(self):
        # Existing rooms have no request index directory until the first keyed request.
        (self.room / "state" / "requests").rmdir()
        for reader in ("a1", "a2", "b1"):
            self.assertEqual(self.read(reader, "--start", "begin")["events"], [])
        request = self.post(
            "a1", "session-a1", "tool-a", "--intent", "request", "--to", "tool-a,tool-b",
            "--target-reader", "b1", "--idempotency-key", "handoff-1", "--text", "review the document",
        )
        for reader in ("a1", "a2", "b1"):
            batch = self.read(reader)
            event, = batch["events"]
            self.assertEqual(event["id"], request["event_id"])
            self.assertEqual(event["target_reader"], "b1")
            if reader != "b1":
                self.ack(reader, batch["ack_token"])
        result = self.post(
            "b1", "session-b1", "tool-b", "--intent", "result",
            "--reply-to", request["event_id"], "--text", "reviewed",
        )
        self.ack("b1", batch["ack_token"])
        for reader in ("a1", "a2", "b1"):
            latest = self.read(reader)
            self.assertEqual([event["id"] for event in latest["events"]], [result["event_id"]])
            self.ack(reader, latest["ack_token"])
            self.assertEqual(self.read(reader)["events"], [])

    def test_tool_events_args_blob_and_system(self):
        room2 = Path(self.temp.name) / "tool-room"
        settings = dict(BASE_SETTINGS)
        settings.update({"inline_max_bytes": 128, "preview_bytes": 16})
        self.init_room(room2, settings)
        args_obj = {"data": "x" * 300}
        tool_call = self.run_json(
            "post", "--room", str(room2), "--reader", "b1", "--session", "b1",
            "--from", "agent-b", "--type", "tool_call", "--call-id", "c1",
            "--tool", "big", stdin=json.dumps(args_obj).encode("utf-8"),
        )
        self.run_json(
            "post", "--room", str(room2), "--reader", "b1", "--session", "b1",
            "--from", "agent-b", "--type", "tool_result", "--call-id", "c1",
            "--tool", "big", "--status", "ok", "--text", "result",
        )
        self.run_json(
            "post", "--room", str(room2), "--reader", "b1", "--session", "@room",
            "--from", "system", "--type", "system", "--event", "note",
            "--text", "system note",
        )
        batch = self.run_json(
            "read", "--room", str(room2), "--reader", "r1", "--start", "begin",
        )
        self.assertEqual([event["type"] for event in batch["events"]], ["tool_call", "tool_result", "system"])
        first = batch["events"][0]
        self.assertIn("args_blob", first)
        self.assertNotIn("args", first)
        proc = self.run_raw(
            "blob", "--room", str(room2), "get", "--ref", first["args_blob"]["ref"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")), args_obj)

    def test_tail_filters_and_start_positions(self):
        for index in range(3):
            self.post("a1", "a1", "agent-a", "--text", "context-" + str(index), "--to", "*")
        tail = self.tail("--intent", "context", "--limit", "2")
        self.assertEqual([entry["event"]["text"] for entry in tail["events"]], ["context-1", "context-2"])
        self.assertTrue(tail["has_earlier"])
        all_events = self.tail("--limit", "10")["events"]
        first_end = all_events[0]["end"]
        position = str(first_end["segment"]) + ":" + str(first_end["offset"])
        reader_batch = self.read("r2", "--start", position)
        self.assertEqual([event["text"] for event in reader_batch["events"]], ["context-1", "context-2"])
        empty = self.read("r3", "--start", "end")
        self.assertEqual(empty["events"], [])
        self.assertIsNone(empty["ack_token"])
        self.post("a1", "a1", "agent-a", "--text", "context-3", "--to", "*")
        later = self.read("r3")
        self.assertEqual([event["text"] for event in later["events"]], ["context-3"])

    def test_result_marker_removed_when_segment_is_pruned(self):
        room = Path(self.temp.name) / "marker-room"
        settings = {
            "event_max_bytes": 1024,
            "inline_max_bytes": 512,
            "preview_bytes": 64,
            "segment_max_bytes": 1024,
            "retain_recent_segments": 2,
            "read_default_limit": 50,
            "read_default_max_bytes": 262144,
        }
        self.init_room(room, settings)
        self.room = room
        request = self.request()
        result = self.post(
            "b1", "b1", "agent-b", "--intent", "result",
            "--reply-to", request["event_id"], "--text", "marker result",
        )
        result_segment = result["start"]["segment"]
        self.assertTrue(list((room / "state" / "results").glob("*.json")))
        filler = "f" * 200
        for index in range(10):
            self.post("a1", "a1", "agent-a", "--text", filler + str(index))
        self.drain("r1", start="begin")
        for index in range(8):
            self.post("a1", "a1", "agent-a", "--text", filler + "n" + str(index))
        commit = json.loads((room / "commit.json").read_text(encoding="utf-8"))
        self.assertGreater(commit["earliest_segment"], result_segment)
        self.assertEqual(list((room / "state" / "results").glob("*.json")), [])


class TestIdentityInitialization(ChatTestCase):
    def test_init_creates_user_and_initial_identity_but_not_reader_cursor(self):
        room = Path(self.temp.name) / "identity-init"
        result = self.run_json("init", "--room", str(room), "--agent", "dsh")
        self.assertEqual(result["user"], "user")
        self.assertEqual(result["identity"], {"agent": "dsh", "reader": "dsh", "session": "dsh"})
        members = self.run_json("identity", "list", "--room", str(room))
        self.assertEqual(members["version"], 1)
        self.assertEqual(members["user"], "user")
        self.assertEqual(members["agents"], [{"agent": "dsh", "readers": [{"reader": "dsh", "session": "dsh"}]}])
        error = self.run_json("read", "--room", str(room), "--reader", "dsh", expect=3)
        self.assertIn("no cursor", error["error"]["message"])
        batch = self.run_json("read", "--room", str(room), "--reader", "dsh", "--start", "begin")
        self.assertEqual(batch["events"], [])

    def test_init_accepts_explicit_reader_session_and_user(self):
        room = Path(self.temp.name) / "identity-overrides"
        result = self.run_json(
            "init", "--room", str(room), "--agent", "dsh", "--reader", "r-main",
            "--session", "s-main", "--user", "owner",
        )
        self.assertEqual(result["user"], "owner")
        self.assertEqual(result["identity"], {"agent": "dsh", "reader": "r-main", "session": "s-main"})
        members = self.run_json("identity", "list", "--room", str(room))
        self.assertEqual(members["user"], "owner")
        self.assertEqual(members["agents"], [{"agent": "dsh", "readers": [{"reader": "r-main", "session": "s-main"}]}])

    def test_join_is_idempotent_and_supports_multiple_readers(self):
        room = Path(self.temp.name) / "identity-join"
        self.run_json("init", "--room", str(room), "--agent", "dsh")
        joined = self.run_json("join", "--room", str(room), "--agent", "codex")
        self.assertEqual(joined["user"], "user")
        self.assertEqual(joined["identity"], {"agent": "codex", "reader": "codex", "session": "codex"})
        self.assertTrue(joined["created"])
        repeated = self.run_json("join", "--room", str(room), "--agent", "codex")
        self.assertEqual(repeated["identity"], joined["identity"])
        self.assertFalse(repeated["created"])
        extra = self.run_json("join", "--room", str(room), "--agent", "codex", "--reader", "codex-2", "--session", "main-2")
        self.assertTrue(extra["created"])
        self.assertEqual(extra["identity"], {"agent": "codex", "reader": "codex-2", "session": "main-2"})
        for args, pattern in (
            (["--agent", "codex"], "multiple readers"),
            (["--agent", "codex", "--reader", "codex", "--session", "other"], "already registered with session"),
            (["--agent", "other", "--reader", "codex"], "already registered to agent codex"),
            (["--agent", "user"], "must differ from user id"),
            (["--agent", "Bad Agent"], "agent id must match"),
        ):
            error = self.run_json("join", "--room", str(room), *args, expect=2)
            self.assertIn(pattern, error["error"]["message"])
        members = self.run_json("identity", "list", "--room", str(room))
        self.assertEqual(members["agents"], [
            {"agent": "dsh", "readers": [{"reader": "dsh", "session": "dsh"}]},
            {"agent": "codex", "readers": [
                {"reader": "codex", "session": "codex"},
                {"reader": "codex-2", "session": "main-2"},
            ]},
        ])

    def test_init_requires_agent_and_join_requires_identity_registry(self):
        room = Path(self.temp.name) / "identity-errors"
        error = self.run_json("init", "--room", str(room), expect=2)
        self.assertIn("--agent", error["error"]["message"])
        error = self.run_json("init", "--room", str(room), "--agent", "user", expect=2)
        self.assertIn("must differ from user id", error["error"]["message"])
        self.run_json("init", "--room", str(room), "--agent", "dsh")
        error = self.run_json("init", "--room", str(room), "--agent", "dsh", expect=2)
        self.assertIn("use join", error["error"]["message"])
        (room / "identities.json").unlink()
        error = self.run_json("join", "--room", str(room), "--agent", "codex", expect=2)
        self.assertIn("no identity registry", error["error"]["message"])
        error = self.run_json("identity", "list", "--room", str(room), expect=2)
        self.assertIn("no identity registry", error["error"]["message"])

    def test_concurrent_joins_keep_all_registered_agents(self):
        room = Path(self.temp.name) / "identity-concurrent"
        self.run_json("init", "--room", str(room), "--agent", "dsh")
        def join_agent(name):
            return self.run_raw("join", "--room", str(room), "--agent", name)
        names = ["agent-a", "agent-b", "agent-c", "agent-d", "agent-e"]
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(join_agent, names))
        for proc in results:
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        members = self.run_json("identity", "list", "--room", str(room))
        self.assertEqual(sorted(entry["agent"] for entry in members["agents"]), sorted(["dsh", *names]))


if __name__ == "__main__":
    unittest.main()
