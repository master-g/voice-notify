# voice-notify — Project Context

> Project instructions and common commands for AI coding agents. `CLAUDE.md` imports this file via `@AGENTS.md`.

## Tech Stack

- Native Swift (`AVFoundation`, `CoreAudio`, `Darwin`, `Foundation`, zero SwiftPM dependencies, compiled directly with `swiftc -O`).
- Python 3: `scripts/verify_daemon.py` (regression & dry-run suite) and `scripts/check_sockets.py` (socket permission + ping health check) use stdlib only. `scripts/tts_worker.py` and `scripts/generate_cache.py` run in a user-provided Python venv with `librosa`, `numpy`, `soundfile`, `torch`, `torchaudio`, and `irodori_tts` (zero `jieba`/`pypinyin`), targeting `Irodori-TTS-v5-Small-MF` + `Semantic-DACVAE-Japanese-32dim`. `tts_worker.py` alone can instead run an `mlx-audio==0.6.13` model directory (`WORKER_VENV_PY` + `WORKER_MODEL`); it calls the private `_v5_encode_reference`, so re-verify real synthesis before bumping `mlx-audio`.
- Runtime hosting: macOS dual LaunchAgents rendered from `config/*.plist.template` (`ProcessType=Interactive` for `voice-notifyd`, `ProcessType=Standard` for `tts_worker.py`), in-memory `AVAudioPlayer(data:)` playback, and dual `0600` Unix Domain Sockets (`notify.sock` and `tts.sock`).

## Navigation

- Start with [README.md](./README.md).
- Realtime synthesis work is on hold in favor of pre-generated clips. Read [docs/research/realtime-tts.md](./docs/research/realtime-tts.md) (results, reopen conditions) before extending it.
- Swift sources: `src/voice_notifyd.swift` (daemon, CoreAudio route gate, in-memory `AVAudioPlayer` + mid-playback watchdog, priority queue/dedup, runtime TTS client) and `src/voice_notify_hook.swift` (80 ms UDS hook client and Claude/`agy`/Codex event mapping).
- TypeScript agent extensions: `integrations/pi-voice-notify.ts` (Pi in-process UDS extension) and `integrations/omp-voice-notify.ts` (OMP in-process UDS extension). `integrations/claude-voice-summary/` is a Claude Code mod (Haiku summary -> `voice-notify-hook --text`); it mutes the matching settings hooks with `VOICE_NOTIFY_SUMMARY=1`. Keep one synthesis per summary: per-sentence synthesis was rejected in listening tests for audible seams.
- Python scripts: `scripts/tts_worker.py` (runtime Japanese TTS UDS worker), `scripts/generate_cache.py` (immutable generation-directory cache publisher), `scripts/check_sockets.py` (socket type/owner/`0600` + ping health check), `scripts/render_plist.py` (XML-safe `plistlib` template renderer), and `scripts/verify_daemon.py` (full regression suite).
- Deployment & config templates: `config/voices.example.json`, `config/com.local.voice-notify.plist.template`, `config/com.local.voice-notify-tts.plist.template`, and `Makefile` (supports optional gitignored `local.mk` overrides).

## Commands

- Build: `make build` (`build/voice-notifyd` and `build/voice-notify-hook`).
- Test: `make test` (`build` + `python3 scripts/verify_daemon.py`).
- Route check: `make check-route` (prints CoreAudio headphone/mic gate JSON).
- Pre-generate clip pool: `make cache` (full) or `make cache-incremental` (reuses matching verified clips; requires configured `<base_dir>/voices.json` and model weights).
- Install Pi / OMP extensions: `make install-integrations` (symlinks into `~/.pi/agent/extensions/` and `~/.omp/agent/extensions/`).
- Enable the Claude Code summary mod: `make install-voice-summary` (sends reply text to Claude Haiku; ask first).
- Foreground worker (isolated dev dir): `make worker` (`WORKER_BASE=/tmp/voice-notify-dev` by default).
- LaunchAgent management: `make install-agent` / `make status` / `make restart` / `make stop`. `RUNTIME_TTS := 0` in `local.mk` keeps the runtime TTS worker off; `make disable-tts` stops it now.

