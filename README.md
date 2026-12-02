# AI Workstation Monitor

[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0284C7)](#quick-start--快速上手)
[![Python](https://img.shields.io/badge/python-3.10%2B-059669)](#quick-start--快速上手)
[![License: MIT](https://img.shields.io/badge/License-MIT-64748B)](LICENSE)

**Lightweight cross-platform desktop HUD for AI developers**: monitor CPU, RAM, NVIDIA GPU temperature & VRAM, background Python / AI Agent workers, and **local LLM token usage** (Antigravity, Codex, Claude Code) in one clean, zero-flicker window.

一款专为 **AI Agent / 量化研究 / 模型训练 / 批处理挂机开发者** 打造的轻量级跨平台桌面监控工具（Windows / macOS / Linux，浅白色极简风格，仅依赖 `psutil`）。

---

## Why This Instead of Task Manager? / 和任务管理器有什么区别？

| Capability | OS Task Manager / Activity Monitor | AI Workstation Monitor |
| :--- | :--- | :--- |
| **Identify Python / Agent scripts** | Only shows anonymous `python.exe` / `python3` rows | Parses command lines into **script name, category tag, memory, uptime, and Agent concurrency** |
| **Local LLM Token Tracker** | None | Real-time **1h / Today / 7d** breakdown, **last 6h hourly bars**, **by model**, and **by task** (Antigravity + Codex + Claude Code) |
| **Single-screen Hardware HUD** | Requires switching tabs for CPU / RAM / GPU / Disks | One compact card with **GPU temp**, VRAM, all drives (auto low-space warning), and power status |
| **Zero-overhead Toggle** | Heavy window | Global **`Alt + Q`** (Windows) show/hide, 1-line compact bar, auto-sleeps polling when hidden |

---

## Supported AI Coding & Agent Ecosystems / 支持的本地 Token 生态

- **Google Antigravity** (`~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`)
- **OpenAI Codex CLI / App** (`~/.codex/sessions/YYYY/MM/DD/*.jsonl` or `$CODEX_HOME/sessions`)
- **Anthropic Claude Code** (`~/.claude/projects/*/*.jsonl`)

> Uses incremental `(mtime_ns, size)` caching: warm refreshes take **~50 ms** and never block the UI.

---

## Quick Start / 快速上手

### 1. Clone & Install

```bash
git clone https://github.com/Yyccc123/ai-workstation-monitor.git
cd ai-workstation-monitor
pip install -r requirements.txt
```

### 2. Launch / 按平台启动

- **Windows (Silent, No Console / 无黑框常驻)**:
  Double-click `start_silent.vbs`, or run `pythonw -X utf8 monitor.py`.
  Press **`Alt + Q`** anywhere to show/hide.
- **macOS (Apple Silicon & Intel)**:
  ```bash
  chmod +x start_mac.command
  ./start_mac.command
  ```
- **Linux**:
  ```bash
  chmod +x start_linux.sh
  ./start_linux.sh
  ```

---

## Optional Configuration / 可选配置

Copy `config.example.json` to `config.json` to customize log paths or keyword-based task/process categories:

```json
{
  "antigravity_brain_dir": "~/.gemini/antigravity/brain",
  "codex_sessions_dir": "~/.codex/sessions",
  "claude_projects_dir": "~/.claude/projects",
  "keep_awake_status_json": "",
  "lookback_days": 7,
  "task_rules": [
    { "keyword": "quant", "label": "Quant / Research" },
    { "keyword": "train", "label": "Model Training" }
  ]
}
```

---

## Auto-Start on Windows Login (Optional) / Windows 开机自启

```powershell
$action = New-ScheduledTaskAction -Execute "pythonw.exe" -Argument '-X utf8 "C:\path\to\ai-workstation-monitor\monitor.py"'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "AIWorkstationMonitor" -Action $action -Trigger $trigger -Settings $settings -Force
```

---

## Keywords

`ai-workstation-monitor` · `llm-token-tracker` · `antigravity` · `codex` · `claude-code` · `gpu-temperature-monitor` · `windows-desktop-widget` · `macos-system-monitor` · `python-process-monitor` · `developer-tools`

## License

MIT License.
