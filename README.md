# voice-notify

> Local, privacy-first Japanese voice notification daemon for AI coding agents on macOS (Apple Silicon): native Swift CoreAudio headphone gate + in-memory `AVAudioPlayer` playback + optional runtime Irodori-TTS v5 synthesis.

**[简体中文简介](#简体中文简介)** · **[Architecture](#architecture)** · **[Privacy & Audio Gates](#privacy--audio-gates)** · **[Quick Start](#quick-start)** · **[Agent Hook Setup](#agent-hook-setup)** · **[Legal & Audio Notice](#legal--audio-notice)**

---

## Why voice-notify?

When running multiple coding agents (Claude Code, Antigravity, Codex, etc.) in parallel, terminal bells and banner notifications are easy to miss — yet spoken alerts must **never** leak through laptop speakers during a call or stutter under heavy compilation load.

`voice-notify` solves this with a two-tier local architecture:

- **Ultra-low-latency native Swift hook client (`voice-notify-hook`)**: 80 ms monotonic end-to-end deadline, bounded non-blocking stdin read, `SO_NOSIGPIPE`, always exits `0` (with `--emit-empty-json` emitting `{}` for strict hook contracts).
- **Zero-stutter in-memory playback (`voice-notifyd`)**: Runs with `ProcessType=Interactive`, preloads WAV clips entirely into RAM via `AVFoundation` (`AVAudioPlayer(data:)`), and continuously monitors CoreAudio routing every 60 ms during playback — stopping immediately if headphones disconnect or a microphone activates.
- **Two-tier routing (0-GPU fast path + runtime TTS)**:
  - Standard events (`stop`, `permission_prompt`, `needs_input`, `error`, `notification`, `auth_success`) rotate non-repeatingly across a pre-generated multi-variant Japanese clip pool (`manifest.json`) in `< 1 ms` with **0 GPU / 0 cold start**.
  - Dynamic events (`--project`, `--tool`, `--text`) or uncached scenarios route over a `0600` Unix Domain Socket (`tts.sock`) to `scripts/tts_worker.py` (content-addressed SHA-256 disk cache + automatic MPS idle unload + automatic fallback to static cache on timeout/error).
- **Bring-Your-Own-Voice (`voices.json`)**: No third-party or copyrighted voice assets are bundled. Supply your own legally licensed, self-recorded, or open-licensed reference audio in `<base_dir>/voices.json`.

---

## Architecture

```text
Claude Code / Antigravity / Codex / custom hooks
   │  (stdin JSON, < 15 ms typical, 80 ms hard deadline, exit 0)
   ▼
voice-notify-hook (Swift)
   │  UTF-8 JSONL over 0600 UDS (<base_dir>/notify.sock)
   ▼
voice-notifyd (Swift, ProcessType=Interactive, single-instance flock)
   ├── Priority queue (permission > needs_input/error > stop) & dedup w/ rollback
   ├── CoreAudio Gate #1 (pre-synth): headphone transport + fail-closed mic_state == idle
   ├── Tier 1 (static event)  ──▶ manifest.json multi-variant pool (< 1 ms, 0 GPU)
   ├── Tier 2 (dynamic/miss)  ──▶ tts.sock (0600) ──▶ tts_worker.py (Irodori-TTS v5 on MPS)
   │                                                    ├── Strict schema & tag-strip defense
   │                                                    ├── F0 >= 200 Hz + peak QA gate
   │                                                    ├── Managed-path LRU disk cache
   │                                                    └── Monotonic idle MPS unload (600 s)
   ├── CoreAudio Gate #2 (post-synth) + post-synth TTL re-check + independent F0 >= 200 Hz gate
   └── AVAudioPlayer(data:) in-RAM playback + 60 ms live route watchdog (stop on unplug/mic busy)
```

---

## Privacy & Audio Gates

| Layer | Enforcement |
|---|---|
| **Output routing** | Allows only non-speaker Bluetooth (`blue`), wired headphones (`bltn` with `'hdpn'` FourCC or `headphone`/`耳机`), or named non-speaker USB audio (rejects unnamed USB devices and `speaker`/`扬声器`/`スピーカー`/`soundbar`/`display`/`monitor`/`hdmi`). |
| **Microphone gate (fail-closed)** | Reads `kAudioDevicePropertyDeviceIsRunningSomewhere` on `default_input` (`kAudioObjectPropertyScopeInput`) only — never trusts output device `in_running`. Missing device or CoreAudio error maps to `unknown(OSStatus)` and **blocks playback**. |
| **Production anti-bypass** | `sim_route` / `sim_route_post` are rejected in production (`sim_route_disabled`). Only `--allow-sim-route` enables them for testing and forces `dry_run = true`. |
| **Socket & instance safety** | Both `notify.sock` and `tts.sock` are `0600`, guarded by non-blocking `flock`, refuse to unlink non-socket paths, and verify `(st_dev, st_ino)` ownership before cleanup. |
| **External volume safety** | When `BASE_DIR` resides under `/Volumes/<vol>`, `statfs` (Swift) and `os.path.ismount` (Python/Makefile) verify an active mount point before creating directories or writing logs. |
| **Audio QA & prompt safety** | Native Japanese inference (no `jieba`/`pypinyin`); strips Irodori v5 inline control tags (`[...]`/`<...>`) from dynamic inputs; rejects low-pitch (`F0 < 200 Hz`), silent (`peak < 0.08`), or runaway-duration clips. |

---

## Quick Start

### Prerequisites

- **macOS on Apple Silicon** with Xcode Command Line Tools (`swiftc`).
- **Python 3.10+** (standard library is enough for `make test` and `scripts/check_sockets.py`).
- **For TTS synthesis (`make cache` / `tts_worker.py`)**: A Python virtualenv with [Aratako/Irodori-TTS](https://github.com/Aratako/Irodori-TTS), PyTorch (MPS), `librosa`, `soundfile`, `torchaudio`, plus local weights for `Aratako/Irodori-TTS-v5-Small-MF` and `Semantic-DACVAE-Japanese-32dim`.

### 1. Build & Run Self-Tests (No GPU or Audio Required)

```bash
make build
make test
make check-route
```

### 2. Configure Your Voice Profiles & Paths

Copy the example voice configuration into your runtime `BASE_DIR` (defaults to `~/Library/Application Support/voice-notify`, or override via `local.mk` / `VOICE_NOTIFY_BASE_DIR`):

```bash
mkdir -p "$HOME/Library/Application Support/voice-notify"
cp config/voices.example.json "$HOME/Library/Application Support/voice-notify/voices.json"
# Edit voices.json and set ref_wav to your own clean, licensed reference WAV (5-15 s, mono/stereo)
```

Optional local overrides (gitignored): create `local.mk` in the repo root:

```makefile
BASE_DIR := /Volumes/MySSD/voice-notify
VENV_PY := /path/to/Irodori-TTS/.venv/bin/python
TTS_MODEL := /path/to/Irodori-TTS-v5-Small-MF/model.safetensors
TTS_CODEC := /path/to/Semantic-DACVAE-Japanese-32dim/weights.pth
HF_HOME := /path/to/hf-cache
```

### 3. Pre-generate the Static Clip Pool & Install LaunchAgents

```bash
make cache          # Generates 100 harness-specific Japanese variants atomically
make install-agent  # Installs binaries to ~/.local/bin, renders LaunchAgents, and pings both sockets
make status         # Verifies LaunchAgents, 0600 sockets, and live CoreAudio route gate
```

---

## Agent Hook Setup

### Claude Code (`~/.claude/settings.json`)

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event stop", "async": true }
        ]
      }
    ],
    "StopFailure": [
      {
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event error", "async": true }
        ]
      }
    ],
    "PermissionRequest": [
      {
        "matcher": "*",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event permission_prompt", "async": true }
        ]
      }
    ],
    "PermissionDenied": [
      {
        "matcher": "*",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event error", "async": true }
        ]
      }
    ],
    "Elicitation": [
      {
        "matcher": "*",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event needs_input", "async": true }
        ]
      }
    ],
    "Notification": [
      {
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude", "async": true }
        ]
      }
    ]
  }
}
```

### Antigravity (`~/.gemini/config/hooks.json`)

```json
{
  "voice-notify": {
    "enabled": true,
    "PreToolUse": [
      {
        "matcher": "ask_question",
        "hooks": [
          {
            "type": "command",
            "command": "~/.local/bin/voice-notify-hook --agent agy --emit-empty-json",
            "timeout": 5
          }
        ]
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": "~/.local/bin/voice-notify-hook --agent agy --emit-empty-json",
        "timeout": 5
      }
    ]
  }
}
```

> Antigravity `Stop` rules implemented in `voice-notify-hook`: subagents (`rootConversationId != conversationId`) and `USER_CANCELED` are always suppressed; `ERROR` and budget exhaustion still alert (`error`) even when `fullyIdle == false`; normal `Stop` is suppressed while `fullyIdle == false`.

---

## Makefile Commands

| Command | Description |
|---|---|
| `make build` | Compile `build/voice-notifyd` and `build/voice-notify-hook` |
| `make test` | Run end-to-end dry-run & security regression suite (`scripts/verify_daemon.py`) |
| `make check-route` | Print current CoreAudio headphone/mic gate verdict as JSON |
| `make cache` | Pre-generate Japanese clip pool into an immutable `cache/generations/<id>/` directory |
| `make worker` | Run `tts_worker.py` in the foreground (defaults to isolated `WORKER_BASE=/tmp/voice-notify-dev`) |
| `make install-agent` | Stop existing agents, install binaries, render plists, bootstrap LaunchAgents, and ping sockets |
| `make status` | Check LaunchAgents, `0600` sockets (`scripts/check_sockets.py`), and live route verdict |
| `make restart` / `make stop` | Restart or unload both LaunchAgents |

---

## Legal & Audio Notice

- **Source code license**: MIT (see [LICENSE](./LICENSE)).
- **No bundled voice assets or weights**: This repository contains **zero** audio files, voice clones, or model weights. Users must provide their own legally authorized, self-recorded, or permissively licensed reference audio in `voices.json`, and comply with the licenses and terms of any upstream TTS models (such as `Aratako/Irodori-TTS-v5-Small-MF` and `Semantic-DACVAE-Japanese-32dim`) and applicable laws regarding voice rights.

---

## 简体中文简介

面向 Apple Silicon macOS 的本地日语语音事件通知系统，适用于 Claude Code、Antigravity、Codex 等 AI 编程代理：

- **隐私门禁防外放**：进程内 CoreAudio 路由检测，仅在蓝牙耳机、有线耳机或具名非扬声器 USB 音频连接且默认输入麦克风明确空闲（`idle`，读取失败或未知一律闭锁）时播报；合成前、合成后、播放期间全程监控，摘耳机或开麦即刻停播。
- **高负载零卡顿**：守护进程以 `ProcessType=Interactive` 运行，使用 `AVAudioPlayer(data:)` 将 WAV 整段预加载进内存后播放；固定场景直接走 `manifest.json` 多变体池零 GPU 轮播（`< 1 ms`），带动态参数或缓存未命中时才走 `tts.sock` 实时合成并在空闲后自动卸载模型。
- **合规解耦**：仓库不含任何第三方音频或模型权重，音色与参考音频通过外部 `<base_dir>/voices.json` 配置（示例见 [config/voices.example.json](./config/voices.example.json)），本机路径通过 `local.mk`（已 `.gitignore`）或环境变量覆盖。
