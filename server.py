"""Local, read-only Codex rollout telemetry. Python standard library only."""
import argparse
import ctypes
from collections import deque
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit
from quota import QuotaReader
from pricing import LONG_INPUT_LIMIT, RATES, cost_usd

APP_ID = "codex-token-panel-v1"
ROOT = Path(__file__).resolve().parent
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens", "total_tokens")


def floating_handle():
    if os.name != "nt":
        return None
    try:
        pid = int((ROOT / "runtime" / "floating-status.pid").read_text().strip())
    except (OSError, ValueError):
        return None
    user32 = ctypes.windll.user32
    user32.FindWindowW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p)
    user32.FindWindowW.restype = ctypes.c_void_p
    hwnd = user32.FindWindowW(None, "Codex 会话用量细条")
    if not hwnd:
        return None
    owner = ctypes.c_ulong()
    user32.GetWindowThreadProcessId.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    return hwnd if owner.value == pid else None


def control_floating(action, thread):
    hwnd = floating_handle()
    if action == "close":
        if hwnd:
            user32 = ctypes.windll.user32
            user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
            if not user32.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
                raise OSError("无法关闭状态栏")
    elif action == "open" and not hwnd:
        script = ROOT / "浮动状态栏.ps1"
        if not script.is_file():
            script = ROOT / "floating-status.ps1"
        pwsh = shutil.which("pwsh.exe")
        if not pwsh or not script.is_file():
            raise OSError("未找到 PowerShell 7 或状态栏脚本")
        cmd = [pwsh, "-NoProfile", "-STA", "-WindowStyle", "Hidden", "-File", str(script)]
        if thread:
            cmd += ["-ThreadId", thread]
        subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def canonical(path):
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(text).resolve()


def timestamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


