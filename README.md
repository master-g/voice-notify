# voice-notify

> Local, privacy-oriented Japanese voice notification daemon for AI coding agents on macOS (Apple Silicon): native Swift CoreAudio mic & optional headphone gate + in-memory `AVAudioPlayer` playback + optional runtime Irodori-TTS v5 synthesis.

**[简体中文简介](#简体中文简介)** · **[Architecture](#architecture)** · **[Privacy & Audio Gates](#privacy--audio-gates)** · **[Quick Start](#quick-start)** · **[Voice Quality Research & Replication Guide](#voice-quality-research--replication-guide)** · **[Agent Hook Setup](#agent-hook-setup)** · **[Agent Blueprint Prompts](#agent-blueprint-prompts)** · **[Local Data & Privacy](#local-data--privacy)** · **[Legal & Audio Notice](#legal--audio-notice)**

---

## Why voice-notify?

When running multiple coding agents (Claude Code, Antigravity, Codex, etc.) in parallel, terminal bells and banner notifications are easy to miss — yet spoken alerts should not leak through laptop speakers during a call or stutter under heavy compilation load.

`voice-notify` addresses this with a two-tier local architecture:

- **Low-latency native Swift hook client (`voice-notify-hook`)**: Bounded non-blocking stdin read, bounded UDS socket timeout (`SO_NOSIGPIPE`), always exits `0` (with `--emit-empty-json` emitting `{}` for strict hook contracts).
- **In-memory playback under load (`voice-notifyd`)**: Runs with `ProcessType=Interactive`, preloads WAV clips into RAM via `AVFoundation` (`AVAudioPlayer(data:)`) to reduce playback stutter from storage/CPU contention, and polls CoreAudio routing (~60 ms interval) during playback to stop if a microphone becomes active (or if headphones disconnect when `--require-headphones` / `REQUIRE_HEADPHONES := 1` is enabled).
- **Two-tier routing (0-GPU fast path + runtime TTS)**:
  - Standard events (`stop`, `permission_prompt`, `needs_input`, `error`, `notification`, `auth_success`) select non-repeatingly from a pre-generated multi-variant Japanese clip pool (`manifest.json`) in memory without waking the GPU or Python worker.
  - Dynamic events (`--project`, `--text`, or `--include-context` extracting `cwd`/`tool_name` from hook stdin) or uncached scenarios route over a `0600` Unix Domain Socket (`tts.sock`) to `scripts/tts_worker.py` (SHA-256 fingerprint-keyed disk cache + automatic MPS idle unload + automatic fallback to static cache on timeout/error).
- **Bring-Your-Own-Voice (`voices.json`)**: No third-party or copyrighted voice assets are bundled. Supply your own self-recorded or explicitly authorized reference audio in `<base_dir>/voices.json`.

---

## Architecture

```text
Claude Code / Antigravity / Codex / custom hooks
   │  (stdin JSON, ~10-20 ms typical, bounded read/socket timeouts, exit 0)
   ▼
voice-notify-hook (Swift)
   │  UTF-8 JSONL over 0600 UDS (<base_dir>/notify.sock)
   ▼
voice-notifyd (Swift, ProcessType=Interactive, single-instance flock)
   ├── Priority queue (permission > needs_input/error > stop) & dedup w/ rollback
   ├── CoreAudio Gate #1 (pre-synth): fail-closed mic_state == idle (+ optional headphone gate)
   ├── Tier 1 (static event)  ──▶ manifest.json multi-variant pool (0 GPU, 0 cold start)
   ├── Tier 2 (dynamic/miss)  ──▶ tts.sock (0600) ──▶ tts_worker.py (Irodori-TTS v5, MPS or MLX)
   │                                                    ├── Strict schema & tag-strip defense
   │                                                    ├── F0 >= 200 Hz + peak QA gate
   │                                                    ├── Managed-path LRU disk cache
   │                                                    └── Monotonic idle MPS unload (600 s)
   ├── CoreAudio Gate #2 (post-synth) + post-synth TTL re-check + independent F0 >= 200 Hz gate
   └── AVAudioPlayer(data:) in-RAM playback + ~60 ms route polling watchdog (stop on unplug/mic busy)
```

---

## Privacy & Audio Gates

| Layer | Enforcement |
|---|---|
| **Output routing** | By default (`REQUIRE_HEADPHONES=0`), allows any valid default output device whenever the microphone is idle. When explicitly restricted (`REQUIRE_HEADPHONES := 1` in `local.mk` / `--require-headphones`), allows only non-speaker Bluetooth (`blue`), wired headphones (`bltn` with `'hdpn'` FourCC or `headphone`/`耳机`), or named non-speaker USB audio (rejects unnamed USB devices and `speaker`/`扬声器`/`スピーカー`/`soundbar`/`display`/`monitor`/`hdmi`). |
| **Microphone gate (fail-closed)** | Reads `kAudioDevicePropertyDeviceIsRunningSomewhere` on `default_input` (`kAudioObjectPropertyScopeInput`) only — never trusts output device `in_running`. Missing device or CoreAudio error maps to `unknown(OSStatus)` and blocks playback. |
| **Mid-playback watchdog** | Polls CoreAudio routing every ~60 ms while playing and calls `player.stop()` if routing becomes disallowed. Note that polling introduces a small detection window rather than an instantaneous hardware mute. |
| **Production anti-bypass** | `sim_route` / `sim_route_post` are rejected in production (`sim_route_disabled`). Only `--allow-sim-route` enables them for testing and forces `dry_run = true`. |
| **Socket & instance safety** | Both `notify.sock` and `tts.sock` are `0600`, guarded by non-blocking `flock`, refuse to unlink non-socket paths, and verify `(st_dev, st_ino)` ownership before cleanup. |
| **External volume safety** | When `BASE_DIR` resides under `/Volumes/<vol>`, `statfs` (Swift) and `os.path.ismount` (Python/Makefile) verify an active mount point before creating directories or writing logs. |
| **Audio QA & prompt safety** | Native Japanese inference (no `jieba`/`pypinyin`); strips Irodori v5 inline control tags (`[...]`/`<...>`) from dynamic inputs; rejects low-pitch (`F0 < 200 Hz`), silent (`peak < 0.08`), or runaway-duration clips. |

---

## Quick Start

### Prerequisites

- **macOS on Apple Silicon** with Xcode Command Line Tools (`swiftc`).
- **Python 3.10+** (standard library is enough for `make test` and `scripts/check_sockets.py`).
- **For TTS synthesis (`make cache` / `tts_worker.py`)**: A dedicated Python virtualenv with [Aratako/Irodori-TTS](https://github.com/Aratako/Irodori-TTS), PyTorch (MPS), `librosa`, `soundfile`, `torchaudio`, plus local weights for [Aratako/Irodori-TTS-v5-Small](https://huggingface.co/Aratako/Irodori-TTS-v5-Small) (non-distilled RF 24-step for offline static-pool generation; see [docs/research/voice-cloning-eval.md](./docs/research/voice-cloning-eval.md)) or [Aratako/Irodori-TTS-v5-Small-MF](https://huggingface.co/Aratako/Irodori-TTS-v5-Small-MF) (low-latency local MPS runtime synthesis), together with [Aratako/Semantic-DACVAE-Japanese-32dim](https://huggingface.co/Aratako/Semantic-DACVAE-Japanese-32dim) (plus any Hugging Face tokenizer/config files cached under `HF_HOME`, since `tts_worker.py` defaults to `HF_HUB_OFFLINE=1`).
- **Optional, lighter runtime worker**: a second virtualenv with `mlx-audio==0.6.13`, `librosa`, and `soundfile`, plus a local copy of [mlx-community/Irodori-TTS-v5-Small-MF-8bit](https://huggingface.co/mlx-community/Irodori-TTS-v5-Small-MF-8bit) for low-latency local MLX runtime synthesis. See [MLX runtime worker](#optional-mlx-runtime-worker).

### 1. Build & Run Self-Tests (No GPU or Audio Required)

```bash
make build
make test
make check-route
```

### 2. Configure Your Voice Profiles & Paths

Copy the example voice configuration into your runtime `BASE_DIR` (defaults to `~/Library/Application Support/voice-notify`, or override via `local.mk` / `BASE_DIR=...`):

```bash
mkdir -p "$HOME/Library/Application Support/voice-notify"
cp config/voices.example.json "$HOME/Library/Application Support/voice-notify/voices.json"
# Edit voices.json and point ref_wav to your own clean, self-recorded or explicitly authorized reference WAV (5-15 s)
```

Optional local overrides (gitignored): create `local.mk` in the repo root (recommended so `make cache`, `make install-agent`, and `make status` share one consistent configuration; keep the cloned repo in place because the TTS LaunchAgent runs `scripts/tts_worker.py` directly from `REPO_DIR`):

```makefile
BASE_DIR := /Volumes/MySSD/voice-notify
VENV_PY := /path/to/Irodori-TTS/.venv/bin/python
# Offline static-pool generation targets non-distilled Irodori-TTS-v5-Small (RF 24-step);
# see docs/research/voice-cloning-eval.md. Point WORKER_MODEL at Irodori-TTS-v5-Small-MF
# (or an MLX directory below) for low-latency local runtime synthesis.
TTS_MODEL := /path/to/Irodori-TTS-v5-Small/model.safetensors
TTS_CODEC := /path/to/Semantic-DACVAE-Japanese-32dim/weights.pth
WORKER_MODEL := /path/to/Irodori-TTS-v5-Small-MF/model.safetensors
HF_HOME := /path/to/hf-cache
```

#### Optional: MLX runtime worker

`make cache` always uses `VENV_PY` + `TTS_MODEL` (PyTorch; non-distilled `Irodori-TTS-v5-Small` RF 24-step is recommended for offline static-pool generation). The runtime worker uses `WORKER_VENV_PY` + `WORKER_MODEL` (`Irodori-TTS-v5-Small-MF` on MPS, or a *directory* containing `mlx-community/Irodori-TTS-v5-Small-MF-8bit` which `tts_worker.py` loads with `mlx-audio` instead of PyTorch).

```makefile
WORKER_VENV_PY := /path/to/mlx-venv/bin/python
WORKER_MODEL := /path/to/Irodori-TTS-v5-Small-MF-8bit   # directory, not a file
```

Measured on an M5 with 32 GB (24 Japanese phrases, 3 runs each): peak memory 5.3 GB instead of 9.4 GB, first clip after a cold start in 5-13 s instead of 26-33 s, and similar warm latency (median 0.85 s vs 0.76 s). In a 10-clip blind test one listener preferred the PyTorch model 6 times and the 8-bit model 3 times. The encoded reference is stored as `cache/runtime/ref-*.npy`; the very first synthesis for a voice uses more memory and time to create it.

### 3. Pre-generate the Static Clip Pool & Install LaunchAgents

```bash
make cache          # Generates 160 harness-specific Japanese variants atomically
make install-agent  # Installs binaries to ~/.local/bin, renders LaunchAgents, and pings both sockets
make status         # Verifies LaunchAgents, 0600 sockets, and live CoreAudio route gate
```

> Want the highest clip quality without tying up your Mac GPU (or installing PyTorch locally)? Generate the 160-clip pool offline on a Colab T4 and drop the immutable generation directory into `<base_dir>/cache/` — see [Voice Quality Research & Replication Guide](#voice-quality-research--replication-guide) below.

---

## Voice Quality Research & Replication Guide

Before locking in the current setup, we ran two systematic evaluations — one on local realtime TTS ([docs/research/realtime-tts.md](./docs/research/realtime-tts.md), Chinese) and one on Google Colab comparing 9 voice-cloning & generation paths across 3 single-blind listening rounds ([docs/research/voice-cloning-eval.md](./docs/research/voice-cloning-eval.md), Chinese).

### Key Findings (Colab Evaluation Summary)

| Path tested (Colab T4, same source voice & 24-sentence benchmark) | Blind listening takeaway | Notes |
|---|---|---|
| **Non-distilled `Irodori-TTS-v5-Small` (RF 24-step) + 3 calm ref clips (~49 s)** | **Winner** (won Round 2 & Round 3: **4.46 / 5**, cleanliness **4.63 / 5**) | Best naturalness and cleanliness for short coding notifications; zero training required. |
| Distilled `Irodori-TTS-v5-Small-MF` (MeanFlow 4-step, single or concatenated ref) | Cleanliness dropped to **3.50 / 5** | Primary source of hollowness and high-frequency friction artifacts; keep for low-latency runtime fallback only. |
| RF 24-step + LoRA (29 s probe & 10 min curated single-register corpus, step 100) | Lost in blind tests (**4.04 / 5**, 0/8 best-in-group) | Fine-tuning on acted/expressive lines shifts `duration_predictor` and cadence, hurting neutral notification prosody despite lower embedding variance. |
| RF 24-step + long concatenated ref (112.3 s) | Lost in blind tests (**3.88 / 5**) | Lowest automatic CER (1.46%) yet worse perceived naturalness (3.63/5) due to dramatic phrasing leaking in. |
| RF 24-step + Speaker Inversion | Rejected (**4.04 / 5** in R1) | Embeddings trained on RF cannot transfer cleanly to MF (median F0 dropped 335 → 288.5 Hz, CER rose to 3.64%). |
| GPT-SoVITS (`v2ProPlus` zero-shot & `v4` LoRA) | Rejected (**3.08 / 5** & **1.88 / 5**) | Weaker katakana stability and naturalness; adds `pyopenjtalk` build & Apple Silicon MPS friction. |

**Production batch result (160 clips on Colab standard T4, `1.32 CU/hr`)**:

- **Time & cost**: ~8.3 min synthesis + ~3.1 min `kotoba-whisper-v2.0` ASR audit & targeted 3-candidate rerolls (~11.4 min GPU total, **0.33 CU** end-to-end, zero local Mac GPU usage).
- **Quality gates**: **160 / 160 (100%)** passed acoustic gates on the first pass (vs ~78.8% on the previous local MF pool), median F0 347.0 Hz, final pool average CER **1.97%** after auto-rerolling 5 mispronounced clips.

### Recommended Path to Replicate (Avoid Common Pitfalls)

If you want to build your own voice pool with minimal trial and error:

1. **Curate 2–4 calm reference clips (20–50 s total), not a huge acted dataset**: Pick clean, low-noise, non-clipping (`peak < 0.99`) neutral speech in a consistent pitch register with no BGM, reverb, sighs, or theatrical delivery. Concatenate them into a single 48 kHz mono WAV (with ~0.2–0.3 s silence between clips) so Colab generation, local `make cache`, and `--reroll` share the exact same `ref_wav` input.
2. **Generate offline on a Colab standard T4**: Don't wait for L4/A100/H100 (frequently `503` in practice); `Irodori-TTS-v5-Small` peaks at ~4.2 GB VRAM and finishes all 160 clips on a standard T4 in ~10 minutes. Clone this repo in Colab to reuse `PHRASE_VARIANTS`, `measure_f0_and_normalize`, `MIN_F0_HZ`, `MIN_PEAK`, and `cache_key` from `scripts/tts_worker.py` directly.
3. **Use the proven inference & QA settings**: Load non-distilled `Aratako/Irodori-TTS-v5-Small` + `Aratako/Semantic-DACVAE-Japanese-32dim` on CUDA (`bf16`, or `fp16` if unsupported), RF 24 steps (`t_schedule_mode="nonuniform"`), `duration_scale=1.10`, deterministic seed `101 + variant * 7`. Enforce `F0 >= 200 Hz`, `peak >= 0.08`, and `0.4–12.0 s` duration, then run `kotoba-tech/kotoba-whisper-v2.0` across the whole pool and auto-reroll entries with high CER (> ~14%). Spot-listen to any remaining flags — Whisper occasionally mis-transcribes homophones or katakana acronyms (e.g., `オーエムピー` → `OM`) even when the audio is fine.
4. **Transfer cleanly & publish atomically**: If downloading archives over proxied CLI tools, split into ~25 MB chunks to avoid ~50 MB proxy drops. Place the WAVs in `<base_dir>/cache/generations/<gen_id>/`, rewrite each `wav` field in `manifest.json` to its local absolute path (preserving `agent`, `event`, `voice`, `text`, `wav`, `duration_s`, `f0_med_hz`, plus `seed`/`fingerprint`/`model` for incremental reuse), back up your previous manifest as `manifest.<tag>.bak.json`, and atomically `mv` the new `manifest.json` into place. `voice-notifyd` hot-reloads on `mtime` with zero restart.
5. **Run static-only on your Mac by default**: Set `RUNTIME_TTS := 0` in `local.mk` and run `make install-agent` (zero resident GPU/RAM overhead). If a few phrases later sound slightly off, fix just those entries via `scripts/generate_cache.py --reroll <agent:event#variant> --seed-offset 37` instead of regenerating the whole pool.

### Pitfalls You Can Skip

- **Don't use MeanFlow 4-step (`-MF`) for static pools**: Fast, but causes the hollow/raspy artifacts that motivated the switch to 24-step RF.
- **Don't try to fine-tune `-MF` weights**: Upstream `irodori_tts` explicitly blocks LoRA and Speaker Inversion initialization from distilled MeanFlow checkpoints.
- **Don't assume LoRA or 100 s+ references beat clean zero-shot**: Expressive lines leak theatrical pacing into short notifications; blind listening beat both 10-minute RF LoRA and 112 s references.
- **Don't trust WavLM-SV or CER alone**: Use metrics only to filter broken takes; always decide final winners with loudness-normalized (`-18 dBFS`), shuffled blind listening.

For full tables, hyperparameters, and methodology, see [docs/research/voice-cloning-eval.md](./docs/research/voice-cloning-eval.md) and [docs/research/realtime-tts.md](./docs/research/realtime-tts.md) (both in Chinese).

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
    "PreToolUse": [
      {
        "matcher": "AskUserQuestion",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event needs_input", "async": true }
        ]
      },
      {
        "matcher": "ExitPlanMode",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent claude --event needs_input", "async": true }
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

> `voice-notify-hook` suppresses a Claude Code `Stop` while its `background_tasks` array is non-empty (the turn is paused, not finished); `StopFailure` and other events still alert.

#### Optional: headphones-only playback

By default, `voice-notifyd` plays on any active default output device as long as the microphone is idle (`REQUIRE_HEADPHONES ?= 0`). To restrict playback to headphones/USB audio only, set `REQUIRE_HEADPHONES := 1` in `local.mk` and run `make install-agent` (passes `--require-headphones` to `voice-notifyd`).

#### Optional: static clips only (no runtime TTS)

Set `RUNTIME_TTS := 0` in `local.mk` and run `make disable-tts`. Alerts that carry a tool or project name then play the generic pre-generated clip. Later `make install-agent`, `make restart`, and `make status` runs keep the worker off. To re-enable it, remove that line and run `make install-agent`.

#### Optional: spoken summaries (`integrations/claude-voice-summary`)

> Experimental and on hold: long realtime clips had audible artifacts and took several seconds to start. See the [realtime TTS research notes](./docs/research/realtime-tts.md) (Chinese).

A Claude Code mod that replaces the generic clip with a short Japanese summary of what Claude finished, asked, or needs permission for. It calls Claude Haiku 5.5 through the session's own login (no API key; usage counts toward that session), then speaks the whole text in one synthesis via `voice-notify-hook --text`.

```bash
make install-agent          # the hook and daemon must be current
make install-voice-summary  # new Claude Code sessions load the mod
```

- **What is sent**: the final reply, question, or permission request (at most about 6,000 characters) goes to the Claude API. Text that looks like a key, password, or one-time code is not sent and plays the static clip.
- **What is stored**: the spoken summary text stays in `<base_dir>/cache/runtime/index.json` (`0600`, up to 250 clips).
- **Fallback**: a model error, a 5 s model timeout, leftover Latin letters, more than 120 characters, or 12 s of synthesis (for example a cold worker) plays the static clip.
- **No double alerts**: while loaded, the mod sets `VOICE_NOTIFY_SUMMARY=1`, and `voice-notify-hook` skips the events the mod announces. Keep the hooks above; they still cover errors, idle prompts, elicitations, `claude -p`, and sessions without the mod.
- **Names**: add readings for project names in `~/.config/voice-notify/kana.json`, e.g. `{"my-app": "マイアップ"}`.
- **Disable**: delete the `~/.claude/skills/voice-summary` symlink.

Summaries can omit a detail; the screen stays authoritative.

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

### OpenAI Codex CLI (`~/.codex/hooks.json`, requires `[features] hooks = true` in `~/.codex/config.toml`)

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent codex --event stop", "timeout": 5 }
        ]
      }
    ],
    "PermissionRequest": [
      {
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent codex --event permission_prompt", "timeout": 5 }
        ]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "^(request_user_input|request_user_input_async)$",
        "hooks": [
          { "type": "command", "command": "~/.local/bin/voice-notify-hook --agent codex --event needs_input", "timeout": 5 }
        ]
      }
    ]
  }
}
```

### Pi (`~/.pi/agent/extensions/voice-notify.ts`) & OMP (`~/.omp/agent/extensions/voice-notify.ts`)

Both Pi (`@earendil-works/pi-coding-agent`) and OMP (`@oh-my-pi/pi-coding-agent`) load in-process TypeScript extensions. Run:

```bash
make install-integrations
```

This symlinks:

- `integrations/pi-voice-notify.ts` → `~/.pi/agent/extensions/voice-notify.ts` (maps `agent_end`+`agent_settled`, `ask_user*`/`plan_mode_complete`, and `ui_prompt_start(confirm)`; suppresses headless `pi-subagents` and child sessions with `parentSession`).
- `integrations/omp-voice-notify.ts` → `~/.omp/agent/extensions/voice-notify.ts` (maps `session_stop`, `tool_approval_requested`, `ask`, and `write` plan proposals; suppresses `ctx.agent.kind === "sub"` subagents).

Both extensions dial `<base_dir>/notify.sock` directly over `node:net` with an 80 ms timeout and fail silently (no subprocess spawn).

---

## Agent Blueprint Prompts

Want an AI coding agent (Claude Code, Codex, Antigravity, Pi, etc.) to recreate this project from scratch, port it to another OS/TTS backend, or wire up a new agent harness? Copy one of the prompts below directly into your agent session.

### 1. Recreate From Scratch (Same Architecture & Safety Invariants)

```text
Build a local, privacy-first voice notification system for AI coding agents on macOS (Apple Silicon), modeled after the architecture and invariants of `voice-notify`:

