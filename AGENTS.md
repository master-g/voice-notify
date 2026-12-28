# voice-notify — Project Context

> Project instructions and common commands for AI coding agents. `CLAUDE.md` imports this file via `@AGENTS.md`.

## Tech Stack

- Native Swift (`AVFoundation`, `CoreAudio`, `Darwin`, `Foundation`, zero SwiftPM dependencies, compiled directly with `swiftc -O`).
- Python 3: `scripts/verify_daemon.py` (regression & dry-run suite) and `scripts/check_sockets.py` (socket permission + ping health check) use stdlib only. `scripts/tts_worker.py` and `scripts/generate_cache.py` run in a user-provided Python venv with `librosa`, `numpy`, `soundfile`, `torch`, `torchaudio`, and `irodori_tts` (zero `jieba`/`pypinyin`), targeting non-distilled `Irodori-TTS-v5-Small` (RF 24-step) for offline static-pool generation and `Irodori-TTS-v5-Small-MF` for low-latency local MPS runtime synthesis, both paired with `Semantic-DACVAE-Japanese-32dim`. `tts_worker.py` alone can instead run an `mlx-audio==0.6.13` model directory (`WORKER_VENV_PY` + `WORKER_MODEL`, e.g., `Irodori-TTS-v5-Small-MF-8bit`); it calls the private `_v5_encode_reference`, so re-verify real synthesis before bumping `mlx-audio`.
- Runtime hosting: macOS dual LaunchAgents rendered from `config/*.plist.template` (`ProcessType=Interactive` for `voice-notifyd`, `ProcessType=Standard` for `tts_worker.py`), in-memory `AVAudioPlayer(data:)` playback, and dual `0600` Unix Domain Sockets (`notify.sock` and `tts.sock`).

## Navigation

- Start with [README.md](./README.md).
- Realtime synthesis work is on hold in favor of pre-generated clips. Read [docs/research/realtime-tts.md](./docs/research/realtime-tts.md) (results, reopen conditions) before extending it, and [docs/research/voice-cloning-eval.md](./docs/research/voice-cloning-eval.md) for the Irodori RF 24-step vs LoRA/GPT-SoVITS evaluation and Colab offline pool generation ledger.
- Swift sources: `src/voice_notifyd.swift` (daemon, CoreAudio route gate, in-memory `AVAudioPlayer` + mid-playback watchdog, priority queue/dedup, runtime TTS client) and `src/voice_notify_hook.swift` (80 ms UDS hook client and Claude/`agy`/Codex event mapping).
- TypeScript agent extensions: `integrations/pi-voice-notify.ts` (Pi in-process UDS extension) and `integrations/omp-voice-notify.ts` (OMP in-process UDS extension). `integrations/claude-voice-summary/` is a Claude Code mod (Haiku summary -> `voice-notify-hook --text`); it mutes the matching settings hooks with `VOICE_NOTIFY_SUMMARY=1`. Keep one synthesis per summary: per-sentence synthesis was rejected in listening tests for audible seams.
- Python scripts: `scripts/tts_worker.py` (runtime Japanese TTS UDS worker), `scripts/generate_cache.py` (immutable generation-directory cache publisher), `scripts/check_sockets.py` (socket type/owner/`0600` + ping health check), `scripts/render_plist.py` (XML-safe `plistlib` template renderer), and `scripts/verify_daemon.py` (full regression suite).
- Deployment & config templates: `config/voices.example.json`, `config/com.local.voice-notify.plist.template`, `config/com.local.voice-notify-tts.plist.template`, and `Makefile` (supports optional gitignored `local.mk` overrides).

## Commands

- Build: `make build` (`build/voice-notifyd` and `build/voice-notify-hook`).
- Test: `make test` (`build` + `python3 scripts/verify_daemon.py`).
- Route check: `make check-route` (prints CoreAudio output/mic gate JSON; pass `REQUIRE_HEADPHONES=1` to check headphones-only mode).
- Pre-generate clip pool: `make cache` (full) or `make cache-incremental` (reuses matching verified clips; requires configured `<base_dir>/voices.json` and model weights).
- Install Pi / OMP extensions: `make install-integrations` (symlinks into `~/.pi/agent/extensions/` and `~/.omp/agent/extensions/`).
- Enable the Claude Code summary mod: `make install-voice-summary` (sends reply text to Claude Haiku; ask first).
- Foreground worker (isolated dev dir): `make worker` (`WORKER_BASE=/tmp/voice-notify-dev` by default).
- LaunchAgent management: `make install-agent` / `make status` / `make restart` / `make stop`. `RUNTIME_TTS := 0` in `local.mk` keeps the runtime TTS worker off (`make disable-tts` stops it now); `REQUIRE_HEADPHONES := 1` restricts playback to headphones/USB audio only (default `0` allows speakers/any idle output).

## Workflows & Invariants

