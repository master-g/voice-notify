# Windows + Rust Spike Prototypes (Throwaway)

These four throwaway Rust prototypes produced the measurements recorded in [windows-rust-plan.md](../windows-rust-plan.md). They are kept solely for reproducibility and are not production code.

## Contents

- `crates/audio-probe`: inspects live and historical WASAPI endpoints (`FormFactor`, `EnumeratorName`, `IKsJackDescription`) and benchmarks three microphone busy-detection strategies without opening capture streams.
- `crates/playback-probe`: compares direct WASAPI shared-mode rendering (`IMMDevice` binding + MMCSS `Pro Audio` + `IMMNotificationClient`) against `cpal 0.17.3` using silent PCM frames under idle and full-CPU-core load.
- `crates/ipc-probe`: serves both Named Pipe (Owner-only SDDL + `PIPE_REJECT_REMOTE_CLIENTS` + `FILE_FLAG_FIRST_PIPE_INSTANCE`) and Windows `AF_UNIX` (NTFS Owner DACL) for interop and crash-recovery checks.
- `crates/hook-spike`: minimal release hook binary comparing `PeekNamedPipe` against a background reader thread across normal, hanging-stdin, and 10-way concurrent invocations.
- `run_ipc_and_hook_bench.py`: drives Spike 3 and Spike 4 across Rust, Python 3.11 stdlib, and Node.js.
- `verify_pipe_sddl.py`: reads back the actual kernel DACL SDDL from a live Named Pipe via Win32 `GetSecurityInfo`.
- `results/`: redacted measurement outputs captured on Windows 10.0.26300 (12 logical cores).

## Known limits

Read these before you reuse a number or copy code from a prototype:

- The test machine had no active microphone and no headphones. `audio-probe` never observed a busy microphone, and it ignores some session and registry read errors.
- `playback-probe` stops on a signal from its own thread, not on a real device change. It measures the direct WASAPI and `cpal` stop latencies between different points, so do not compute a ratio from them. It renders silence only.
- `hook-spike` and `ipc-probe` use blocking pipe I/O. A server that accepts a connection and never replies blocks the hook forever.
- The pipe DACL was read back under the built-in Administrator account (`LA`). That output is not saved in `results/`.
- `Cargo.lock` is ignored, so a rebuild can resolve newer dependency versions.

The Phase 0 section of [the plan](../windows-rust-plan.md) lists the experiments that close these gaps.

## Reproduce on Windows

```powershell
cargo build --release --workspace
.\target\release\audio-probe.exe
python .\run_ipc_and_hook_bench.py
python .\verify_pipe_sddl.py
.\target\release\playback-probe.exe
```