1. Two native Swift binaries (zero SwiftPM dependencies, compiled with `swiftc -O`):
   - `voice-notify-hook`: fire-and-forget UDS JSONL client; single monotonic 80 ms end-to-end budget across non-blocking stdin read + connect/write/read; `SO_NOSIGPIPE`; always exits 0; `--emit-empty-json` prints `{}` on every exit path; maps Claude Code, Antigravity (`agy`), and Codex hook payloads into `stop`, `permission_prompt`, `needs_input`, `error`, `notification`.
   - `voice-notifyd`: runs as a `ProcessType=Interactive` LaunchAgent; `0600` UDS `notify.sock` guarded by non-blocking `flock`, `S_ISSOCK` check, and `(st_dev, st_ino)` cleanup; priority queue (`permission_prompt` > `needs_input`/`error` > `stop`) with monotonic dedup committed only after enqueue (rolled back on eviction); in-memory `AVAudioPlayer(data:)` playback with `AVAudioPlayerDelegate` completion tracking and live CoreAudio route monitoring.
2. CoreAudio fail-closed privacy gate:
   - Allow only non-speaker Bluetooth (`blue`), wired headphones (`bltn` + `'hdpn'`/`headphone`), or named non-speaker USB audio.
   - Read `kAudioDevicePropertyDeviceIsRunningSomewhere` on `default_input` (`kAudioObjectPropertyScopeInput`) only; model mic state as 3-state (`idle` / `busy` / `unknown(OSStatus)`) and block on anything other than `idle`.
   - Re-check routing before synthesis, immediately before `player.play()` (after `prepareToPlay()`), and continuously during playback.
   - Reject simulated routes (`sim_route`) in production unless `--allow-sim-route` is explicitly passed (and force `dry_run = true`).
