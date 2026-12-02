# -*- coding: utf-8 -*-
"""
AI Workstation Monitor
Lightweight Windows desktop HUD for monitoring:
  - CPU / RAM / NVIDIA GPU (temperature, utilization, VRAM) / Disks / Power
  - Background Python & AI Agent worker scripts (with concurrency counter)
  - Local LLM Token usage (by time window: 1h / today / 7d, hourly bars, model, task)

Features:
  - Clean light Win11-style theme, native minimize, always-on-top, translucent & compact bar modes
  - Global Alt+Q hotkey to toggle show/hide (native Win32 RegisterHotKey, zero keyboard hooks)
  - Zero-flicker widget reuse & auto-sleep polling when hidden
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox
from typing import Any

if sys.platform == "win32":
    import ctypes.wintypes as wintypes

import psutil

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from token_engine import TokenStatsEngine, format_tokens, load_config


# =========================
# 1. Windows High-DPI & Single Instance Mutex
# =========================
def enable_high_dpi() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_MUTEX_HANDLE = None


def acquire_single_instance_mutex(name: str = "Local\\AIWorkstationMonitorMutex") -> bool:
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateMutexW(None, False, name)
    last_error = ctypes.get_last_error()
    ERROR_ALREADY_EXISTS = 183
    if last_error == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(handle)
        return False
    _MUTEX_HANDLE = handle
    return True


# =========================
# 2. Global Hotkey (Alt + Q via Win32 RegisterHotKey)
# =========================
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
VK_Q = 0x51


class AltQHotkeyListener(threading.Thread):
    def __init__(self, event_queue: queue.Queue[str]) -> None:
        super().__init__(daemon=True)
        self.event_queue = event_queue
        self._thread_id: int | None = None
        self._last_trigger = 0.0

    def _emit_toggle(self) -> None:
        now = time.monotonic()
        if now - self._last_trigger > 0.25:
            self._last_trigger = now
            try:
                self.event_queue.put_nowait("toggle")
            except Exception:
                pass

    def run(self) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()

        HOTKEY_ID_ALT_Q = 1001
        if not user32.RegisterHotKey(None, HOTKEY_ID_ALT_Q, MOD_ALT | MOD_NOREPEAT, VK_Q):
            return

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID_ALT_Q:
                self._emit_toggle()
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        user32.UnregisterHotKey(None, HOTKEY_ID_ALT_Q)

    def stop(self) -> None:
        if sys.platform == "win32" and self._thread_id:
            WM_QUIT = 0x0012
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass


# =========================
# 3. Light Theme Palette
# =========================
THEME = {
    "bg": "#F4F6F9",
    "card": "#FFFFFF",
    "card_alt": "#F1F5F9",
    "border": "#E2E8F0",
    "text": "#0F172A",
    "muted": "#64748B",
    "accent": "#0284C7",
    "accent_bg": "#E0F2FE",
    "purple": "#7E22CE",
    "purple_bg": "#F3E8FF",
    "ok": "#059669",
    "warn": "#D97706",
    "danger": "#DC2626",
    "bar_bg": "#E2E8F0",
}

REFRESH_INTERVAL_SEC = 3.0
TOKEN_REFRESH_INTERVAL_SEC = 20.0
DISK_REFRESH_EVERY_N = 8
MAX_TASK_SLOTS = 6
MAX_TOK_ROWS = 5
TARGET_PROC_NAMES = {
    "python.exe",
    "pythonw.exe",
    "python",
    "python3",
    "codex.exe",
    "codex",
    "claude",
    "tectonic.exe",
    "tectonic",
    "typst.exe",
    "typst",
}
UI_FONT = "Microsoft YaHei UI" if sys.platform == "win32" else ("PingFang SC" if sys.platform == "darwin" else "DejaVu Sans")
MONO_FONT = "Consolas" if sys.platform == "win32" else ("Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono")


def _find_nvidia_smi() -> str | None:
    for cand in (
        r"C:\Windows\System32\nvidia-smi.exe",
        r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
    ):
        if os.path.exists(cand):
            return cand
    return shutil.which("nvidia-smi")


NVIDIA_SMI_EXE = _find_nvidia_smi()
_LAST_GOOD_GPU: dict[str, Any] = {"available": False}


# =========================
# 4. Lightweight System Collectors
# =========================
def _run_hidden(cmd: list[str], timeout: float = 3.0) -> str:
    creationflags = 0x08000000 if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
            encoding="utf-8",
            errors="ignore",
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def get_gpu_info() -> dict[str, Any]:
    global _LAST_GOOD_GPU
    if not NVIDIA_SMI_EXE:
        if sys.platform == "darwin":
            brand = _run_hidden(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=1.5)
            return {
                "available": False,
                "mac_chip": brand or platform.machine(),
            }
        return {"available": False}
    out = _run_hidden(
        [
            NVIDIA_SMI_EXE,
            "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        timeout=3.0,
    )
    if not out:
        return _LAST_GOOD_GPU
    parts = [p.strip() for p in out.splitlines()[0].split(",")]
    if len(parts) < 5:
        return _LAST_GOOD_GPU
    try:
        info = {
            "available": True,
            "name": parts[0].replace("NVIDIA GeForce ", "").replace(" Laptop GPU", ""),
            "util": float(parts[1]),
            "mem_used_mb": float(parts[2]),
            "mem_total_mb": float(parts[3]),
            "temp": float(parts[4]),
        }
        _LAST_GOOD_GPU = info
        return info
    except ValueError:
        return _LAST_GOOD_GPU


def get_keep_awake_info(status_path: str) -> dict[str, Any]:
    if not status_path:
        return {"configured": False, "ok": True, "label": ""}
    if not os.path.exists(status_path):
        return {"configured": True, "ok": False, "label": "Keep-Awake: N/A"}
    try:
        with open(status_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        hb_str = data.get("last_heartbeat", "")
        pid = data.get("pid")
        pid_alive = bool(pid and psutil.pid_exists(int(pid)))
        age_sec = None
        if hb_str:
            hb_dt = datetime.fromisoformat(hb_str)
            now_dt = datetime.now(hb_dt.tzinfo)
            age_sec = max(0.0, (now_dt - hb_dt).total_seconds())
        fresh = age_sec is not None and age_sec <= 120
        ok = pid_alive and fresh and bool(data.get("set_result_ok", True))
        label = f"保活在线 ({int(age_sec)}s前)" if ok else ("保活未运行" if not pid_alive else f"心跳超时 ({int(age_sec or 0)}s)")
        return {"configured": True, "ok": ok, "label": label}
    except Exception:
        return {"configured": True, "ok": False, "label": "保活异常"}


def get_disks_info() -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    seen_mounts: set[str] = set()
    for part in psutil.disk_partitions(all=False):
        opts = part.opts.lower()
        if "cdrom" in opts or not part.fstype:
            continue
        if sys.platform != "win32":
            mp = part.mountpoint
            if mp.startswith(("/System/Volumes", "/snap", "/boot", "/run", "/dev")):
                continue
            if mp in seen_mounts:
                continue
            seen_mounts.add(mp)
            label = "/" if mp == "/" else Path(mp).name[:10]
        else:
            label = part.device.rstrip("\\")
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append(
                {
                    "drive": label,
                    "free_gb": usage.free / (1024**3),
                    "pct": usage.percent,
                }
            )
        except Exception:
            continue
    return disks[:6]


def _format_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _extract_script_label(cmdline: list[str], proc_name: str, rules: list[dict[str, str]]) -> tuple[str, str]:
    full = " ".join(cmdline)
    lower = full.lower()
    py_match = None
    for arg in cmdline[1:]:
        clean = arg.strip('"').strip("'")
        if clean.lower().endswith(".py"):
            py_match = os.path.basename(clean)
            break
    for rule in rules:
        kw = str(rule.get("keyword", "")).lower().strip()
        lbl = str(rule.get("label", "")).strip()
        if kw and lbl and kw in lower:
            return (lbl, py_match or proc_name)
    if "tectonic" in lower or "typst" in lower:
        return ("Build", proc_name)
    if py_match:
        return ("Script", py_match)
    return ("Proc", proc_name)


def get_background_tasks(my_pid: int, proc_rules: list[dict[str, str]]) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    agent_exec_count = 0
    now = time.time()

    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid = proc.info["pid"]
            if pid == my_pid:
                continue
            name = (proc.info["name"] or "").lower()
            if name not in TARGET_PROC_NAMES:
                continue

            cmdline = proc.cmdline()
            if not cmdline:
                continue
            full_cmd = " ".join(cmdline)
            full_lower = full_cmd.lower()

            if name in ("codex.exe", "codex", "claude"):
                if " exec " in f" {full_lower} " or name == "claude":
                    agent_exec_count += 1
                continue

            if "monitor.py" in full_lower or len(cmdline) < 2:
                continue

            mem_mb = proc.memory_info().rss / (1024**2)
            uptime_sec = now - proc.create_time()
            cat, short_name = _extract_script_label(cmdline, proc.info["name"] or "", proc_rules)
            tasks.append(
                {
                    "pid": pid,
                    "category": cat,
                    "name": short_name,
                    "mem_mb": mem_mb,
                    "uptime": _format_duration(uptime_sec),
                    "cmdline": full_cmd,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    tasks.sort(key=lambda t: -t["mem_mb"])
    return {"tasks": tasks, "agent_exec_count": agent_exec_count}


# =========================
# 5. Desktop Monitor UI
# =========================
class AIWorkstationMonitor:
    def __init__(self) -> None:
        self.config = load_config(_THIS_DIR / "config.json")
        self.keep_awake_path = str(self.config.get("keep_awake_status_json", "") or "")
        self.proc_rules = list(self.config.get("process_categories", []))

        self.root = tk.Tk()
        self.root.title("AI Workstation Monitor (Alt+Q)")
        self.root.configure(bg=THEME["bg"])
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.97)
        self.root.protocol("WM_DELETE_WINDOW", self._hide_window)

        self.my_pid = os.getpid()
        self.is_topmost = True
        self.is_compact = False
        self.is_translucent = False
        self.running = True
        self._visible_flag = True

        self._active_tab = "system"
        self._active_tok_win = "today"

        self._cached_disks: list[dict[str, Any]] = []
        self._latest_snapshot: dict[str, Any] | None = None
        self._snapshot_seq = 0
        self._rendered_seq = -1

        self._token_engine = TokenStatsEngine(config=self.config)
        self._latest_tokens: dict[str, Any] | None = None
        self._token_seq = 0
        self._rendered_token_seq = -1

        self._tick = 0
        self._wake_poll = threading.Event()
        self._wake_token = threading.Event()
        self._hotkey_queue: queue.Queue[str] = queue.Queue()

        self._disk_labels: list[tk.Label] = []
        self._task_slots: list[dict[str, Any]] = []
        self._slot_data: list[dict[str, Any] | None] = [None] * MAX_TASK_SLOTS

        self._hour_rows: list[dict[str, Any]] = []
        self._model_rows: list[dict[str, Any]] = []
        self._tok_task_rows: list[dict[str, Any]] = []

        self._build_ui()
        self._place_initial_position()
        self.root.deiconify()
        self.root.lift()
        self.root.update()

        psutil.cpu_percent(interval=None)

        self._hotkey_thread = AltQHotkeyListener(self._hotkey_queue)
        self._hotkey_thread.start()

        self._worker = threading.Thread(target=self._poll_loop, daemon=True)
        self._worker.start()

        self._token_worker = threading.Thread(target=self._token_poll_loop, daemon=True)
        self._token_worker.start()

        self.root.after(100, self._ui_loop)

    def _get_dpi_scale(self) -> float:
        try:
            dpi = self.root.winfo_fpixels("1i")
            return max(1.0, min(2.2, dpi / 96.0))
        except Exception:
            return 1.0

    def _place_initial_position(self) -> None:
        self.root.update_idletasks()
        scale = self._get_dpi_scale()
        sw = self.root.winfo_screenwidth()
        w = int(400 * scale)
        h = int(600 * scale)
        x = max(12, sw - w - int(22 * scale))
        y = int(20 * scale)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self) -> None:
        self.toolbar = tk.Frame(
            self.root,
            bg=THEME["card"],
            highlightbackground=THEME["border"],
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        self.toolbar.pack(fill="x")

        self.dot_label = tk.Label(
            self.toolbar, text="●", fg=THEME["ok"], bg=THEME["card"], font=("Segoe UI", 10, "bold")
        )
        self.dot_label.pack(side="left", padx=(0, 5))

        self.time_label = tk.Label(
            self.toolbar, text="--:--:-- · Uptime --", fg=THEME["muted"], bg=THEME["card"], font=("Consolas", 8)
        )
        self.time_label.pack(side="left")

        btn_base = {
            "bg": THEME["card_alt"],
            "fg": THEME["muted"],
            "activebackground": THEME["accent_bg"],
            "activeforeground": THEME["accent"],
            "bd": 0,
            "relief": "flat",
            "cursor": "hand2",
            "font": ("Microsoft YaHei UI", 8),
            "padx": 7,
            "pady": 2,
        }
        self.compact_btn = tk.Button(self.toolbar, text="精简", command=self._toggle_compact, **btn_base)
        self.compact_btn.pack(side="right", padx=(4, 0))
        self.alpha_btn = tk.Button(self.toolbar, text="透明", command=self._toggle_alpha, **btn_base)
        self.alpha_btn.pack(side="right", padx=(4, 0))
        self.pin_btn = tk.Button(
            self.toolbar,
            text="置顶",
            command=self._toggle_topmost,
            bg=THEME["accent_bg"],
            fg=THEME["accent"],
            activebackground=THEME["accent_bg"],
            activeforeground=THEME["accent"],
            bd=0,
            relief="flat",
            cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=7,
            pady=2,
        )
        self.pin_btn.pack(side="right", padx=(4, 0))

        self.compact_frame = tk.Frame(self.root, bg=THEME["bg"], padx=10, pady=8)
        self.compact_label = tk.Label(
            self.compact_frame, text="Loading...", fg=THEME["text"], bg=THEME["bg"], font=("Consolas", 9), anchor="w"
        )
        self.compact_label.pack(fill="x")

        self.body = tk.Frame(self.root, bg=THEME["bg"], padx=10, pady=8)
        self.body.pack(fill="both", expand=True)

        tab_bar = tk.Frame(self.body, bg=THEME["card_alt"], padx=3, pady=3)
        tab_bar.pack(fill="x", pady=(0, 8))
        tab_bar.columnconfigure(0, weight=1)
        tab_bar.columnconfigure(1, weight=1)

        self.tab_sys_btn = tk.Button(
            tab_bar,
            text="系统与后台任务",
            command=lambda: self._switch_tab("system"),
            bg=THEME["card"],
            fg=THEME["accent"],
            activebackground=THEME["card"],
            activeforeground=THEME["accent"],
            bd=0,
            relief="flat",
            cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
            pady=4,
        )
        self.tab_sys_btn.grid(row=0, column=0, sticky="ew", padx=(0, 2))

        self.tab_tok_btn = tk.Button(
            tab_bar,
            text="Token 消耗统计",
            command=lambda: self._switch_tab("token"),
            bg=THEME["card_alt"],
            fg=THEME["muted"],
            activebackground=THEME["card"],
            activeforeground=THEME["accent"],
            bd=0,
            relief="flat",
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
            pady=4,
        )
        self.tab_tok_btn.grid(row=0, column=1, sticky="ew", padx=(2, 0))

        self.sys_page = tk.Frame(self.body, bg=THEME["bg"])
        self.sys_page.pack(fill="both", expand=True)
        self._build_system_page(self.sys_page)

        self.tok_page = tk.Frame(self.body, bg=THEME["bg"])
        self._build_token_page(self.tok_page)

        footer = tk.Frame(self.body, bg=THEME["bg"])
        footer.pack(fill="x", pady=(6, 0))
        tk.Label(
            footer, text="Alt+Q 呼出/隐藏 · 点击任务查看详情", fg=THEME["muted"], bg=THEME["bg"], font=("Microsoft YaHei UI", 7)
        ).pack(side="left")

        tk.Button(
            footer,
            text="退出监控",
            command=self._quit,
            bg=THEME["bg"],
            fg=THEME["muted"],
            activebackground=THEME["bg"],
            activeforeground=THEME["danger"],
            bd=0,
            relief="flat",
            cursor="hand2",
            font=("Microsoft YaHei UI", 7),
        ).pack(side="right")

    def _build_system_page(self, parent: tk.Frame) -> None:
        hw_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=9, highlightbackground=THEME["border"], highlightthickness=1
        )
        hw_card.pack(fill="x", pady=(0, 8))

        self.cpu_bar = self._make_metric_row(hw_card, "CPU")
        self.ram_bar = self._make_metric_row(hw_card, "内存")
        self.gpu_bar = self._make_metric_row(hw_card, "GPU")

        meta_row = tk.Frame(hw_card, bg=THEME["card"])
        meta_row.pack(fill="x", pady=(7, 0))
        self.power_label = tk.Label(
            meta_row, text="电源: 读取中...", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8)
        )
        self.power_label.pack(side="left")
        self.ka_label = tk.Label(
            meta_row, text="", fg=THEME["ok"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold")
        )
        self.ka_label.pack(side="right")

        disk_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=8, highlightbackground=THEME["border"], highlightthickness=1
        )
        disk_card.pack(fill="x", pady=(0, 8))
        tk.Label(
            disk_card, text="磁盘余量", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 4))

        self.disk_grid = tk.Frame(disk_card, bg=THEME["card"])
        self.disk_grid.pack(fill="x")
        self.disk_grid.columnconfigure(0, weight=1)
        self.disk_grid.columnconfigure(1, weight=1)

        for idx in range(6):
            r, c = divmod(idx, 2)
            lbl = tk.Label(
                self.disk_grid, text="", fg=THEME["text"], bg=THEME["card_alt"], font=("Consolas", 8), anchor="w", padx=7, pady=3
            )
            lbl.grid(row=r, column=c, sticky="ew", padx=3, pady=2)
            lbl.grid_remove()
            self._disk_labels.append(lbl)

        task_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=8, highlightbackground=THEME["border"], highlightthickness=1
        )
        task_card.pack(fill="both", expand=True)

        task_hdr = tk.Frame(task_card, bg=THEME["card"])
        task_hdr.pack(fill="x", pady=(0, 5))
        self.task_title = tk.Label(
            task_hdr, text="后台脚本任务", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold")
        )
        self.task_title.pack(side="left")
        self.agent_badge = tk.Label(
            task_hdr,
            text="Agent 并发: 0",
            fg=THEME["accent"],
            bg=THEME["accent_bg"],
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=6,
            pady=1,
        )
        self.agent_badge.pack(side="right")

        self.task_list_frame = tk.Frame(task_card, bg=THEME["card"])
        self.task_list_frame.pack(fill="both", expand=True)

        self.empty_task_label = tk.Label(
            self.task_list_frame, text="当前无后台 Python / Agent 脚本运行", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8), pady=12
        )

        for idx in range(MAX_TASK_SLOTS):
            row = tk.Frame(self.task_list_frame, bg=THEME["card_alt"], padx=7, pady=4, cursor="hand2")
            badge = tk.Label(row, text="", font=("Microsoft YaHei UI", 7, "bold"), padx=5, pady=1)
            badge.pack(side="left", padx=(0, 6))
            name_lbl = tk.Label(row, text="", fg=THEME["text"], bg=THEME["card_alt"], font=("Consolas", 8), anchor="w")
            name_lbl.pack(side="left", fill="x", expand=True)
            stat_lbl = tk.Label(row, text="", fg=THEME["muted"], bg=THEME["card_alt"], font=("Consolas", 8))
            stat_lbl.pack(side="right")
            for w in (row, badge, name_lbl, stat_lbl):
                w.bind("<Button-1>", lambda e, i=idx: self._on_slot_click(i))
            self._task_slots.append({"row": row, "badge": badge, "name": name_lbl, "stat": stat_lbl})

        self.more_tasks_label = tk.Label(
            self.task_list_frame, text="", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 7), anchor="e"
        )

    def _build_token_page(self, parent: tk.Frame) -> None:
        sum_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=8, highlightbackground=THEME["border"], highlightthickness=1
        )
        sum_card.pack(fill="x", pady=(0, 7))

        win_bar = tk.Frame(sum_card, bg=THEME["card"])
        win_bar.pack(fill="x", pady=(0, 6))

        self._tok_win_btns: dict[str, tk.Button] = {}
        for key, label in (("1h", "近 1 小时"), ("today", "今日"), ("7d", "近 7 天")):
            b = tk.Button(
                win_bar,
                text=label,
                command=lambda k=key: self._switch_tok_window(k),
                bg=THEME["accent_bg"] if key == self._active_tok_win else THEME["card_alt"],
                fg=THEME["accent"] if key == self._active_tok_win else THEME["muted"],
                activebackground=THEME["accent_bg"],
                activeforeground=THEME["accent"],
                bd=0,
                relief="flat",
                cursor="hand2",
                font=("Microsoft YaHei UI", 8, "bold" if key == self._active_tok_win else "normal"),
                padx=10,
                pady=2,
            )
            b.pack(side="left", padx=(0, 5))
            self._tok_win_btns[key] = b

        self.tok_scan_hint = tk.Label(
            win_bar, text="扫描中...", fg=THEME["muted"], bg=THEME["card"], font=("Consolas", 7)
        )
        self.tok_scan_hint.pack(side="right")

        kpi_row = tk.Frame(sum_card, bg=THEME["card"])
        kpi_row.pack(fill="x")
        for c in range(3):
            kpi_row.columnconfigure(c, weight=1)

        self.kpi_total = self._make_kpi_box(kpi_row, 0, "总消耗")
        self.kpi_net = self._make_kpi_box(kpi_row, 1, "净新增(非缓存)")
        self.kpi_out = self._make_kpi_box(kpi_row, 2, "输出 / 缓存率")

        hr_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=7, highlightbackground=THEME["border"], highlightthickness=1
        )
        hr_card.pack(fill="x", pady=(0, 7))
        tk.Label(
            hr_card, text="分时段消耗（近 6 小时）", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 3))

        for _ in range(6):
            row = tk.Frame(hr_card, bg=THEME["card"])
            row.pack(fill="x", pady=1)
            lbl_h = tk.Label(row, text="--:--", fg=THEME["muted"], bg=THEME["card"], font=("Consolas", 8), width=6, anchor="w")
            lbl_h.pack(side="left")
            cvs = tk.Canvas(row, height=7, bg=THEME["bar_bg"], highlightthickness=0, bd=0)
            cvs.pack(side="left", fill="x", expand=True, padx=(4, 6))
            rect = cvs.create_rectangle(0, 0, 0, 7, fill=THEME["accent"], width=0)
            lbl_v = tk.Label(row, text="0", fg=THEME["text"], bg=THEME["card"], font=("Consolas", 8), width=8, anchor="e")
            lbl_v.pack(side="right")
            self._hour_rows.append({"h": lbl_h, "canvas": cvs, "rect": rect, "v": lbl_v})

        mod_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=7, highlightbackground=THEME["border"], highlightthickness=1
        )
        mod_card.pack(fill="x", pady=(0, 7))
        tk.Label(
            mod_card, text="按模型统计（总计 / 输出）", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 3))
        for _ in range(MAX_TOK_ROWS):
            self._model_rows.append(self._make_tok_rank_row(mod_card, THEME["accent"]))

        tsk_card = tk.Frame(
            parent, bg=THEME["card"], padx=12, pady=7, highlightbackground=THEME["border"], highlightthickness=1
        )
        tsk_card.pack(fill="both", expand=True)
        tk.Label(
            tsk_card, text="按任务统计（总计 / 输出）", fg=THEME["muted"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 3))
        for _ in range(MAX_TOK_ROWS):
            self._tok_task_rows.append(self._make_tok_rank_row(tsk_card, THEME["purple"]))

    def _make_kpi_box(self, parent: tk.Frame, col: int, title: str) -> tk.Label:
        box = tk.Frame(parent, bg=THEME["card_alt"], padx=6, pady=4)
        box.grid(row=0, column=col, sticky="ew", padx=2)
        tk.Label(box, text=title, fg=THEME["muted"], bg=THEME["card_alt"], font=("Microsoft YaHei UI", 7), anchor="w").pack(fill="x")
        val = tk.Label(box, text="--", fg=THEME["text"], bg=THEME["card_alt"], font=("Consolas", 9, "bold"), anchor="w")
        val.pack(fill="x")
        return val

    def _make_tok_rank_row(self, parent: tk.Frame, color: str) -> dict[str, Any]:
        row = tk.Frame(parent, bg=THEME["card"])
        top = tk.Frame(row, bg=THEME["card"])
        top.pack(fill="x")
        name_lbl = tk.Label(top, text="", fg=THEME["text"], bg=THEME["card"], font=("Consolas", 8), anchor="w")
        name_lbl.pack(side="left")
        val_lbl = tk.Label(top, text="", fg=THEME["muted"], bg=THEME["card"], font=("Consolas", 8), anchor="e")
        val_lbl.pack(side="right")
        cvs = tk.Canvas(row, height=4, bg=THEME["bar_bg"], highlightthickness=0, bd=0)
        cvs.pack(fill="x", pady=(1, 2))
        rect = cvs.create_rectangle(0, 0, 0, 4, fill=color, width=0)
        return {"row": row, "name": name_lbl, "val": val_lbl, "canvas": cvs, "rect": rect}

    def _make_metric_row(self, parent: tk.Frame, title: str) -> dict[str, Any]:
        row = tk.Frame(parent, bg=THEME["card"])
        row.pack(fill="x", pady=3)
        top = tk.Frame(row, bg=THEME["card"])
        top.pack(fill="x")
        tk.Label(top, text=title, fg=THEME["text"], bg=THEME["card"], font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
        lbl_val = tk.Label(top, text="--", fg=THEME["text"], bg=THEME["card"], font=("Consolas", 8))
        lbl_val.pack(side="right")
        canvas = tk.Canvas(row, height=7, bg=THEME["bar_bg"], highlightthickness=0, bd=0)
        canvas.pack(fill="x", pady=(3, 0))
        bar_rect = canvas.create_rectangle(0, 0, 0, 7, fill=THEME["ok"], width=0)
        return {"value": lbl_val, "canvas": canvas, "rect": bar_rect}

    def _update_bar(self, bar: dict[str, Any], pct: float, text: str, force_color: str | None = None) -> None:
        pct_clamped = max(0.0, min(100.0, pct))
        color = force_color or (THEME["danger"] if pct_clamped >= 85 else (THEME["warn"] if pct_clamped >= 68 else THEME["ok"]))
        bar["value"].config(text=text, fg=color if pct_clamped >= 80 else THEME["text"])
        c: tk.Canvas = bar["canvas"]
        w = max(c.winfo_width(), 340)
        c.coords(bar["rect"], 0, 0, int(w * pct_clamped / 100.0), 7)
        c.itemconfig(bar["rect"], fill=color)

    def _switch_tab(self, tab: str) -> None:
        if tab == self._active_tab:
            return
        self._active_tab = tab
        if tab == "system":
            self.tok_page.pack_forget()
            self.sys_page.pack(fill="both", expand=True)
            self.tab_sys_btn.config(bg=THEME["card"], fg=THEME["accent"], font=("Microsoft YaHei UI", 8, "bold"))
            self.tab_tok_btn.config(bg=THEME["card_alt"], fg=THEME["muted"], font=("Microsoft YaHei UI", 8))
        else:
            self.sys_page.pack_forget()
            self.tok_page.pack(fill="both", expand=True)
            self.tab_tok_btn.config(bg=THEME["card"], fg=THEME["accent"], font=("Microsoft YaHei UI", 8, "bold"))
            self.tab_sys_btn.config(bg=THEME["card_alt"], fg=THEME["muted"], font=("Microsoft YaHei UI", 8))
            self._wake_token.set()
            if self._latest_tokens:
                self._render_tokens(self._latest_tokens)

    def _switch_tok_window(self, key: str) -> None:
        self._active_tok_win = key
        for k, btn in self._tok_win_btns.items():
            active = k == key
            btn.config(
                bg=THEME["accent_bg"] if active else THEME["card_alt"],
                fg=THEME["accent"] if active else THEME["muted"],
                font=("Microsoft YaHei UI", 8, "bold" if active else "normal"),
            )
        if self._latest_tokens:
            self._render_tokens(self._latest_tokens)

    def _on_slot_click(self, idx: int) -> None:
        task = self._slot_data[idx]
        if not task:
            return
        msg = (
            f"Name: {task['name']}\n"
            f"Category: {task['category']}  |  PID: {task['pid']}\n"
            f"Memory: {task['mem_mb']:.1f} MB  |  Uptime: {task['uptime']}\n\n"
            f"Command:\n{task['cmdline']}"
        )
        messagebox.showinfo(f"Task Detail (PID {task['pid']})", msg, parent=self.root)

    def _toggle_topmost(self) -> None:
        self.is_topmost = not self.is_topmost
        self.root.attributes("-topmost", self.is_topmost)
        self.pin_btn.config(
            bg=THEME["accent_bg"] if self.is_topmost else THEME["card_alt"],
            fg=THEME["accent"] if self.is_topmost else THEME["muted"],
            font=("Microsoft YaHei UI", 8, "bold" if self.is_topmost else "normal"),
        )

    def _toggle_alpha(self) -> None:
        self.is_translucent = not self.is_translucent
        self.root.attributes("-alpha", 0.78 if self.is_translucent else 0.97)
        self.alpha_btn.config(
            bg=THEME["accent_bg"] if self.is_translucent else THEME["card_alt"],
            fg=THEME["accent"] if self.is_translucent else THEME["muted"],
        )

    def _toggle_compact(self) -> None:
        self.is_compact = not self.is_compact
        scale = self._get_dpi_scale()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        if self.is_compact:
            self.body.pack_forget()
            self.compact_frame.pack(fill="both", expand=True)
            self.compact_btn.config(text="展开", bg=THEME["accent_bg"], fg=THEME["accent"])
            self.root.geometry(f"{int(500 * scale)}x{int(74 * scale)}+{x}+{y}")
        else:
            self.compact_frame.pack_forget()
            self.body.pack(fill="both", expand=True)
            self.compact_btn.config(text="精简", bg=THEME["card_alt"], fg=THEME["muted"])
            self.root.geometry(f"{int(400 * scale)}x{int(600 * scale)}+{x}+{y}")
        if self._latest_snapshot:
            self._render_snapshot(self._latest_snapshot)

    def _hide_window(self) -> None:
        self._visible_flag = False
        self.root.withdraw()

    def _toggle_visibility(self) -> None:
        state = self.root.state()
        if state in ("withdrawn", "iconic"):
            self._visible_flag = True
            self.root.deiconify()
            self.root.state("normal")
            self.root.attributes("-topmost", True)
            self.root.lift()
            try:
                self.root.focus_force()
            except Exception:
                pass
            if not self.is_topmost:
                self.root.attributes("-topmost", False)
            self._wake_poll.set()
            self._wake_token.set()
            if self._latest_snapshot:
                self._render_snapshot(self._latest_snapshot)
            if self._latest_tokens and self._active_tab == "token":
                self._render_tokens(self._latest_tokens)
        else:
            self._hide_window()

    def _quit(self) -> None:
        self.running = False
        self._wake_poll.set()
        self._wake_token.set()
        self._hotkey_thread.stop()
        self.root.destroy()

    def _poll_loop(self) -> None:
        while self.running:
            if self._visible_flag:
                try:
                    include_disks = (self._tick % DISK_REFRESH_EVERY_N == 0) or not self._cached_disks
                    cpu_pct = psutil.cpu_percent(interval=None)
                    vm = psutil.virtual_memory()
                    bat = psutil.sensors_battery()
                    uptime_str = _format_duration(time.time() - psutil.boot_time())
                    gpu = get_gpu_info()
                    ka = get_keep_awake_info(self.keep_awake_path)
                    disks = get_disks_info() if include_disks else self._cached_disks
                    bg = get_background_tasks(self.my_pid, self.proc_rules)

                    self._cached_disks = disks
                    self._latest_snapshot = {
                        "ts": datetime.now().strftime("%H:%M:%S"),
                        "uptime": uptime_str,
                        "cpu_pct": cpu_pct,
                        "ram_used_gb": vm.used / (1024**3),
                        "ram_total_gb": vm.total / (1024**3),
                        "ram_pct": vm.percent,
                        "battery_pct": int(bat.percent) if bat else None,
                        "power_plugged": bool(bat.power_plugged) if bat else True,
                        "gpu": gpu,
                        "keep_awake": ka,
                        "disks": disks,
                        "tasks": bg["tasks"],
                        "agent_exec_count": bg["agent_exec_count"],
                    }
                    self._snapshot_seq += 1
                    self._tick += 1
                except Exception:
                    pass
                self._wake_poll.wait(timeout=REFRESH_INTERVAL_SEC)
                self._wake_poll.clear()
            else:
                self._wake_poll.wait(timeout=5.0)
                self._wake_poll.clear()

    def _token_poll_loop(self) -> None:
        while self.running:
            if self._visible_flag or self._latest_tokens is None:
                try:
                    self._latest_tokens = self._token_engine.compute_summary()
                    self._token_seq += 1
                except Exception:
                    pass
                self._wake_token.wait(timeout=TOKEN_REFRESH_INTERVAL_SEC)
                self._wake_token.clear()
            else:
                self._wake_token.wait(timeout=10.0)
                self._wake_token.clear()

    def _ui_loop(self) -> None:
        if not self.running:
            return
        try:
            while True:
                if self._hotkey_queue.get_nowait() == "toggle":
                    self._toggle_visibility()
        except queue.Empty:
            pass

        is_vis = self.root.state() == "normal"
        if is_vis != self._visible_flag:
            self._visible_flag = is_vis
            if is_vis:
                self._wake_poll.set()
                self._wake_token.set()

        if is_vis:
            if self._latest_snapshot and self._rendered_seq != self._snapshot_seq:
                self._rendered_seq = self._snapshot_seq
                self._render_snapshot(self._latest_snapshot)
            if self._latest_tokens and self._rendered_token_seq != self._token_seq:
                self._rendered_token_seq = self._token_seq
                if self._active_tab == "token":
                    self._render_tokens(self._latest_tokens)
                if self._latest_snapshot and self.is_compact:
                    self._render_snapshot(self._latest_snapshot)

        self.root.after(120, self._ui_loop)

    def _render_snapshot(self, s: dict[str, Any]) -> None:
        self.time_label.config(text=f"{s['ts']} · 运行 {s['uptime']}")
        gpu = s["gpu"]
        ka = s["keep_awake"]
        tasks = s["tasks"]
        agent_n = s["agent_exec_count"]

        temp_high = gpu.get("available") and gpu.get("temp", 0) >= 85
        if temp_high or (ka["configured"] and not ka["ok"]) or s["ram_pct"] >= 90:
            self.dot_label.config(fg=THEME["warn"] if ka["ok"] else THEME["danger"])
        else:
            self.dot_label.config(fg=THEME["ok"])

        gpu_short = f"GPU {gpu['temp']:.0f}°C/{gpu['util']:.0f}%" if gpu.get("available") else "GPU --"
        tok_short = ""
        if self._latest_tokens:
            today_tot = self._latest_tokens["windows"]["today"]["total"]
            tok_short = f" | 今日 {format_tokens(today_tot)}"
        self.compact_label.config(
            text=f"CPU {s['cpu_pct']:2.0f}% | RAM {s['ram_pct']:2.0f}% | {gpu_short} | 任务 {len(tasks)}+{agent_n}A{tok_short}"
        )
        if self.is_compact:
            return

        self._update_bar(self.cpu_bar, s["cpu_pct"], f"{s['cpu_pct']:.0f}%")
        self._update_bar(
            self.ram_bar,
            s["ram_pct"],
            f"{s['ram_used_gb']:.1f} / {s['ram_total_gb']:.1f} GB ({s['ram_pct']:.0f}%)",
        )
        if gpu.get("available"):
            gpu_color = THEME["danger"] if gpu["temp"] >= 85 else (THEME["warn"] if gpu["temp"] >= 78 else None)
            self._update_bar(
                self.gpu_bar,
                gpu["util"],
                f"温度 {gpu['temp']:.0f}°C · 占用 {gpu['util']:.0f}% · 显存 {gpu['mem_used_mb']/1024:.1f}/{gpu['mem_total_mb']/1024:.0f}G",
                force_color=gpu_color,
            )
        else:
            mac_chip = gpu.get("mac_chip")
            if mac_chip:
                self._update_bar(self.gpu_bar, s["cpu_pct"], f"{mac_chip} (Unified Memory)")
            else:
                self._update_bar(self.gpu_bar, 0, "未检测到 NVIDIA GPU")

        bat_txt = f"{s['battery_pct']}%" if s["battery_pct"] is not None else "台式机/无电池"
        plug_txt = "插电" if s["power_plugged"] else "电池"
        self.power_label.config(text=f"电源: {plug_txt} {bat_txt}")
        if ka["configured"]:
            self.ka_label.config(text=ka["label"], fg=THEME["ok"] if ka["ok"] else THEME["danger"])
        else:
            self.ka_label.config(text="")

        disks = s["disks"]
        for idx, lbl in enumerate(self._disk_labels):
            if idx < len(disks):
                d = disks[idx]
                low_space = d["free_gb"] < 20 or d["pct"] >= 85
                fg = THEME["danger"] if d["free_gb"] < 12 or d["pct"] >= 92 else (THEME["warn"] if low_space else THEME["text"])
                lbl.config(text=f"{d['drive']} 剩 {d['free_gb']:.1f}G ({d['pct']:.0f}%)", fg=fg)
                lbl.grid()
            else:
                lbl.grid_remove()

        self.task_title.config(text=f"后台脚本任务 ({len(tasks)})")
        self.agent_badge.config(text=f"Agent 并发: {agent_n}")

        cat_styles = {
            "Quant": ("#0369A1", "#E0F2FE"),
            "Train": ("#7E22CE", "#F3E8FF"),
            "Eval": ("#B45309", "#FEF3C7"),
            "Worker": ("#047857", "#D1FAE5"),
            "Build": ("#B45309", "#FEF3C7"),
            "Script": ("#047857", "#D1FAE5"),
        }

        if not tasks and agent_n == 0:
            for slot in self._task_slots:
                slot["row"].pack_forget()
            self.more_tasks_label.pack_forget()
            self.empty_task_label.pack(fill="x")
            self._slot_data = [None] * MAX_TASK_SLOTS
        else:
            self.empty_task_label.pack_forget()
            for idx in range(MAX_TASK_SLOTS):
                slot = self._task_slots[idx]
                if idx < len(tasks):
                    t = tasks[idx]
                    self._slot_data[idx] = t
                    fg_c, bg_c = cat_styles.get(t["category"], ("#475569", "#E2E8F0"))
                    short = t["name"] if len(t["name"]) <= 22 else t["name"][:20] + "…"
                    mem_str = f"{t['mem_mb']/1024:.1f}G" if t["mem_mb"] >= 1024 else f"{t['mem_mb']:.0f}M"
                    slot["badge"].config(text=t["category"], fg=fg_c, bg=bg_c)
                    slot["name"].config(text=short)
                    slot["stat"].config(text=f"{mem_str} · {t['uptime']}")
                    if not slot["row"].winfo_ismapped():
                        slot["row"].pack(fill="x", pady=2)
                else:
                    self._slot_data[idx] = None
                    if slot["row"].winfo_ismapped():
                        slot["row"].pack_forget()

            if len(tasks) > MAX_TASK_SLOTS:
                self.more_tasks_label.config(text=f"... 另有 {len(tasks) - MAX_TASK_SLOTS} 个脚本进程")
                if not self.more_tasks_label.winfo_ismapped():
                    self.more_tasks_label.pack(anchor="e", pady=(2, 0))
            else:
                if self.more_tasks_label.winfo_ismapped():
                    self.more_tasks_label.pack_forget()

    def _render_tokens(self, tok: dict[str, Any]) -> None:
        w = tok["windows"].get(self._active_tok_win)
        if not w:
            return
        self.tok_scan_hint.config(text=f"增量 {tok['elapsed_ms']:.0f}ms")
        self.kpi_total.config(text=format_tokens(w["total"]), fg=THEME["accent"])
        self.kpi_net.config(text=format_tokens(w["net"]), fg=THEME["text"])
        self.kpi_out.config(text=f"{format_tokens(w['out'])} / {w['cache_pct']:.0f}%", fg=THEME["ok"])

        hourly = tok["hourly"]
        max_h = max((h["total"] for h in hourly), default=1) or 1
        for idx, hr in enumerate(hourly):
            slot = self._hour_rows[idx]
            slot["h"].config(text=hr["label"])
            slot["v"].config(text=format_tokens(hr["total"]))
            c: tk.Canvas = slot["canvas"]
            cw = max(c.winfo_width(), 200)
            c.coords(slot["rect"], 0, 0, int(cw * (hr["total"] / max_h)) if hr["total"] > 0 else 0, 7)

        self._render_rank_rows(self._model_rows, w["by_model"], w["total"])
        self._render_rank_rows(self._tok_task_rows, w["by_task"], w["total"])

    def _render_rank_rows(
        self, slots: list[dict[str, Any]], items: list[tuple[str, int, int]], grand_total: int
    ) -> None:
        denom = grand_total if grand_total > 0 else 1
        for idx, slot in enumerate(slots):
            if idx < len(items):
                name, tot, out = items[idx]
                short = name if len(name) <= 23 else name[:21] + "…"
                pct = tot * 100.0 / denom
                slot["name"].config(text=short)
                slot["val"].config(text=f"{format_tokens(tot)} ({pct:.0f}%) · 出{format_tokens(out)}")
                if not slot["row"].winfo_ismapped():
                    slot["row"].pack(fill="x")
                c: tk.Canvas = slot["canvas"]
                cw = max(c.winfo_width(), 340)
                c.coords(slot["rect"], 0, 0, int(cw * min(1.0, tot / denom)), 4)
            else:
                if slot["row"].winfo_ismapped():
                    slot["row"].pack_forget()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    enable_high_dpi()
    if not acquire_single_instance_mutex():
        sys.exit(0)
    app = AIWorkstationMonitor()
    app.run()