- **Confirmation gates**: Host-mutating commands (`make install-agent`, `make disable-tts`, `make restart`, `make stop`, `make cache`) and remote pushes require explicit user confirmation.
- **Fail-closed microphone gate**: Never trust output-device `in_running` (false-positive on AirPods). Always read `kAudioDevicePropertyDeviceIsRunningSomewhere` on `default_input` under `kAudioObjectPropertyScopeInput`; missing device or CoreAudio error maps to `unknown(OSStatus)` and blocks playback. Only explicit `idle` is allowed.
- **Three-stage route gate + in-RAM playback**: Hook enforces an 80 ms monotonic end-to-end deadline, bounded non-blocking stdin read, `SO_NOSIGPIPE`, and always exits `0`. `voice-notifyd` disables `sim_route` in production (only `--allow-sim-route` enables it and forces `dry_run = true`), checks routing before synthesis, after synthesis, and continuously during `AVAudioPlayer(data:)` playback. By default (`REQUIRE_HEADPHONES=0`), any valid output device is allowed while the microphone is `idle`; when `--require-headphones` (`REQUIRE_HEADPHONES := 1`) is explicitly set, allows only non-speaker Bluetooth (`blue`), wired headphones (`bltn` + `'hdpn'`/`headphone`/`耳机`), or named non-speaker USB audio.
- **Native Japanese & audio QA**: Zero `jieba`/`pypinyin`; strip Irodori v5 `[...]`/`<...>` tags from dynamic fragments; enforce strict request schema validation and managed-path-only cache eviction in `tts_worker.py`; enforce `F0 >= 200 Hz` + `peak >= 0.08` + peak limiting on generation and re-enforce `F0 >= 200 Hz` in `voice-notifyd`. Voice profiles and reference WAV paths live strictly outside the repo in `<base_dir>/voices.json`.
- **Mount-point protection, single-instance lock & UDS perms**: Both sockets enforce `0600`, non-blocking `flock`, refuse to unlink non-sockets, and verify `(st_dev, st_ino)` before exit cleanup. Paths under `/Volumes/<vol>` are verified with `statfs`/`os.path.ismount` before creating directories or writing logs.
- **Antigravity (`agy`) hook contract**: Native `hooks.json` supports 6 events (`SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, `Stop`). `PreToolUse(ask_question)` maps to `needs_input`; `Stop` suppresses subagents (`rootConversationId != conversationId`) and `USER_CANCELED`; `ERROR` and budget exhaustion alert (`error`) even when `fullyIdle == false`, while normal `Stop` is suppressed when `fullyIdle == false`; `--emit-empty-json` always prints `{}` and exits `0`.

## Code Style

- Swift: 4-space indentation, `PascalCase` types, `camelCase` functions/vars, `// MARK: -` sections, `private` helpers, sorted-key JSONL logging (`ISO8601DateFormatter`).
- Python: `from __future__ import annotations`, module docstring, 4-space indentation, `snake_case` functions/vars, `UPPER_SNAKE_CASE` constants, `pathlib.Path` and type annotations.

## Forbidden Files

- Never commit `build/`, `__pycache__/`, `*.pyc`, `.DS_Store`, `local.mk`, `.env.local`, `PROJECT_MEMORY.md`, `memory/`, third-party audio files, model weights, or machine-specific paths.
- Never hand-edit installed host copies (`~/.local/bin/voice-notify*`, `~/Library/LaunchAgents/com.local.voice-notify*.plist`) directly; sync via `make install-agent`.

## Verification & Review Rules

- Any change to `src/`, `scripts/`, `config/`, or `Makefile` must pass `make test` (covering production `sim_route` rejection, 3-state mic fail-closed gate, managed cache eviction, JSONL framing & monotonic timeouts, single-instance `flock`, deterministic queue overflow & dedup rollback, 10 concurrent `agy` `{}` hooks, real `tts_worker` schema & `voices.json` loading, and `ERROR + fullyIdle=false`).
- Use Conventional Commits in English with no AI attribution.

## 项目记忆 (回写约定)

跨会话的持久信息以 [PROJECT_MEMORY.md](./PROJECT_MEMORY.md) 为索引，条目分主题放在 `memory/*.md`，只写代码、Git 和文档推导不出的内容。开工前读 PROJECT_MEMORY.md，再读索引里与任务相关的主题文件；`memory/general.md` 每次都读。

收尾顺序：验证 → 回写记忆 → 提交 → 推送。回写与本次改动进同一个提交；不提交的任务在结束前回写。

回写是提炼，不是记录：

- PROJECT_MEMORY.md 的「上次会话」「下次运行」整节改写成一块（分支、验证命令与实际结果、停在何处；接下来做什么），旧块直接删，历史由 Git 保存。
- 条目写进它所属的主题文件，跨主题的进 `memory/general.md`：确认的决策追加到「已验证的事实」，走不通的路径及原因追加到「失败尝试」；每条一行，写结论、原因和来源或适用范围。能从 `git log`、代码或计划文档 30 秒内推出来的（commit SHA、进度状态、计划内容）不写，只留一行指向证据目录。
- 证据写仓库内路径，临时目录里的先搬进仓库。结论依赖某处代码或文档时，可在条目里加 `〔核对：<路径> 含 "<文本>"〕`，那处变了门禁会提醒。
- 同主题已有条目就改写它，不追加；结论被推翻就删旧条。写不进两行的长期知识搬进 docs/ 后只留一行指针；反复出现或每次会话都要先知道的陷阱，晋升到本文件「工作流与陷阱」后从记忆里删掉。
- 每条从主题文件消失的条目，在「上次会话」里写一行 `移出：<条目开头> → <去向>`。去向是文件路径（可带「节名」）、`并入 <现存条目的开头>` 或 `作废（原因）`；同主题的改写和主题文件之间的移动不用写。
- 结束前核对门槛：PROJECT_MEMORY.md 和每个主题文件各 ≤ 8 KB，合计 ≤ 48 KB，单行 ≤ 300 字符，改写节各一块。超限时先晋升规则，再搬出、合并，最后作废已过期的条目。装了 bootstrap-agents 技能的会话用它的 `scripts/memory.py check PROJECT_MEMORY.md` 校验；条目由人处理，脚本不自动删。

<!-- bootstrap-agents convention v6 -->

- Repo override: `PROJECT_MEMORY.md` and `memory/` are gitignored here because they contain local machine paths and voice-reference details and this repo is public. Update them locally at session end without staging or committing them. Git keeps no history of them, so `memory.py check` cannot detect dropped entries: before removing or merging entries, copy the old files into `plans/` (also gitignored).