3. Two-tier routing & runtime TTS worker (`scripts/tts_worker.py` + `scripts/generate_cache.py`):
   - Standard static events rotate non-repeatingly across an immutable generation-published `manifest.json` pool (0 GPU, 0 cold start).
   - Dynamic context (`project`/`tool`/`text`) or cache misses call a `0600` UDS Python worker (`tts.sock`, single-instance `flock` acquired *before* touching shared cache, split state/inference locks, strict request schema validation, managed-path-only LRU eviction, monotonic idle GPU unload, and `F0 >= 200 Hz` + peak QA gates).
   - Keep voice profiles and user-supplied licensed reference WAVs strictly outside the repo in `<base_dir>/voices.json`; verify `/Volumes/<vol>` with `statfs`/`os.path.ismount` before creating directories or writing logs.
4. Verification & deployment:
   - Ship a zero-GPU stdlib regression suite (`scripts/verify_daemon.py`) that fails loudly on timeouts, tests real routing predicate snapshots, production `sim_route` rejection, JSONL fragmentation, single-instance `flock`, deterministic full-queue priority overflow + dedup rollback, managed-path cache eviction, and 10 concurrent hooks.
   - Render LaunchAgent plists safely via `plistlib` and verify `0600` socket permissions + ping health after install.
```

### 2. Port to Another Language / TTS Backend (e.g., English/Chinese, Kokoro / Piper / Local API)

```text
Inspect this repository (`voice-notify`) and adapt it to my environment while preserving all privacy, security, and latency invariants:
- Target OS / audio backend: [macOS CoreAudio | Linux PipeWire/PulseAudio | Windows WASAPI]
- Target spoken language & style: [e.g., concise English / Mandarin / Japanese]
- Target TTS backend: [e.g., Kokoro-82M / Piper / Qwen3-TTS / local OpenAI-compatible TTS server]
- Target coding agents: [e.g., Claude Code, Codex, Antigravity, OpenCode, Pi]

