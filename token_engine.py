# -*- coding: utf-8 -*-
"""
Incremental Local LLM Token Usage Engine (mtime + size cached)

Automatically discovers local session logs for:
  - Antigravity (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl)
  - Codex CLI / App (~/.codex/sessions/YYYY/MM/DD/*.jsonl, or custom path via config.json)
  - Optional custom SQLite / log sources configured in config.json

Aggregates token usage by time window (1h / today / 7d), hourly distribution (last 6h),
model, and task category.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Event tuple: (ts_epoch, model, task, total_tok, fresh_in, cached_in, out_tok)
EventTuple = tuple[float, str, str, int, int, int, int]


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _parse_iso_ts(raw: Any) -> float | None:
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_local_tz())
        return dt.timestamp()
    except Exception:
        return None


def _short_model(model: str) -> str:
    m = (model or "unknown").strip()
    if not m:
        return "unknown"
    for prefix in ("models/", "openai/", "anthropic/", "google/"):
        if m.startswith(prefix):
            m = m[len(prefix):]
    return m


def format_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    default_cfg: dict[str, Any] = {
        "antigravity_brain_dir": str(Path.home() / ".gemini" / "antigravity" / "brain"),
        "codex_sessions_dir": str(Path.home() / ".codex" / "sessions"),
        "claude_projects_dir": str(Path.home() / ".claude" / "projects"),
        "keep_awake_status_json": "",
        "lookback_days": 7,
        "task_rules": [
            {"keyword": "quant", "label": "Quant / Research"},
            {"keyword": "train", "label": "Model Training"},
            {"keyword": "eval", "label": "Evaluation"},
            {"keyword": "audit", "label": "Batch Audit"},
        ],
        "process_categories": [
            {"keyword": "train", "label": "Train"},
            {"keyword": "quant", "label": "Quant"},
            {"keyword": "eval", "label": "Eval"},
            {"keyword": "worker", "label": "Worker"},
        ],
    }
    if config_path and config_path.is_file():
        try:
            user_cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                default_cfg.update(user_cfg)
        except Exception:
            pass
    # Support environment variable overrides
    if os.environ.get("CODEX_HOME"):
        default_cfg["codex_sessions_dir"] = str(Path(os.environ["CODEX_HOME"]) / "sessions")
    return default_cfg


class TokenStatsEngine:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or load_config()
        self.lookback_days = int(self.config.get("lookback_days", 7))
        self.agy_brain_dir = Path(os.path.expanduser(str(self.config.get("antigravity_brain_dir", ""))))
        self.codex_sessions_dir = Path(os.path.expanduser(str(self.config.get("codex_sessions_dir", ""))))
        self.claude_projects_dir = Path(os.path.expanduser(str(self.config.get("claude_projects_dir", ""))))
        self.task_rules: list[dict[str, str]] = list(self.config.get("task_rules", []))
        self._file_cache: dict[str, tuple[int, int, list[EventTuple]]] = {}

    def _classify_codex_task(self, cwd: str) -> str:
        c = (cwd or "").lower()
        for rule in self.task_rules:
            kw = str(rule.get("keyword", "")).lower().strip()
            lbl = str(rule.get("label", "")).strip()
            if kw and lbl and kw in c:
                return lbl
        if cwd:
            folder = Path(cwd).name
            if folder:
                return f"Codex: {folder[:18]}"
        return "Codex Sessions"

    def _parse_agy_transcript(self, path: Path) -> list[EventTuple]:
        events: list[EventTuple] = []
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"MODEL"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("source") != "MODEL":
                        continue
                    inp = int(obj.get("input_tokens") or 0)
                    cr = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)
                    tot = inp + cr + out
                    if tot <= 0:
                        continue
                    ts = _parse_iso_ts(obj.get("timestamp") or obj.get("created_at") or obj.get("time"))
                    if ts is None:
                        ts = path.stat().st_mtime
                    model = _short_model(str(obj.get("model") or "antigravity"))
                    events.append((ts, model, "Antigravity Chat", tot, inp, cr, out))
        except Exception:
            pass
        return events

    def _parse_codex_rollout(self, path: Path) -> list[EventTuple]:
        events: list[EventTuple] = []
        cur_model = "codex"
        cur_cwd = ""
        prev_total_sig: tuple[int, int, int] | None = None
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"token_count"' not in line and '"turn_context"' not in line and '"session_meta"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    etype = obj.get("type")
                    payload = obj.get("payload") or {}
                    if etype == "turn_context":
                        if payload.get("model"):
                            cur_model = _short_model(str(payload["model"]))
                        if payload.get("cwd"):
                            cur_cwd = str(payload["cwd"])
                    elif etype == "session_meta":
                        if payload.get("model"):
                            cur_model = _short_model(str(payload["model"]))
                        if payload.get("cwd") and not cur_cwd:
                            cur_cwd = str(payload["cwd"])
                    elif etype == "event_msg" and payload.get("type") == "token_count":
                        info = payload.get("info")
                        if not isinstance(info, dict):
                            continue
                        tot_u = info.get("total_token_usage") or {}
                        last_u = info.get("last_token_usage") or {}
                        sig = (
                            int(tot_u.get("input_tokens") or 0),
                            int(tot_u.get("cached_input_tokens") or 0),
                            int(tot_u.get("output_tokens") or 0),
                        )
                        if sig == prev_total_sig:
                            continue
                        prev_total_sig = sig

                        inp_all = int(last_u.get("input_tokens") or 0)
                        cinp = int(last_u.get("cached_input_tokens") or 0)
                        out = int(last_u.get("output_tokens") or 0)
                        if inp_all == 0 and cinp == 0 and out == 0:
                            continue
                        fresh_in = max(0, inp_all - cinp)
                        tot = inp_all + out
                        ts = _parse_iso_ts(obj.get("timestamp"))
                        if ts is None:
                            ts = path.stat().st_mtime
                        task = self._classify_codex_task(cur_cwd)
                        events.append((ts, cur_model, task, tot, fresh_in, cinp, out))
        except Exception:
            pass
        return events

    def _parse_claude_jsonl(self, path: Path) -> list[EventTuple]:
        events: list[EventTuple] = []
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"usage"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    usage = msg.get("usage") or obj.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    inp = int(usage.get("input_tokens") or 0)
                    cinp = int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                    out = int(usage.get("output_tokens") or 0)
                    tot = inp + cinp + out
                    if tot <= 0:
                        continue
                    ts = _parse_iso_ts(obj.get("timestamp"))
                    if ts is None:
                        ts = path.stat().st_mtime
                    model = _short_model(str(msg.get("model") or obj.get("model") or "claude-code"))
                    events.append((ts, model, "Claude Code", tot, inp, cinp, out))
        except Exception:
            pass
        return events

    def _get_cached_file_events(self, path: Path, parser_fn) -> list[EventTuple]:
        key = str(path)
        try:
            st = path.stat()
        except OSError:
            return []
        cached = self._file_cache.get(key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        ev = parser_fn(path)
        self._file_cache[key] = (st.st_mtime_ns, st.st_size, ev)
        return ev

    def collect_all_events(self) -> list[EventTuple]:
        now = time.time()
        cutoff_ts = now - self.lookback_days * 86400
        all_events: list[EventTuple] = []

        # 1. Antigravity transcripts
        if self.agy_brain_dir.is_dir():
            try:
                for conv_dir in self.agy_brain_dir.iterdir():
                    if not conv_dir.is_dir():
                        continue
                    tr = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                    try:
                        if tr.is_file() and tr.stat().st_mtime >= cutoff_ts:
                            all_events.extend(self._get_cached_file_events(tr, self._parse_agy_transcript))
                    except OSError:
                        continue
            except OSError:
                pass

        # 2. Codex sessions (YYYY/MM/DD/*.jsonl)
        if self.codex_sessions_dir.is_dir():
            now_dt = datetime.now(_local_tz())
            for delta in range(self.lookback_days + 1):
                day = now_dt - timedelta(days=delta)
                day_dir = self.codex_sessions_dir / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
                if not day_dir.is_dir():
                    continue
                try:
                    for fp in day_dir.glob("*.jsonl"):
                        all_events.extend(self._get_cached_file_events(fp, self._parse_codex_rollout))
                except OSError:
                    continue

        # 3. Claude Code sessions (~/.claude/projects/*/*.jsonl)
        if self.claude_projects_dir.is_dir():
            try:
                for proj_dir in self.claude_projects_dir.iterdir():
                    if not proj_dir.is_dir():
                        continue
                    for fp in proj_dir.glob("*.jsonl"):
                        try:
                            if fp.stat().st_mtime >= cutoff_ts:
                                all_events.extend(self._get_cached_file_events(fp, self._parse_claude_jsonl))
                        except OSError:
                            continue
            except OSError:
                pass

        return all_events

    def compute_summary(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        now = time.time()
        now_dt = datetime.now(_local_tz())
        today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

        windows = {
            "1h": now - 3600,
            "today": today_start,
            "7d": now - self.lookback_days * 86400,
        }

        events = self.collect_all_events()

        cur_hour_dt = now_dt.replace(minute=0, second=0, microsecond=0)
        hour_buckets: list[tuple[str, float, float]] = []
        for i in range(5, -1, -1):
            h_start = cur_hour_dt - timedelta(hours=i)
            h_end = h_start + timedelta(hours=1)
            hour_buckets.append((h_start.strftime("%H:00"), h_start.timestamp(), h_end.timestamp()))

        hourly_totals = [0] * 6
        hourly_outs = [0] * 6

        win_stats: dict[str, dict[str, Any]] = {}
        for wkey in windows:
            win_stats[wkey] = {
                "total": 0,
                "fresh_in": 0,
                "cached_in": 0,
                "out": 0,
                "by_model": defaultdict(lambda: [0, 0]),
                "by_task": defaultdict(lambda: [0, 0]),
            }

        for ts, model, task, tot, fresh_in, cached_in, out_tok in events:
            for idx, (_, hs, he) in enumerate(hour_buckets):
                if hs <= ts < he:
                    hourly_totals[idx] += tot
                    hourly_outs[idx] += out_tok
                    break
            for wkey, wstart in windows.items():
                if ts >= wstart:
                    st = win_stats[wkey]
                    st["total"] += tot
                    st["fresh_in"] += fresh_in
                    st["cached_in"] += cached_in
                    st["out"] += out_tok
                    st["by_model"][model][0] += tot
                    st["by_model"][model][1] += out_tok
                    st["by_task"][task][0] += tot
                    st["by_task"][task][1] += out_tok

        result_windows: dict[str, Any] = {}
        for wkey, st in win_stats.items():
            inp_sum = st["fresh_in"] + st["cached_in"]
            cache_pct = (st["cached_in"] * 100.0 / inp_sum) if inp_sum > 0 else 0.0
            models_sorted = sorted(
                ((m, v[0], v[1]) for m, v in st["by_model"].items()),
                key=lambda x: -x[1],
            )
            tasks_sorted = sorted(
                ((t, v[0], v[1]) for t, v in st["by_task"].items()),
                key=lambda x: -x[1],
            )
            result_windows[wkey] = {
                "total": st["total"],
                "net": st["fresh_in"] + st["out"],
                "out": st["out"],
                "cache_pct": round(cache_pct, 1),
                "by_model": models_sorted[:6],
                "by_task": tasks_sorted[:6],
            }

        return {
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "windows": result_windows,
            "hourly": [
                {"label": hour_buckets[i][0], "total": hourly_totals[i], "out": hourly_outs[i]}
                for i in range(6)
            ],
        }