class Rollout:
    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.model = None
        self.reasoning_effort = None
        self.usage = None
        self.forked = False
        self.inherited = None
        self.last_usage = {}
        self.last_usage_model = None
        self.context = None
        self.sample_at = None
        self.event_at = None
        self.turn = None
        self.history = deque(maxlen=40)
        self.compacted = False
        self.error = None
        self.limits = None
        self.limits_at = None
        self.speed_anchor = None
        self.latest_speed = None
        self.low_streak = 0
        self.previous_rate = None
        self.by_model = {}

    def consume(self, record):
        kind, p = record.get("type"), record.get("payload", {})
        if not isinstance(p, dict):
            return
        if kind == "session_meta":
            self.forked = bool(p.get("forked_from_id"))
            return
        when = timestamp(record.get("timestamp"))
        self.event_at = when or self.event_at
        if kind == "compacted":
            self.compacted = True
            return
        if kind == "turn_context":
            self.model = p.get("model") or self.model
            self.reasoning_effort = p.get("effort") or p.get("reasoning_effort")
            if self.turn:
                self.turn["model"] = self.model
            return
        if kind != "event_msg":
            return
        event = p.get("type")
        if event == "token_count" and isinstance(p.get("rate_limits"), dict):
            limits = p["rate_limits"]
            if limits.get("limit_id") in (None, "codex"):
                self.limits, self.limits_at = limits, when
        if event == "thread_settings_applied":
            settings = p.get("thread_settings", {})
            self.model = settings.get("model") or self.model
            self.reasoning_effort = settings.get("reasoning_effort")
        elif event == "task_started":
            baseline = self.usage.get("output_tokens") if self.usage is not None else 0
            self.turn = {"id": p.get("turn_id"), "started_at": when or timestamp(p.get("started_at")),
                         "model": self.model, "baseline_output": baseline,
                         "status": "running", "duration_ms": None, "ttft_ms": None,
                         "output_tokens": None, "rate": None, "usage": None, "cost_usd": 0.0,
                         "usage_complete": True}
            # The first sample includes time waiting for the initial response.
            self.speed_anchor = (self.turn["started_at"], baseline)
            self.low_streak = 0
            prev = next((t for t in reversed(self.history) if t["status"] == "complete"), None)
            self.previous_rate = prev["rate"] if prev and prev.get("usage_complete") else None
            self.context = p.get("model_context_window") or self.context
        elif event == "token_count" and isinstance(p.get("info"), dict):
            info = p["info"]
            total = info.get("total_token_usage")
            if not isinstance(total, dict):
                return
            last = info.get("last_token_usage") or {}
            # A fork can start with the parent's cumulative counters. Only the
            # first request's own input is eligible for the long-context tariff.
            if (self.forked and self.usage is None and
                    0 < last.get("total_tokens", 0) < total.get("total_tokens", 0)
                    and "output_tokens" in last and "input_tokens" in last):
                inherited = {k: total.get(k, 0) - last.get(k, 0) for k in TOKEN_KEYS}
                if min(inherited.values()) >= 0:
                    self.inherited = inherited
            if self.inherited:
                adjusted = {k: total.get(k, 0) - self.inherited[k] for k in TOKEN_KEYS}
                if min(adjusted.values()) >= 0:
                    total = adjusted
                else:
                    self.inherited = None  # counters restarted
            previous = (self.usage or {}).get("output_tokens")
            current = total.get("output_tokens")
            delta = {k: total.get(k, 0) - (self.usage or {}).get(k, 0) for k in TOKEN_KEYS}
            if any(v < 0 for v in delta.values()):
                if self.turn:
                    self.turn["usage_complete"] = False
            elif delta["total_tokens"] > 0:
                model = self.model or "unknown"
                bucket = self.by_model.setdefault(model, {"model": model, **dict.fromkeys(TOKEN_KEYS, 0), "cost_usd": 0.0})
                cost = cost_usd(model, delta)
                for k in TOKEN_KEYS:
                    bucket[k] += delta[k]
                bucket["cost_usd"] = bucket["cost_usd"] + cost if bucket["cost_usd"] is not None and cost is not None else None
                if self.turn and self.turn.get("status") == "running":
                    usage = self.turn.get("usage") or dict.fromkeys(TOKEN_KEYS, 0)
                    for k in TOKEN_KEYS:
                        usage[k] += delta[k]
                    self.turn["usage"] = usage
                    old_cost = self.turn.get("cost_usd")
                    self.turn["cost_usd"] = old_cost + cost if old_cost is not None and cost is not None else None
            if self.turn and self.turn.get("status") == "running" and when is not None and current is not None:
                start, count = self.speed_anchor
                if count is None or start is None or current < count:
                    self.speed_anchor = (when, current)
                    self.latest_speed = None
                    self.low_streak = 0
                elif current > count and when >= start:
                    # Repeated counter snapshots must not shorten an interval. Slow
                    # requests (even >60 s) are useful measurements too.
                    if when > start:
                        rate = (current - count) / (when - start)
                        self.low_streak = self.low_streak + 1 if rate < 5 else 0
                        self.latest_speed = (rate, when)
                        self.turn["speed_at"] = when
                    self.speed_anchor = (when, current)
            self.usage = dict(total)
            self.last_usage = last
            self.last_usage_model = self.model
            self.context = info.get("model_context_window") or self.context
            self.sample_at = when
            self.compacted = False
            if self.turn and self.turn["status"] == "running":
                # A reset breaks the cumulative baseline; never invent a rate.
                if previous is not None and current is not None and current < previous:
                    self.turn["baseline_output"] = None
                baseline = self.turn["baseline_output"]
                if baseline is not None and current is not None:
                    self.turn["output_tokens"] = max(0, current - baseline)
        elif event in ("task_complete", "turn_aborted"):
            turn_id = p.get("turn_id")
            if not self.turn or (turn_id and turn_id != self.turn["id"]):
                self.turn = {"id": turn_id, "started_at": timestamp(p.get("started_at")),
                             "model": self.model, "output_tokens": None, "baseline_output": None}
            if self.turn.get("status") in ("complete", "aborted"):
                return
            self.turn.update(status="complete" if event == "task_complete" else "aborted",
                             completed_at=when, duration_ms=p.get("duration_ms"),
                             ttft_ms=p.get("time_to_first_token_ms"))
            duration, output = self.turn["duration_ms"], self.turn["output_tokens"]
            self.turn["rate"] = output / (duration / 1000) if duration and output is not None else None
            self.history.append(dict(self.turn))
        elif event == "context_compacted":
            self.compacted = True

    def refresh(self):
        try:
            stat = self.path.stat()
            if stat.st_size < self.offset:
                self.__init__(self.path)
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break  # An in-flight JSON record is retried on the next poll.
                    self.offset += len(line)
                    if (b'"event_msg"' not in line and b'"turn_context"' not in line
                            and b'"session_meta"' not in line and b'"compacted"' not in line):
                        continue
                    try:
                        self.consume(json.loads(line))
                    except (ValueError, TypeError):
                        continue
            self.error = None
        except OSError:
            self.error = "本地日志暂不可读；下次刷新重试"

    def context_hint(self):
        # Remaining window space and API input pricing use different numerators.
        if self.compacted:
            return {"context_hint": None, "context_ratio": None, "request_input": None}
        used = self.last_usage.get("total_tokens")
        ratio = used / self.context if self.context and used is not None else None
        # Compaction writes a window estimate with zero input/output and no request.
        inp = self.last_usage.get("input_tokens") or None
        priced = self.last_usage_model in RATES and inp is not None
        hint = None
        if priced and inp > LONG_INPUT_LIMIT:
            hint = "long"
        elif (ratio or 0) >= .90 or (priced and inp >= .90 * LONG_INPUT_LIMIT):
            hint = "handoff"
        elif (ratio or 0) >= .80:
            hint = "watch"
        return {"context_hint": hint, "context_ratio": ratio, "request_input": inp}

    def strip(self, now):
        """Metrics for the active conversation only. Call after refresh()."""
        turn = self.turn or {}
        rate, at = self.latest_speed or (None, None)
        current = at is not None and at == turn.get("speed_at")
        previous = self.previous_rate
        # Count actual log intervals, never HTTP polls. A single tool wait can
        # take minutes, so require consecutive lows before turning red.
        speed_level = "normal"
        if current:
            if self.low_streak >= 2:
                speed_level = "critical"
            elif rate < 10:
                speed_level = "low"
            elif rate >= 20:
                speed_level = "fast"
        held = not current or turn.get("status") != "running" or now - at > 30
        # Until the first billable event, retain the last round with usage.
        recent = turn if turn.get("usage") else next(
            (t for t in reversed(self.history) if t.get("usage")), {})
        amounts = [m["cost_usd"] for m in self.by_model.values() if m["cost_usd"] is not None]
        return {"rate": rate, "rate_at": at, "held": held, "slow": speed_level == "critical",
                "speed_level": speed_level, **self.context_hint(),
                "previous_rate": previous,
                "cost_usd": recent.get("cost_usd") if recent.get("usage_complete") else None,
                "total_usd": sum(amounts) if amounts else None,
                "partial": len(amounts) != len(self.by_model)}

    def snapshot(self, now, *, refresh=True):
        if refresh:
            self.refresh()
        strip = self.strip(now)
        used = self.last_usage.get("total_tokens") if not self.compacted else None
        turn = dict(self.turn) if self.turn else None
        if turn and turn.get("status") == "running":
            start = turn.get("started_at")
            turn["elapsed_ms"] = max(0, (now - start) * 1000) if start else None
            turn["rate"] = (turn["output_tokens"] / (turn["elapsed_ms"] / 1000)
                            if turn.get("output_tokens") is not None and turn.get("elapsed_ms") else None)
            # No recent log activity does not prove the task is still executing.
            turn["status"] = "running" if self.event_at and now - self.event_at < 180 else "unconfirmed"
        if turn:
            turn["recent_rate"] = None
            turn["recent_rate_at"] = None
            if turn.get("status") == "running" and self.latest_speed:
                rate, at = self.latest_speed
                if at == turn.get("speed_at") and 0 <= now - at <= 30:
                    turn["recent_rate"], turn["recent_rate_at"] = rate, at
        return {"usage": self.usage, "context_used": used, "context_window": self.context,
                "strip": strip,
                "context_ratio": strip["context_ratio"], "compacted": self.compacted, "sample_at": self.sample_at,
                "event_at": self.event_at, "turn": turn, "history": list(reversed(self.history)),
                "model": self.model, "reasoning_effort": self.reasoning_effort,
                "models": list(self.by_model.values()), "error": self.error}


