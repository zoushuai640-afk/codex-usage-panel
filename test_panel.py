"""Run with Python; uses disposable fixtures only, never writes real Codex data."""
from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from server import ThreadingHTTPServer as HTTPServer

from server import APP_ID, Rollout, Store, canonical, handler
from quota import QuotaReader, make_request, normalize
from pricing import cost_usd


def event(kind, at=100, **fields):
    return {"type": "event_msg", "timestamp": at, "payload": {"type": kind, **fields}}


def token(total, output, context=1000):
    return event("token_count", info={"total_token_usage": {
        "input_tokens": total-output, "cached_input_tokens": 200,
        "output_tokens": output, "reasoning_output_tokens": 10, "total_tokens": total},
        "last_token_usage": {"total_tokens": 300}, "model_context_window": context})


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.log = self.home / "one.jsonl"
        self.log.write_text("", encoding="utf8")

    def tearDown(self):
        self.temp.cleanup()

    def append(self, *events):
        with self.log.open("a", encoding="utf8") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")

    def test_turns_duplicate_snapshots_and_exact_timing(self):
        self.append(event("task_started", turn_id="a"), token(1000, 100), token(1000, 100),
                    event("task_complete", at=110, turn_id="a", duration_ms=10000, time_to_first_token_ms=500),
                    event("task_started", at=120, turn_id="b"), token(1500, 140),
                    event("task_complete", at=124, turn_id="b", duration_ms=4000, time_to_first_token_ms=200))
        before = hashlib.sha256(self.log.read_bytes()).hexdigest()
        r = Rollout(self.log)
        s = r.snapshot(130)
        self.assertEqual(s["usage"]["total_tokens"], 1500)
        self.assertEqual(s["context_ratio"], .3)
        self.assertEqual(s["history"][0]["output_tokens"], 40)
        self.assertEqual(s["history"][0]["rate"], 10)
        self.assertEqual(s["history"][1]["rate"], 10)
        self.assertEqual(s["history"][0]["ttft_ms"], 200)
        self.assertEqual(len(r.snapshot(140)["history"]), 2)
        self.assertEqual(hashlib.sha256(self.log.read_bytes()).hexdigest(), before)

    def test_model_switch_duplicate_counts_and_previous_turn_usage(self):
        self.append({"type": "turn_context", "payload": {"model": "gpt-6.1-terra"}},
                    event("task_started", turn_id="a"), token(1000, 100), token(1000, 100),
                    event("task_complete", at=110, turn_id="a", duration_ms=10000),
                    {"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}},
                    event("task_started", at=120, turn_id="b"), token(1500, 140),
                    event("task_complete", at=124, turn_id="b", duration_ms=4000))
        s = Rollout(self.log).snapshot(125)
        models = {r["model"]: r for r in s["models"]}
        self.assertEqual(models["gpt-6.1-terra"]["total_tokens"], 1000)
        self.assertEqual(models["gpt-6.1-sol"]["total_tokens"], 500)
        self.assertAlmostEqual(models["gpt-6.1-terra"]["cost_usd"], .00121)
        last = s["history"][0]
        self.assertEqual(last["usage"]["input_tokens"], 460)
        self.assertEqual(last["usage"]["cached_input_tokens"], 0)
        self.assertEqual(last["usage"]["output_tokens"], 40)
        self.assertEqual(last["usage"]["total_tokens"], 500)
        self.assertAlmostEqual(last["cost_usd"], .00132)
        self.assertAlmostEqual(cost_usd("gpt-6.1-terra", {"input_tokens": 300000, "cached_input_tokens": 100000, "output_tokens": 1000}), .4175)
        self.assertIsNone(cost_usd("unknown-model", {}))

    def test_gpt_62_standard_pricing(self):
        usage = {"input_tokens": 10000, "cached_input_tokens": 3000,
                 "cache_write_input_tokens": 2000, "output_tokens": 1000}
        self.assertAlmostEqual(cost_usd("gpt-6.2-sol", usage), .0253)
        self.assertAlmostEqual(cost_usd("gpt-6.2-astra", usage), .1012)

        usage["input_tokens"] = 300000
        self.assertAlmostEqual(cost_usd("gpt-6.2-astra", usage), 4.8224)

    def test_partial_line_and_incremental_refresh(self):
        self.append(event("task_started", turn_id="a"))
        raw = json.dumps(token(1000, 100)).encode()
        with self.log.open("ab") as f:
            f.write(raw[:30])
        r = Rollout(self.log)
        self.assertIsNone(r.snapshot(101)["usage"])
        with self.log.open("ab") as f:
            f.write(raw[30:] + b"\n")
        self.assertEqual(r.snapshot(110)["turn"]["rate"], 10)
        self.assertIsNone(r.snapshot(110)["turn"]["ttft_ms"])

    def test_reasoning_effort_tracks_logged_settings(self):
        self.append({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "high"}})
        r = Rollout(self.log)
        self.assertEqual(r.snapshot(100)["reasoning_effort"], "high")
        self.append(event("thread_settings_applied", thread_settings={"model": "gpt-6.1-sol", "reasoning_effort": "xhigh"}))
        self.assertEqual(r.snapshot(101)["reasoning_effort"], "xhigh")
        self.append({"type": "turn_context", "payload": {"model": "unknown"}})
        self.assertIsNone(r.snapshot(102)["reasoning_effort"])

    def test_recent_speed_uses_recent_samples_and_expires(self):
        first, second = token(1000, 100), token(1300, 160)
        first["timestamp"], second["timestamp"] = 101, 111
        self.append(event("task_started", turn_id="a"), first, second)
        r = Rollout(self.log)
        self.assertEqual(r.snapshot(112)["turn"]["recent_rate"], 6)
        self.assertIsNone(r.snapshot(142)["turn"]["recent_rate"])
        self.append(event("task_complete", at=143, turn_id="a", duration_ms=43000))
        self.assertIsNone(r.snapshot(144)["turn"]["recent_rate"])

    def test_strip_first_sample_and_long_wait(self):
        def sample(at, total, output):
            return {**token(total, output), "timestamp": at}

        self.append({"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
                    event("task_started", turn_id="a"), sample(110, 1000, 100),
                    event("task_complete", at=110, turn_id="a", duration_ms=10000))
        r = Rollout(self.log)
        first = r.snapshot(111)["strip"]
        self.assertEqual(first["rate"], 10)
        self.assertEqual(first["speed_level"], "normal")
        self.assertFalse(first["slow"])
        self.assertTrue(first["held"])
        self.assertAlmostEqual(first["cost_usd"], .00968)
        self.append(event("task_started", at=120, turn_id="b"))
        pending = r.snapshot(121)["strip"]
        self.assertEqual(pending["rate"], 10)
        self.assertEqual(pending["cost_usd"], first["cost_usd"])
        self.assertTrue(pending["held"])
        self.append(sample(130, 1500, 150))
        equal = r.snapshot(131)["strip"]
        self.assertEqual(equal["rate"], 5)
        self.assertEqual(equal["speed_level"], "low")
        self.assertFalse(equal["slow"])
        self.assertFalse(equal["held"])
        self.assertAlmostEqual(equal["total_usd"], first["cost_usd"] + equal["cost_usd"])
        # A duplicate usage record during the long wait must not reset the clock.
        self.append(sample(225, 1500, 150), sample(230, 1700, 210))
        slow = r.snapshot(231)["strip"]
        self.assertEqual(slow["previous_rate"], 10)
        self.assertAlmostEqual(slow["rate"], .6)
        self.assertEqual(slow["speed_level"], "low")
        self.assertFalse(slow["slow"])
        self.assertTrue(r.snapshot(265)["strip"]["held"])
        self.assertEqual(r.snapshot(265)["strip"]["rate"], .6)
        self.append(sample(270, 2800, 610))
        self.assertFalse(r.snapshot(271)["strip"]["slow"])
        self.append(event("task_complete", at=272, turn_id="b", duration_ms=152000))
        finished = Rollout(self.log).snapshot(990)["strip"]
        self.assertEqual(finished["rate"], 10)
        self.assertTrue(finished["held"])
        self.assertEqual(finished["previous_rate"], 10)

    def test_speed_colors_require_distinct_samples_in_one_turn(self):
        r = Rollout(self.log)
        self.append(event("task_started", turn_id="a"))
        for i, (output, level) in enumerate([(200, "fast"), (300, "normal"),
                                             (399, "low"), (445, "low"),
                                             (449, "critical"), (499, "low"),
                                             (500, "low")], start=1):
            self.append({**token(1000*i, output), "timestamp": 100+i*10})
            for _ in range(2):
                strip = r.snapshot(100+i*10)["strip"]
                self.assertEqual(strip["speed_level"], level)
                self.assertEqual(strip["slow"], level == "critical")
        self.append(event("task_complete", at=171, turn_id="a", duration_ms=71000),
                    event("task_started", at=180, turn_id="b"))
        held = r.snapshot(185)["strip"]
        self.assertTrue(held["held"])
        self.assertEqual(held["speed_level"], "normal")
        self.append({**token(8000, 510), "timestamp": 190})
        self.assertEqual(r.snapshot(191)["strip"]["speed_level"], "low")

    def test_context_hint_separates_window_input_and_price(self):
        r = Rollout(self.log)
        r.consume({"type":"turn_context", "payload":{"model":"gpt-6.3-astra"}})
        r.consume(event("task_started", turn_id="a"))
        total = 0
        for i, (inp, window, hint) in enumerate([
                (198_000, 258_400, None), (205_720, 258_400, "watch"),
                (231_560, 258_400, "handoff"), (244_799, 475_000, None),
                (244_800, 475_000, "handoff"), (272_000, 475_000, "handoff"),
                (272_001, 475_000, "long")], 1):
            total += inp + 1000
            record = token(total, 1000*i, window)
            record["payload"]["info"]["last_token_usage"] = {
                "input_tokens": inp, "output_tokens": 1000, "total_tokens": inp+1000}
            r.consume(record)
            s = r.strip(110)
            self.assertEqual(s["request_input"], inp)
            self.assertEqual(s["context_hint"], hint)
        r.consume(event("context_compacted"))
        self.assertIsNone(r.strip(111)["context_hint"])
        self.assertIsNone(r.strip(111)["request_input"])
        self.assertIsNone(r.strip(111)["context_ratio"])

    def test_astra_long_price_includes_cached_input_for_entire_request(self):
        usage = {"input_tokens":272000, "cached_input_tokens":250000,
                 "cache_write_input_tokens":2000, "output_tokens":1000}
        self.assertAlmostEqual(cost_usd("gpt-6.3-astra", usage), .32)
        usage["input_tokens"] += 1
        self.assertAlmostEqual(cost_usd("gpt-6.3-astra", usage), .620016)

    def test_real_compaction_record_clears_badge_and_uses_window_estimate(self):
        r = Rollout(self.log)
        record = token(300000, 50, 475000)
        record["payload"]["info"]["last_token_usage"] = dict(record["payload"]["info"]["total_token_usage"])
        self.append({"type":"turn_context","payload":{"model":"gpt-6.3-astra"}},record)
        long = r.snapshot(101)["strip"]
        self.assertEqual(long["context_hint"], "long")
        self.append({"type":"compacted","payload":{}})
        self.assertIsNone(r.snapshot(102)["strip"]["context_hint"])
        record["payload"]["info"]["last_token_usage"] = {"input_tokens":0,"output_tokens":0,"total_tokens":24024}
        self.append(record)
        estimate = r.snapshot(103)["strip"]
        self.assertIsNone(estimate["request_input"])
        self.assertAlmostEqual(estimate["context_ratio"], 24024/475000)
        self.assertIsNone(estimate["context_hint"])
        self.assertEqual(long["total_usd"],estimate["total_usd"])

    def test_fork_excludes_parent_from_cost_speed_and_new_totals(self):
        shared = {"input_tokens": 500000, "cached_input_tokens": 400000,
                  "output_tokens": 2000, "total_tokens":502000}
        self.append({"type":"session_meta", "payload":{"forked_from_id":"parent"}},
                    event("task_started", turn_id="fork"),
                    {"type":"turn_context", "payload":{"model":"gpt-6.3-astra"}})
        for i in (1,2):
            usage = {"input_tokens":10000, "cached_input_tokens":2000,
                     "output_tokens":200, "total_tokens":10200}
            total = {k: shared[k]+i*v for k,v in usage.items()}
            self.append(event("token_count", at=100+10*i,
                              info={"total_token_usage":total, "last_token_usage":usage}))
            s = Rollout(self.log).snapshot(100+10*i)
            self.assertEqual(s["usage"]["total_tokens"], i*10200)
            self.assertEqual(s["strip"]["rate"], 20)
            self.assertEqual(s["turn"]["output_tokens"], i*200)
            self.assertAlmostEqual(s["strip"]["total_usd"], .0728*i)
            self.assertIsNone(s["strip"]["context_hint"])

    def test_strip_never_imports_rates_from_other_titles_or_counter_resets(self):
        other = self.home / "two.jsonl"
        other.write_text(json.dumps(token(300, 60)) + "\n", encoding="utf8")
        self.append(event("task_started", turn_id="a"), {**token(900, 10), "timestamp": 110})
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,name,title,rollout_path,archived,source)")
            db.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?)", [
                ("a", "A", "prompt", str(self.log), 0, "vscode"),
                ("b", "", "B", str(other), 0, "vscode"),
                ("c", "A", "", str(other), 1, "vscode"),
                ("d", "A", "", str(other), 0, "subagent"),
                ("e", "同名", "", str(other), 0, "vscode"),
                ("f", "同名", "", str(self.log), 0, "vscode")])
        store = Store(self.home)
        self.assertEqual(store.status("A")["rate"], 1)
        self.assertEqual(store.status("B")["id"], "b")
        self.assertIsNone(store.status("B")["rate"])
        self.assertIsNone(store.status("A")["total_usd"])  # unpriced model
        for title in ["同名", "prompt", "unknown", "", None]:
            self.assertIsNone(store.status(title))
        self.append({**token(350, 1), "timestamp": 130})
        self.assertIsNone(store.status("A")["rate"])

    def test_reset_compaction_missing_timing_and_stale_state(self):
        self.append(token(1000, 100), event("task_started", turn_id="b"), token(500, 20), event("context_compacted"))
        r = Rollout(self.log)
        s = r.snapshot(400)
        self.assertIsNone(s["context_ratio"])
        self.assertIsNone(s["turn"]["rate"])
        self.assertEqual(s["turn"]["status"], "unconfirmed")
        self.append(event("task_complete", at=410, turn_id="b"))
        self.assertIsNone(r.snapshot(411)["turn"]["duration_ms"])

    def test_truncation_and_cross_thread_isolation(self):
        self.append(token(1000, 100))
        r = Rollout(self.log)
        r.snapshot(100)
        self.log.write_text("", encoding="utf8")
        self.assertIsNone(r.snapshot(110)["usage"])

        self.assertIsNone(r.snapshot(110)["context_used"])
        other = self.home / "other.jsonl"
        other.write_text(json.dumps(token(500, 50)) + "\n")
        self.assertEqual(Rollout(other).snapshot(100)["usage"]["total_tokens"], 500)
        self.assertIsNone(r.snapshot(110)["usage"])

    def test_windows_extended_path_uses_same_boundary(self):
        self.assertEqual(canonical("\\\\?\\" + str(self.log.resolve())), self.log.resolve())
        self.assertTrue(canonical("\\\\?\\" + str(self.log.resolve())).is_relative_to(self.home.resolve()))

    def test_database_readonly_and_http_boundaries(self):
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,name,title,model,created_at,updated_at,rollout_path,archived,source)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)", ("a", "真实标题", "raw prompt", "test-model", 90, 100, str(self.log), 0, "vscode"))
        self.append(token(1000, 100))
        store = Store(self.home)
        with closing(store.connect()) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM threads")
        self.assertEqual(store.snapshot("a")["selected"]["name"], "真实标题")
        self.assertEqual(store.snapshot("a")["quota"], {"status": "disabled", "rows": []})
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)", ("b", "无记录", "", "model", 90, 99, str(self.home / "missing.jsonl"), 0, "vscode"))
        self.assertEqual([row["id"] for row in store.snapshot(None)["threads"]], ["a"])
        self.assertIsNone(store.snapshot("missing")["selected"])
        http = HTTPServer(("127.0.0.1", 0), handler(store))
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{http.server_port}"
        try:
            # An idle browser preconnection must not block another request.
            with socket.create_connection(("127.0.0.1", http.server_port)):
                with urlopen(base + "/health", timeout=2) as response:
                    self.assertEqual(json.load(response)["app"], APP_ID)
            with urlopen(base + "/api?thread=a") as response:
                body = response.read().decode()
                self.assertEqual(json.loads(body)["app"], APP_ID)
                self.assertNotIn("raw prompt", body)
                self.assertNotIn(str(self.log), body)
            with urlopen(base + "/api/status?" + urlencode({"title": "真实标题"})) as response:
                strip = json.load(response)
                self.assertEqual(strip["id"], "a")
                self.assertNotIn("history", strip)
                self.assertNotIn("threads", strip)
            with urlopen(base + "/api/status") as response:
                self.assertIsNone(json.load(response))
            for req in [Request(base + "/api", headers={"Host": "evil.test"}),
                        Request(base + "/api/status", headers={"Sec-Fetch-Site": "cross-site"}),
                        Request(base + "/api", headers={"Origin": "https://evil.test"}),
                        Request(base + "/api", data=b"write"), Request(base + "/server.py")]:
                with self.assertRaises(HTTPError):
                    urlopen(req)
            payload = json.dumps({"action": "open", "thread": "00000000-0000-4000-8000-000000000001"}).encode()
            headers = {"Origin": base, "Content-Type": "application/json"}
            with patch("server.control_floating") as control:
                with urlopen(Request(base + "/floating", data=payload, headers=headers)) as response:
                    self.assertTrue(json.load(response)["ok"])
                control.assert_called_once_with("open", "00000000-0000-4000-8000-000000000001")
                for origin in ("https://evil.test", None):
                    bad_headers = {"Content-Type": "application/json"}
                    if origin:
                        bad_headers["Origin"] = origin
                    with self.assertRaises(HTTPError):
                        urlopen(Request(base + "/floating", data=payload, headers=bad_headers))
                with self.assertRaises(HTTPError):
                    urlopen(Request(base + "/floating", data=b'{"action":"open","thread":"../x"}', headers=headers))
                self.assertEqual(control.call_count, 1)
        finally:
            http.shutdown()
            http.server_close()
            worker.join()

    def test_official_quota_not_derived_from_token_shares(self):
        rows = [{"id": "a", "name": "A", "title": "prompt", "created_at": 90},
                {"id": "b", "name": "B", "title": "prompt", "created_at": 95}]
        body = make_request(rows, [("a", "child"), ("child", "grandchild")])
        self.assertEqual(body["threads"][0]["descendant_thread_ids"], ["child", "grandchild"])
        self.assertNotIn("prompt", json.dumps(body))
        response = {"data_as_of": "2026-10-12T09:27:21Z", "threads": [
            {"thread_id": "a", "data_status": "available", "weekly_limit_percent": 1.215409,
             "balance_usage_credits": "0E-10"},
            {"thread_id": "b", "data_status": "unavailable", "weekly_limit_percent": None}]}
        result = normalize(response, rows, body)
        self.assertEqual(result["rows"][0]["percent"], 1.215409)
        self.assertEqual(result["rows"][0]["credits"], 0)
        self.assertIsNone(result["rows"][1]["percent"])
        self.assertEqual(result["data_as_of"], response["data_as_of"])
        response["threads"][1].update(data_status="partial", weekly_limit_percent=.238737)
        partial = normalize(response, rows, body)["rows"][1]
        self.assertEqual(partial["percent"], .238737)
        self.assertTrue(partial["partial"])
        with self.assertRaises(ValueError):
            make_request(rows, [("a", "b")])

    def test_incomplete_quota_response_can_recover(self):
        (self.home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "test", "account_id": "test"}}))
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id)")
        store = Store(self.home)
        store.threads = lambda: []
        reader = QuotaReader(store)
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = http.client.IncompleteRead(b"partial", 10)
            reader.update()
            self.assertEqual(reader.value["status"], "error")
            response = opener.return_value.open.return_value.__enter__.return_value
            opener.return_value.open.side_effect = None
            response.read.return_value = b'{"threads": []}'
            reader.update()
            self.assertEqual(reader.value["status"], "ready")


if __name__ == "__main__":
    unittest.main(verbosity=2)
