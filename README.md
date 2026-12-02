# AI Workstation Monitor

A lightweight, zero-flicker Windows desktop monitor for developers running local AI agents (Antigravity, Codex), Python training/quant jobs, and batch workers.

一款专为重度 AI Agent / 挂机跑脚本开发者打造的轻量级 Windows 桌面常驻监控工具（浅白色 Win11 风格，仅依赖 `psutil`）。

---

## Features / 核心特性

- **Hardware & GPU HUD / 一屏硬件监控**
  - Real-time CPU, RAM, NVIDIA GPU (**temperature**, utilization, VRAM via `nvidia-smi`), disk free space (auto warning when low), and power status.
- **Background Script & Agent Tracker / 后台脚本与并发看板**
  - Unlike Windows Task Manager (which only shows anonymous `python.exe` rows), automatically parses command lines to display script names, custom categories, memory usage, uptime, and active headless Agent concurrency. Click any row to inspect its full command line.
- **Local LLM Token Usage Dashboard / 本地 Token 消耗统计**
  - Built-in incremental `mtime + size` cached scanner (~50ms warm refresh) for local Antigravity and Codex session logs.
  - **By Time Window**: Instant toggle between `Last 1h` / `Today` / `Last 7d` (Total, Net Non-Cached, Output, Cache Hit Rate) + **Last 6 Hours** hourly bar chart.
  - **By Model & Task**: Top models and task categories with percentage bars and output breakdown.
- **Smooth & Unobtrusive / 丝滑不打扰**
  - Pre-allocated reusable UI widgets (zero destroy/rebuild flicker).
  - Global **`Alt + Q`** hotkey (native Win32 `RegisterHotKey`, no keyboard hook) to toggle show/hide anywhere.
  - Native minimize, always-on-top toggle, translucent mode, and 1-line compact bar mode.
  - Auto-sleeps background polling when hidden or minimized (near-zero CPU usage).

---

## Quick Start / 快速上手

### 1. Install Dependency / 安装依赖

Requires Python 3.10+ on Windows (`tkinter` is included in standard Windows Python):

```bash
pip install -r requirements.txt
```

### 2. Run / 启动运行

- **Direct run**:
  ```bash
  python -X utf8 monitor.py
  ```
- **Silent run (no console window / 无黑框常驻)**:
  Double-click `start_silent.vbs`.

### 3. Shortcuts & Controls / 快捷键与交互

| Action | Control |
| :--- | :--- |
| Show / Hide window anywhere | **`Alt + Q`** |
| Minimize to taskbar | Native `—` button |
| Hide to background | Native `✕` button |
| Quit completely | Bottom-right `退出监控` button |
| Compact 1-line bar / Topmost / Translucent | Top toolbar buttons |

---

## Optional Configuration / 可选配置

Copy `config.example.json` to `config.json` to customize session log directories or keyword-based task categories:

```json
{
  "antigravity_brain_dir": "~/.gemini/antigravity/brain",
  "codex_sessions_dir": "~/.codex/sessions",
  "keep_awake_status_json": "",
  "lookback_days": 7,
  "task_rules": [
    { "keyword": "quant", "label": "Quant / Research" },
    { "keyword": "train", "label": "Model Training" }
  ],
  "process_categories": [
    { "keyword": "train", "label": "Train" },
    { "keyword": "quant", "label": "Quant" }
  ]
}
```

> Environment variable `CODEX_HOME` is also automatically respected (`$CODEX_HOME/sessions`).

---

## Auto-Start on Windows Login (Optional) / 开机自启（可选）

Run in PowerShell (adjust path to your clone directory):

```powershell
$action = New-ScheduledTaskAction -Execute "pythonw.exe" -Argument '-X utf8 "C:\path\to\ai-workstation-monitor\monitor.py"'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "AIWorkstationMonitor" -Action $action -Trigger $trigger -Settings $settings -Force
```

---

## License

MIT License.