class Store:
    def __init__(self, home):
        self.home = canonical(home)
        self.logs = {}
        self.quota = QuotaReader(self)

    def connect(self):
        db = sqlite3.connect((self.home / "state_5.sqlite").as_uri() + "?mode=ro", uri=True, timeout=2)
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        return db

    def threads(self):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT id, name, title, model, created_at, updated_at, rollout_path FROM threads "
                              "WHERE archived=0 AND source NOT LIKE '%subagent%' ORDER BY updated_at DESC").fetchall()
        return [dict(row) for row in rows]

    def read_log(self, row):
        path = canonical(row["rollout_path"])
        if not path.is_relative_to(self.home):
            return None
        key = str(path)
        if key not in self.logs:
            self.logs[key] = Rollout(path)
        log = self.logs[key]
        log.refresh()
        return log if not log.error and log.usage is not None else None

    def status(self, title):
        # The visible Electron document title is independent of background activity.
        # Never choose a different conversation merely because it was updated last.
        if not title or not title.strip():
            return None
        with closing(self.connect()) as db:
            matches = db.execute(
                "SELECT id, rollout_path FROM threads WHERE archived=0 "
                "AND source NOT LIKE '%subagent%' AND coalesce(nullif(name,''),title)=? LIMIT 2",
                (title,)).fetchall()
        if len(matches) != 1:
            return None
        row = matches[0]
        log = self.read_log(row)
        return {"id": row["id"], **log.strip(time.time())} if log else None

    def snapshot(self, selected):
        # Reuse one read per conversation across the list, chart and weekly window.
        rows, readable = [], {}
        for row in self.threads():
            log = self.read_log(row)
            if log:
                rows.append(row)
                readable[row["id"]] = log
        public = [{"id": r["id"], "name": r["name"] or r["title"] or "未命名对话",
                   "model": r["model"], "updated_at": r["updated_at"]} for r in rows]
        chosen = next((r for r in rows if r["id"] == selected), None) if selected else next(iter(rows), None)
        data = None
        if chosen:
            data = readable[chosen["id"]].snapshot(time.time(), refresh=False)
            data.update(id=chosen["id"], name=chosen["name"] or chosen["title"] or "未命名对话")
            data["model"] = data["model"] or chosen["model"]
        weekly = None
        for log in readable.values():
            for window in (log.limits or {}).get("primary"), (log.limits or {}).get("secondary"):
                if window and window.get("window_minutes") == 10080:
                    if weekly is None or (log.limits_at or 0) > (weekly["sample_at"] or 0):
                        weekly = {**window, "sample_at": log.limits_at}
        quota = {"status": "disabled", "rows": []}
        model_totals = {}
        for log in readable.values():
            for model, usage in log.by_model.items():
                bucket = model_totals.setdefault(model, {"model": model, **dict.fromkeys(TOKEN_KEYS, 0), "cost_usd": 0.0})
                for k in TOKEN_KEYS:
                    bucket[k] += usage[k]
                bucket["cost_usd"] = bucket["cost_usd"] + usage["cost_usd"] if bucket["cost_usd"] is not None and usage["cost_usd"] is not None else None
        return {"app": APP_ID, "now": time.time(), "threads": public, "selected": data,
                "weekly_account": weekly, "quota": quota, "models": list(model_totals.values()),
                "error": "该对话没有可用的本地记录（也可能已归档）" if selected and not chosen else None}