## Workflows & Invariants

- **Confirmation gates**: Host-mutating commands (`make install-agent`, `make disable-tts`, `make restart`, `make stop`, `make cache`) and remote pushes require explicit user confirmation.
- **Fail-closed microphone gate**: Never trust output-device `in_running` (false-positive on AirPods). Always read `kAudioDevicePropertyDeviceIsRunningSomewhere` on `default_input` under `kAudioObjectPropertyScopeInput`; missing device or CoreAudio error maps to `unknown(OSStatus)` and blocks playback. Only explicit `idle` is allowed.
- **Three-stage route gate + in-RAM playback**: Hook enforces an 80 ms monotonic end-to-end deadline, bounded non-blocking stdin read, `SO_NOSIGPIPE`, and always exits `0`. `voice-notifyd` disables `sim_route` in production (only `--allow-sim-route` enables it and forces `dry_run = true`), checks routing before synthesis, after synthesis, and continuously during `AVAudioPlayer(data:)` playback. Allows only non-speaker Bluetooth (`blue`), wired headphones (`bltn` + `'hdpn'`/`headphone`/`耳机`), or named non-speaker USB audio.
- **Native Japanese & audio QA**: Zero `jieba`/`pypinyin`; strip Irodori v5 `[...]`/`<...>` tags from dynamic fragments; enforce strict request schema validation and managed-path-only cache eviction in `tts_worker.py`; enforce `F0 >= 200 Hz` + `peak >= 0.08` + peak limiting on generation and re-enforce `F0 >= 200 Hz` in `voice-notifyd`. Voice profiles and reference WAV paths live strictly outside the repo in `<base_dir>/voices.json`.
- **Mount-point protection, single-instance lock & UDS perms**: Both sockets enforce `0600`, non-blocking `flock`, refuse to unlink non-sockets, and verify `(st_dev, st_ino)` before exit cleanup. Paths under `/Volumes/<vol>` are verified with `statfs`/`os.path.ismount` before creating directories or writing logs.
- **Antigravity (`agy`) hook contract**: Native `hooks.json` supports 6 events (`SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, `Stop`). `PreToolUse(ask_question)` maps to `needs_input`; `Stop` suppresses subagents (`rootConversationId != conversationId`) and `USER_CANCELED`; `ERROR` and budget exhaustion alert (`error`) even when `fullyIdle == false`, while normal `Stop` is suppressed when `fullyIdle == false`; `--emit-empty-json` always prints `{}` and exits `0`.

## Code Style

- Swift: 4-space indentation, `PascalCase` types, `camelCase` functions/vars, `// MARK: -` sections, `private` helpers, sorted-key JSONL logging (`ISO8601DateFormatter`).
- Python: `from __future__ import annotations`, module docstring, 4-space indentation, `snake_case` functions/vars, `UPPER_SNAKE_CASE` constants, `pathlib.Path` and type annotations.

## Forbidden Files

- Never commit `build/`, `__pycache__/`, `*.pyc`, `.DS_Store`, `local.mk`, `.env.local`, `PROJECT_MEMORY.md`, third-party audio files, model weights, or machine-specific paths.
- Never hand-edit installed host copies (`~/.local/bin/voice-notify*`, `~/Library/LaunchAgents/com.local.voice-notify*.plist`) directly; sync via `make install-agent`.

## Verification Rules

- Any change to `src/`, `scripts/`, `config/`, or `Makefile` must pass `make test` (covering production `sim_route` rejection, 3-state mic fail-closed gate, managed cache eviction, JSONL framing & monotonic timeouts, single-instance `flock`, deterministic queue overflow & dedup rollback, 10 concurrent `agy` `{}` hooks, real `tts_worker` schema & `voices.json` loading, and `ERROR + fullyIdle=false`).
- Use Conventional Commits in English with no AI attribution.