Requirements:
1. Keep the two-tier architecture: pre-generated multi-variant static clip pool (5-6 variants per agent/scenario, non-repeating rotation, 0 GPU) + optional runtime synthesis with managed-path LRU cache and automatic static fallback on timeout/error.
2. Keep the fail-closed headphone + microphone gate (block speakers/HDMI/virtual outputs and block whenever mic is busy or unknown), single-instance `flock`, `0600` socket permissions, and strict production rejection of simulated routes.
3. Keep all voice profiles and reference audio strictly in an external `<base_dir>/voices.json` (never commit personal paths or third-party audio).
4. Update `scripts/verify_daemon.py` so `make test` validates the adapted routing, phrase pool, and worker contract without requiring GPU weights.
```

### 3. Add a New Agent Harness Integration (e.g., Pi / OMP / OpenCode / Custom CLI)

```text
Add first-class support for the `[AGENT_NAME]` coding harness to `voice-notify`:
1. Inspect `[AGENT_NAME]`'s native hook or extension lifecycle events and identify exact signals for: task completed (`stop`), permission approval (`permission_prompt`), user question / plan confirmation (`needs_input`), and failure (`error`), plus how to filter out subagents, headless runs, and user cancellations.
2. Add an integration adapter (either hook payload mapping in `src/voice_notify_hook.swift` or a minimal in-process UDS JSONL client extension under `integrations/` that connects to `notify.sock` with an 80 ms timeout and fails silently).
3. Add 5-6 distinct harness-specific phrase variants per scenario to `scripts/tts_worker.py` and add unit + end-to-end regression tests in `scripts/verify_daemon.py`.
4. Document the exact setup snippet in `README.md` without modifying my live host configs until I confirm.
```

---

## Makefile Commands

| Command | Description |
|---|---|
| `make build` | Compile `build/voice-notifyd` and `build/voice-notify-hook` |
| `make test` | Run end-to-end dry-run & security regression suite (`scripts/verify_daemon.py`) |
| `make check-route` | Print current CoreAudio output/mic gate verdict as JSON (add `REQUIRE_HEADPHONES=1` to test headphones-only mode) |
| `make cache` | Pre-generate all 160 Japanese clips into an immutable `cache/generations/<id>/` directory |
| `make cache-incremental` | Reuse verified matching clips from `manifest.json` and synthesize only new/changed variants |
| `make install-voice-summary` | Enable the Claude Code spoken-summary mod (sends replies to Claude Haiku) |
| `make install-integrations` | Symlink `integrations/pi-voice-notify.ts` and `integrations/omp-voice-notify.ts` into `~/.pi` & `~/.omp` |
| `make worker` | Run `tts_worker.py` in the foreground (defaults to isolated `WORKER_BASE=/tmp/voice-notify-dev`) |
| `make install-agent` | Stop existing agents, install binaries, render plists, bootstrap LaunchAgents, and ping sockets |
| `make status` | Check LaunchAgents, `0600` sockets (`scripts/check_sockets.py`), and live route verdict |
| `make restart` / `make stop` | Restart or unload both LaunchAgents |

---

## Local Data & Privacy

All runtime files stay strictly on your machine, primarily under `<base_dir>` plus a small set of macOS host config and log paths:

- `<base_dir>/logs/daemon.jsonl` (rotated at 5 MB): records event names, session IDs, audio output/input device names, route reasons, and playback status.
- `<base_dir>/cache/runtime/index.json` (`0600`) & `*.wav` (`0600`, inside `0700` dir, bounded to 250 items): caches dynamic TTS clips keyed by a 24-hex SHA-256 hash of `(model fingerprint, codec fingerprint, voice, ref WAV fingerprint, text, style, seed, duration_scale)`. Note that `index.json` stores the synthesized phrase text locally for debugging/bookkeeping; by default, `voice-notify-hook` does **not** send project/tool context unless `--include-context`, `--project`, or `--text` is explicitly passed.
- **Host files outside `<base_dir>`**:
  - `~/Library/Logs/voice-notify.log` and `~/Library/Logs/voice-notify-tts.log`: stdout/stderr logs captured by `launchd` for the two LaunchAgents.
  - `~/.config/voice-notify/base_dir`: plain-text pointer to `<base_dir>` written by `make install-agent` for hook clients.
  - `~/.config/voice-notify/kana.json` (optional): user-defined katakana pronunciation overrides for project names (used by `integrations/claude-voice-summary`).
- **Cleanup & sharing**: To wipe runtime history and LaunchAgent logs, delete `<base_dir>/cache/runtime/`, `<base_dir>/logs/`, and the `launchd` logs:

```bash
rm -rf "<base_dir>/cache/runtime" "<base_dir>/logs" \
  ~/Library/Logs/voice-notify.log ~/Library/Logs/voice-notify-tts.log
