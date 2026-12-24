#!/usr/bin/env python3
"""Pre-generate harness-specific polite Japanese notification clip pool (5-6 variants per scenario).

Native Japanese only (zero jieba/pypinyin). Automatically prefers Irodori-TTS-v5-Small-MF when present.
Writes each batch into an immutable generation directory (cache/generations/<gen_id>/) and swaps
manifest.json atomically only after every clip passes F0 >= 200 Hz, peak >= 0.08, and duration gates.
Voice profiles and user-supplied licensed reference WAVs are loaded from <base_dir>/voices.json.
"""
from __future__ import annotations

import argparse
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


def reusable_clip(entry: dict | None, fingerprint: str) -> Path | None:
    """Return the existing WAV only if it was generated from exactly the same inputs."""
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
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


def prune_old_generations(cache_dir: Path, keep_names: set[str], max_keep: int = KEEP_GENERATIONS) -> None:
    gens_dir = cache_dir / "generations"
    if not gens_dir.is_dir():
        return
    dirs = sorted(
        (d for d in gens_dir.iterdir() if d.is_dir() and not d.is_symlink()),
        key=lambda d: d.name,
        reverse=True,
    )
    retained = 0
    for d in dirs:
        if d.name in keep_names:
            retained += 1
            continue
        if retained < max_keep:
            retained += 1
            continue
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
    gens_root = cache_dir / "generations"
    gens_root.mkdir(parents=True, exist_ok=True)

    gid = gen_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    gen_dir = gens_root / gid
    gen_dir.mkdir(parents=True, exist_ok=False)

    try:
        manifest = build_fn(gen_dir)
        if not manifest:
            raise RuntimeError("Generated manifest is empty")
        manifest_path = cache_dir / "manifest.json"
        tmp_manifest = manifest_path.with_suffix(".tmp")
        tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_manifest, manifest_path)
    except Exception:
        shutil.rmtree(gen_dir, ignore_errors=True)
        raise

    prune_old_generations(cache_dir, keep_names={gid}, max_keep=keep_generations)
    return cache_dir / "manifest.json"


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

    model_id = file_fingerprint(ckpt)
    codec_id = file_fingerprint(codec)

    def _build_all(gen_dir: Path) -> dict[str, dict]:
        manifest: dict[str, dict] = {}
        done = 0
        reused = 0
        for (agent, event), phrases in PHRASE_VARIANTS.items():
            prof = voice_cfg.resolve_voice(agent, requested=args.voice)
            assert prof is not None
            base_seed = args.seed if args.seed is not None else prof.seed

            for v_idx, raw_text in enumerate(phrases):
                entry_key = f"{agent}:{event}#{v_idx}"
                out_wav = gen_dir / f"{agent}__{event}__v{v_idx:02d}.wav"

                default_seed = base_seed + v_idx * 7
                fingerprint = cache_key(
                    model_id=model_id,
                    codec_id=codec_id,
                    voice=prof.name,
                    ref_wav=prof.ref_wav,
                    text=raw_text,
                    style=prof.style,
                    seed=default_seed,
                    duration_scale=prof.duration_scale,
                )
                prev_entry = existing_manifest.get(entry_key)
                if reroll_keys:
                    if entry_key not in reroll_keys:
                        src_wav = reroll_preserved_clip(
                            prev_entry,
                            expected_voice=prof.name,
                            expected_text=raw_text,
                        )
                    else:
                        src_wav = None
                else:
                    src_wav = reusable_clip(prev_entry, fingerprint)

                if src_wav is not None:
                    shutil.copy2(src_wav, out_wav)
                    cloned = dict(prev_entry)
                    cloned["wav"] = str(out_wav)
                    if not cloned.get("fingerprint"):
                        cloned["fingerprint"] = fingerprint
                    manifest[entry_key] = cloned
                    done += 1
                    reused += 1
                    continue

                rt = _get_runtime()
                tmp_wav = out_wav.with_suffix(".tmp.wav")
                passed = False
                start_seed = (
                    reroll_start_seed(default_seed, prev_entry, args.seed_offset)
                    if entry_key in reroll_keys
                    else default_seed
                )

                for attempt in range(4):
                    seed = start_seed + attempt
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
                        os.replace(tmp_wav, out_wav)
                        manifest[entry_key] = {
                            "agent": agent,
                            "event": event,
                            "variant": v_idx,
                            "voice": prof.name,
                            "lang": "ja",
                            "model": model_label,
                            "text": raw_text,
                            "seed": seed,
                            "fingerprint": fingerprint,
                            "duration_scale": prof.duration_scale,
                            "wav": str(out_wav),
                            "duration_s": round(dur, 2),
                            "sample_rate": res.sample_rate,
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
                    print(
                        f"[RETRY] {entry_key} seed={seed} rejected (F0={f0_med:.1f}Hz, dur={dur:.2f}s, peak={peak:.3f})",
                        flush=True,
                    )
                if not passed:
                    raise RuntimeError(f"Failed QA gate for {entry_key} after 4 attempts!")
        if reused:
            print(f"[cache] Reused {reused} verified clips + synthesized {done - reused} new clips", flush=True)
        return manifest

    manifest_path = publish_generation(cache_dir, _build_all)
    print(f"[cache] ALL {total_target} JAPANESE CLIPS GENERATED & VERIFIED -> {manifest_path}", flush=True)


if __name__ == "__main__":
    main()