def handler(store):
    snapshot_lock = threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            authority = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != authority or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.send_error(403)
                return
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + authority:
                self.send_error(403)
                return
            url = urlsplit(self.path)
            try:
                if url.path == "/health":
                    body, mime = json.dumps({"app": APP_ID, "pid": os.getpid()}).encode(), "application/json"
                elif url.path == "/api/status":
                    with snapshot_lock:
                        data = store.status(parse_qs(url.query).get("title", [None])[0])
                    body, mime = json.dumps(data).encode(), "application/json"
                elif url.path == "/api":
                    with snapshot_lock:
                        data = store.snapshot(parse_qs(url.query).get("thread", [None])[0])
                    data["floating_open"] = bool(floating_handle())
                    body, mime = json.dumps(data, ensure_ascii=False).encode(), "application/json"
                elif url.path == "/":
                    body, mime = (ROOT / "panel.html").read_bytes(), "text/html"
                else:
                    self.send_error(404)
                    return
            except (OSError, sqlite3.Error, ValueError):
                body, mime = json.dumps({"error": "本地数据源暂不可用，请稍后重试"}, ensure_ascii=False).encode(), "application/json"
                self.send_response(503)
            else:
                self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            authority = f"127.0.0.1:{self.server.server_port}"
            if (self.path != "/floating" or self.headers.get("Host") != authority
                    or self.headers.get("Origin") != "http://" + authority
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024 or self.headers.get_content_type() != "application/json":
                    raise ValueError("无效请求")
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict):
                    raise ValueError("无效请求")
                action, thread = request.get("action"), request.get("thread", "")
                if action not in ("open", "close") or not isinstance(thread, str) or (thread and not re.fullmatch(r"[0-9a-fA-F-]{36}", thread)):
                    raise ValueError("无效请求")
                control_floating(action, thread)
            except (ValueError, TypeError, json.JSONDecodeError):
                self.send_error(400)
                return
            except OSError:
                self.send_error(500)
                return
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home() / ".codex")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    store = Store(args.home)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(store))
    print(f"{APP_ID} http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()