```

Always redact session IDs, device names, and custom text before attaching logs to public issue reports.

---

## Legal & Audio Notice

- **Source code license**: MIT (see [LICENSE](./LICENSE)).
- **No bundled voice assets or weights**: This repository contains **zero** audio files, voice clones, or model weights.
- **Voice rights & upstream model ethics**: Users must supply only self-recorded or explicitly authorized reference audio in `voices.json`, and must comply with applicable voice/publicity rights and the license & ethical use terms of upstream models — notably [Aratako/Irodori-TTS-v5-Small-MF](https://huggingface.co/Aratako/Irodori-TTS-v5-Small-MF) (MIT, with explicit ethical notice requiring consent before cloning/imitating an individual's voice) and [Aratako/Semantic-DACVAE-Japanese-32dim](https://huggingface.co/Aratako/Semantic-DACVAE-Japanese-32dim) (MIT).

---

## 简体中文简介

面向 Apple Silicon macOS 的本地日语语音事件通知系统，适用于 Claude Code、Antigravity、Codex 等 AI 编程代理：

- **隐私门禁可配置**：进程内 CoreAudio 路由检测，默认在任意有效输出设备且默认输入麦克风明确空闲（`idle`，读取失败或未知一律闭锁）时播报；在 `local.mk` 设置 `REQUIRE_HEADPHONES := 1`（或传 `--require-headphones`）时收紧为仅蓝牙耳机、有线耳机或具名非扬声器 USB 音频可播。合成前、合成后及播放期间约每 60 ms 持续复核，开麦（或限制模式下摘耳机）即停播。
- **高负载防卡顿**：守护进程以 `ProcessType=Interactive` 运行，使用 `AVAudioPlayer(data:)` 将 WAV 整段预加载进内存后播放；固定场景直接走 `manifest.json` 多变体池零 GPU 轮播，带动态参数或缓存未命中时才走 `tts.sock` 实时合成并在空闲后自动卸载模型。
- **合规解耦与 Agent 复刻**：仓库不含任何第三方音频或模型权重，音色与参考音频通过外部 `<base_dir>/voices.json` 配置（示例见 [config/voices.example.json](./config/voices.example.json)），本机路径通过忽略的 `local.mk` 或环境变量覆盖；上方 [Agent Blueprint Prompts](#agent-blueprint-prompts) 提供了可直接交给 Claude Code / Codex / Antigravity 用于从零复刻、跨平台/换 TTS 引擎移植或扩展新 harness 的提示词。
- **音色路线研究与 Colab 离线复刻**：实测表明 4 步 MeanFlow 蒸馏是发空与摩擦声的主因，非蒸馏 `Irodori-TTS-v5-Small`（RF 24 步）配合 2–4 段平稳干声零样本在三轮盲听中胜过 RF LoRA、Speaker Inversion、112 秒长参考与 GPT-SoVITS；用 Colab 标准 T4 离线生成全套 160 条静态池（含 Whisper ASR 自动筛查重抽）约需 11 分钟 / 0.33 CU，本地设为 `RUNTIME_TTS := 0` 即可零 GPU 占用运行。完整实验数据、复刻步骤与避坑清单见 [docs/research/voice-cloning-eval.md](./docs/research/voice-cloning-eval.md) 与 [docs/research/realtime-tts.md](./docs/research/realtime-tts.md)。
