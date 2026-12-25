#!/usr/bin/env python3
"""Pre-generate harness-specific polite Japanese notification clip pool (5-6 variants per scenario).

Native Japanese only (zero jieba/pypinyin). Automatically prefers Irodori-TTS-v5-Small-MF when present.
Writes each batch into an immutable generation directory (cache/generations/<gen_id>/) and swaps
manifest.json atomically only after every clip passes F0 >= 200 Hz, peak >= 0.08, and duration gates.
Voice profiles and user-supplied licensed reference WAVs are loaded from <base_dir>/voices.json.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable

os.environ.setdefault("HF_HUB_OFFLINE", "1")

from tts_worker import (
    MIN_F0_HZ,
    MIN_PEAK,
    PHRASE_VARIANTS,
    VoiceConfig,
    VoiceProfile,
    cache_key,
    default_base_dir,
    default_codec_path,
    ensure_volume_mounted,
    file_fingerprint,
    load_voice_config,
    measure_f0_and_normalize,
    resolve_model_path,
)

KEEP_GENERATIONS = 2


def reusable_clip(
    entry: dict | None,
    fingerprint: str,
    *,
    expected_actual_fp: str | None = None,
) -> Path | None:
    """Return the existing WAV only if it was generated from exactly the same inputs."""
    if not isinstance(entry, dict):
        return None
    entry_fp = entry.get("fingerprint")
    valid_fps = {fingerprint}
    if expected_actual_fp is not None:
        valid_fps.add(expected_actual_fp)
    if entry_fp not in valid_fps:
        return None
    if float(entry.get("f0_med_hz", 0.0)) < MIN_F0_HZ:
        return None
    src = Path(str(entry.get("wav") or ""))
    return src if src.is_file() else None


def parse_reroll_keys(raw_values: list[str] | None, valid_keys: set[str]) -> set[str]:
    """Parse comma-separated or repeated --reroll keys and reject unknown entries loudly."""
    keys: set[str] = set()
    for raw in raw_values or []:
        for part in str(raw).split(","):
            k = part.strip()
            if k:
                keys.add(k)
    unknown = sorted(keys - valid_keys)
    if unknown:
        raise ValueError(f"Unknown --reroll key(s): {', '.join(unknown)}")
    return keys


def reroll_preserved_clip(
    entry: dict | None,
    *,
    expected_voice: str,
    expected_text: str,
) -> Path | None:
    """Return an existing verified WAV to preserve untouched during targeted --reroll runs."""
    if not isinstance(entry, dict):
        return None
    if entry.get("voice") != expected_voice or entry.get("text") != expected_text:
        return None
    if float(entry.get("f0_med_hz", 0.0)) < MIN_F0_HZ:
        return None
    src = Path(str(entry.get("wav") or ""))
    return src if src.is_file() else None


def reroll_start_seed(default_seed: int, existing_entry: dict | None, seed_offset: int) -> int:
    """Choose a fresh non-repeating starting seed for a rerolled entry."""
    if seed_offset <= 0:
        raise ValueError(f"--seed-offset must be >= 1, got {seed_offset}")
    if isinstance(existing_entry, dict):
        prev = existing_entry.get("seed")
        if isinstance(prev, int) and not isinstance(prev, bool):
            return prev + seed_offset
    return default_seed + seed_offset


def _manifest_generation_names(manifest_path: Path, cache_dir: Path) -> set[str]:
    gens_dir = (cache_dir / "generations").resolve()
    refs: set[str] = set()
    if not manifest_path.is_file() or manifest_path.name.endswith(".tmp"):
        return refs
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return refs
    if not isinstance(data, dict):
        return refs
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        wav_str = entry.get("wav")
        if not isinstance(wav_str, str) or not wav_str:
            continue
        try:
            wav_parent = Path(wav_str).resolve().parent
            if wav_parent.parent == gens_dir:
                refs.add(wav_parent.name)
        except OSError:
            continue
    return refs


def referenced_generation_names(cache_dir: Path) -> set[str]:
    """Return generation directory names referenced by manifest.json and any manifest*.json backups."""
    refs: set[str] = set()
    if not cache_dir.is_dir():
        return refs
    for mpath in cache_dir.glob("manifest*.json"):
        refs.update(_manifest_generation_names(mpath, cache_dir))
    return refs


def prune_old_generations(
    cache_dir: Path,
    keep_names: set[str],
    max_keep: int = KEEP_GENERATIONS,
    *,
    prev_active: set[str] | None = None,
) -> None:
    gens_dir = cache_dir / "generations"
    if not gens_dir.is_dir():
        return
    dirs = sorted(
        (d for d in gens_dir.iterdir() if d.is_dir() and not d.is_symlink()),
        key=lambda d: d.name,
        reverse=True,
    )
    existing_names = {d.name for d in dirs}
    pinned = keep_names & existing_names
    if prev_active is None:
        extra_keep = max(0, max_keep - len(pinned))
        unpinned = [d for d in dirs if d.name not in pinned]
    else:
        active_in_pinned = len(prev_active & pinned) + (1 if (pinned - prev_active) else 0)
        extra_keep = max(0, max_keep - active_in_pinned)
        unpinned_prev = [d for d in dirs if d.name not in pinned and d.name in prev_active]
        unpinned_rest = [d for d in dirs if d.name not in pinned and d.name not in prev_active]
        unpinned = unpinned_prev + unpinned_rest

    for d in unpinned[extra_keep:]:
        shutil.rmtree(d, ignore_errors=True)


def publish_generation(
    cache_dir: Path,
    build_fn: Callable[[Path], dict[str, dict]],
    *,
    gen_id: str | None = None,
    keep_generations: int = KEEP_GENERATIONS,
) -> Path:
    """Build a complete immutable generation under cache/generations/<gen_id>/ and atomically swap manifest.json.

    If build_fn raises partway through, the failed staging directory is removed and the live
    manifest.json + previous generation remain completely untouched.
    """
    ensure_volume_mounted(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".generate-cache.lock"
    lock_fd = os.open(
        str(lock_path),
        os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
        0o600,
    )
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another generate_cache process holds lock: {lock_path}") from exc

        gens_root = cache_dir / "generations"
        gens_root.mkdir(parents=True, exist_ok=True)

        gid = gen_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        gen_dir = gens_root / gid
        gen_dir.mkdir(parents=True, exist_ok=False)

        manifest_path = cache_dir / "manifest.json"
        tmp_manifest = cache_dir / f"manifest.{os.getpid()}.tmp"
        prev_manifest_refs = _manifest_generation_names(manifest_path, cache_dir)

        try:
            manifest = build_fn(gen_dir)
            if not manifest:
                raise RuntimeError("Generated manifest is empty")
            tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_manifest, manifest_path)
        except Exception:
            tmp_manifest.unlink(missing_ok=True)
            shutil.rmtree(gen_dir, ignore_errors=True)
            raise

        post_refs = referenced_generation_names(cache_dir) | {gid}
        prune_old_generations(
            cache_dir,
            keep_names=post_refs,
            max_keep=keep_generations,
            prev_active=prev_manifest_refs,
        )
        return manifest_path
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def build_generation_manifest(
    gen_dir: Path,
    *,
    voice_cfg: VoiceConfig,
    model_id: str,
    codec_id: str,
    model_label: str,
    synthesize_clip_fn: Callable[[str, VoiceProfile, int, Path], tuple[float, float, int, float]],
    voice_override: str | None = None,
    seed_override: int | None = None,
    existing_manifest: dict[str, dict] | None = None,
    reuse_existing: bool = False,
    reroll_keys: set[str] | None = None,
    seed_offset: int = 37,
    allow_mixed_pool: bool = False,
    phrases_map: dict[tuple[str, str], list[str]] | None = None,
) -> dict[str, dict]:
    """Populate a staging generation directory and return its manifest dict (stdlib-safe for unit tests)."""
    active_phrases = phrases_map if phrases_map is not None else PHRASE_VARIANTS
    prev_manifest = existing_manifest or {}
    active_reroll = reroll_keys or set()
    total_target = sum(len(vs) for vs in active_phrases.values())

    manifest: dict[str, dict] = {}
    done = 0
    reused = 0
    for (agent, event), phrases in active_phrases.items():
        prof = voice_cfg.resolve_voice(agent, requested=voice_override)
        assert prof is not None
        base_seed = seed_override if seed_override is not None else prof.seed

        for v_idx, raw_text in enumerate(phrases):
            entry_key = f"{agent}:{event}#{v_idx}"
            out_wav = gen_dir / f"{agent}__{event}__v{v_idx:02d}.wav"

            default_seed = base_seed + v_idx * 7
            base_fp = cache_key(
                model_id=model_id,
                codec_id=codec_id,
                voice=prof.name,
                ref_wav=prof.ref_wav,
                text=raw_text,
                style=prof.style,
                seed=default_seed,
                duration_scale=prof.duration_scale,
            )
            prev_entry = prev_manifest.get(entry_key)
            if active_reroll:
                if entry_key not in active_reroll:
                    if not allow_mixed_pool and isinstance(prev_entry, dict):
                        prev_model = prev_entry.get("model")
                        if isinstance(prev_model, str) and prev_model and prev_model != model_label:
                            raise RuntimeError(
                                f"Refusing to mix models during --reroll for {entry_key}: "
                                f"existing manifest uses {prev_model!r} but current model is {model_label!r} "
                                f"(pass --allow-mixed-pool to override)"
                            )
                    src_wav = reroll_preserved_clip(
                        prev_entry,
                        expected_voice=prof.name,
                        expected_text=raw_text,
                    )
                else:
                    src_wav = None
            elif reuse_existing:
                expected_actual_fp: str | None = None
                if isinstance(prev_entry, dict):
                    prev_seed = prev_entry.get("seed")
                    if isinstance(prev_seed, int) and not isinstance(prev_seed, bool):
                        expected_actual_fp = cache_key(
                            model_id=model_id,
                            codec_id=codec_id,
                            voice=prof.name,
                            ref_wav=prof.ref_wav,
                            text=raw_text,
                            style=prof.style,
                            seed=prev_seed,
                            duration_scale=prof.duration_scale,
                        )
                src_wav = reusable_clip(prev_entry, base_fp, expected_actual_fp=expected_actual_fp)
            else:
                src_wav = None

            if src_wav is not None:
                shutil.copy2(src_wav, out_wav)
                cloned = dict(prev_entry)
                cloned["wav"] = str(out_wav)
                manifest[entry_key] = cloned
                done += 1
                reused += 1
                continue

            tmp_wav = out_wav.with_suffix(".tmp.wav")
            passed = False
            start_seed = (
                reroll_start_seed(default_seed, prev_entry, seed_offset)
                if entry_key in active_reroll
                else default_seed
            )

            for attempt in range(4):
                seed = start_seed + attempt
                dur, f0_med, sample_rate, peak = synthesize_clip_fn(raw_text, prof, seed, tmp_wav)
                if peak >= MIN_PEAK and f0_med >= MIN_F0_HZ and 0.4 <= dur <= 12.0:
                    os.replace(tmp_wav, out_wav)
                    actual_fp = cache_key(
                        model_id=model_id,
                        codec_id=codec_id,
                        voice=prof.name,
                        ref_wav=prof.ref_wav,
                        text=raw_text,
                        style=prof.style,
                        seed=seed,
                        duration_scale=prof.duration_scale,
                    )
                    manifest[entry_key] = {
                        "agent": agent,
                        "event": event,
                        "variant": v_idx,
                        "voice": prof.name,
                        "lang": "ja",
                        "model": model_label,
                        "text": raw_text,
                        "seed": seed,
                        "fingerprint": actual_fp,
                        "config_fingerprint": base_fp,
                        "duration_scale": prof.duration_scale,
                        "wav": str(out_wav),
                        "duration_s": round(dur, 2),
                        "sample_rate": sample_rate,
                        "f0_med_hz": round(f0_med, 1),
                        "peak": round(peak, 3),
                    }
                    done += 1
                    print(
                        f"[OK {done:3d}/{total_target}] {entry_key} ({prof.name}) | {dur:.2f}s | F0={f0_med:.1f}Hz | peak={peak:.3f} | {raw_text}",
                        flush=True,
                    )
                    passed = True
                    break
                tmp_wav.unlink(missing_ok=True)
                print(
                    f"[RETRY] {entry_key} seed={seed} rejected (F0={f0_med:.1f}Hz, dur={dur:.2f}s, peak={peak:.3f})",
                    flush=True,
                )
            if not passed:
                raise RuntimeError(f"Failed QA gate for {entry_key} after 4 attempts!")
    if reused:
        print(f"[cache] Reused {reused} verified clips + synthesized {done - reused} new clips", flush=True)
    return manifest


def main() -> None:
    import librosa
    import numpy as np
    import soundfile as sf
    import torch
    import torchaudio

    def _sf_load(path, *args, **kwargs):
        data, sr = sf.read(str(path), dtype="float32", always_2d=True)
        return torch.from_numpy(data.T.copy()), sr

    torchaudio.load = _sf_load

    from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey, SamplingRequest

    p = argparse.ArgumentParser(description="Pre-generate multi-variant Japanese clips for voice-notifyd")
    p.add_argument("--base-dir", type=Path, default=None)
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--voices-config", type=Path, default=None)
    p.add_argument("--model", default="auto")
    p.add_argument("--codec", default=None)
    p.add_argument("--voice", default=None, help="Optional voice profile override defined in voices.json")
    p.add_argument("--seed", type=int, default=None, help="Optional global base seed override (defaults to profile seed)")
    p.add_argument(
        "--reuse-existing",
        action="store_true",
        help="Reuse matching verified WAVs from existing manifest.json into the new immutable generation directory",
    )
    p.add_argument(
        "--reroll",
        action="append",
        default=[],
        help="Re-synthesize only the specified key(s) (comma-separated or repeated agent:event#variant) with a new seed, preserving all other clips from manifest.json",
    )
    p.add_argument(
        "--seed-offset",
        type=int,
        default=37,
        help="Positive seed increment applied to --reroll targets (default: 37)",
    )
    p.add_argument(
        "--allow-mixed-pool",
        action="store_true",
        help="Allow --reroll to preserve clips generated by a different model label without failing",
    )
    args = p.parse_args()

    valid_keys = {
        f"{agent}:{event}#{v_idx}"
        for (agent, event), phrases in PHRASE_VARIANTS.items()
        for v_idx in range(len(phrases))
    }
    reroll_keys = parse_reroll_keys(args.reroll, valid_keys)
    if reroll_keys and args.seed_offset <= 0:
        raise ValueError(f"--seed-offset must be >= 1, got {args.seed_offset}")

    base_dir = args.base_dir or default_base_dir()
    cache_dir = args.cache_dir or (base_dir / "cache")
    ensure_volume_mounted(cache_dir)

    voice_cfg = load_voice_config(base_dir, explicit_path=args.voices_config)
    for (agent, _event) in PHRASE_VARIANTS:
        prof = voice_cfg.resolve_voice(agent, requested=args.voice)
        if prof is None:
            raise ValueError(f"Unknown voice profile: {args.voice!r}")
        if not prof.ref_wav or not os.path.isfile(prof.ref_wav):
            raise FileNotFoundError(
                f"Reference WAV missing for voice '{prof.name}': {prof.ref_wav!r}. "
                f"Create {base_dir / 'voices.json'} from config/voices.example.json with your own licensed reference audio."
            )

    ckpt = resolve_model_path(args.model, base_dir=base_dir)
    codec = args.codec or default_codec_path(base_dir)
    model_label = Path(ckpt).parent.name + "/" + Path(ckpt).name

    existing_manifest: dict[str, dict] = {}
    if args.reuse_existing or reroll_keys:
        mpath = cache_dir / "manifest.json"
        if mpath.is_file():
            try:
                loaded = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_manifest = loaded
            except Exception:
                existing_manifest = {}
        if reroll_keys and not existing_manifest:
            raise FileNotFoundError(
                f"--reroll requires an existing manifest.json under {cache_dir}; run full `make cache` first."
            )

    total_target = sum(len(vs) for vs in PHRASE_VARIANTS.values())
    rt_holder: list = []

    def _get_runtime():
        if not rt_holder:
            t0 = time.perf_counter()
            print(f"[cache] Loading {model_label} on MPS (fp32)...", flush=True)
            rt_obj = InferenceRuntime.from_key(
                RuntimeKey(
                    checkpoint=ckpt,
                    codec_repo=codec,
                    model_device="mps",
                    codec_device="mps",
                    model_precision="fp32",
                    codec_precision="fp32",
                )
            )
            print(f"[cache] Loaded in {time.perf_counter() - t0:.2f}s (is_meanflow={rt_obj.is_meanflow})", flush=True)
            rt_holder.append(rt_obj)
        return rt_holder[0]

    def _synthesize_clip(raw_text: str, prof: VoiceProfile, seed: int, tmp_wav: Path) -> tuple[float, float, int, float]:
        rt = _get_runtime()
        res = rt.synthesize(
            SamplingRequest(
                text=raw_text,
                ref_wav=prof.ref_wav,
                style_caption=prof.style,
                duration_scale=prof.duration_scale,
                seed=seed,
            )
        )
        arr = res.audio.detach().cpu().float().numpy()
        if arr.ndim == 2:
            arr = arr.T
        f0_med, safe_arr, peak = measure_f0_and_normalize(arr, res.sample_rate, librosa, np)
        dur = safe_arr.shape[0] / res.sample_rate
        if peak >= MIN_PEAK and f0_med >= MIN_F0_HZ and 0.4 <= dur <= 12.0:
            sf.write(str(tmp_wav), safe_arr, res.sample_rate)
        return dur, f0_med, res.sample_rate, peak

    model_id = file_fingerprint(ckpt)
    codec_id = file_fingerprint(codec)

    def _build_all(gen_dir: Path) -> dict[str, dict]:
        return build_generation_manifest(
            gen_dir,
            voice_cfg=voice_cfg,
            model_id=model_id,
            codec_id=codec_id,
            model_label=model_label,
            synthesize_clip_fn=_synthesize_clip,
            voice_override=args.voice,
            seed_override=args.seed,
            existing_manifest=existing_manifest,
            reuse_existing=args.reuse_existing,
            reroll_keys=reroll_keys,
            seed_offset=args.seed_offset,
            allow_mixed_pool=args.allow_mixed_pool,
        )

    manifest_path = publish_generation(cache_dir, _build_all)
    print(f"[cache] ALL {total_target} JAPANESE CLIPS GENERATED & VERIFIED -> {manifest_path}", flush=True)


if __name__ == "__main__":
    main()
