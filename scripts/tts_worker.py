#!/usr/bin/env python3
"""Runtime Japanese Irodori-TTS v5 UDS worker with content-addressed cache, idle unload, and audio QA gates.

Strict contract:
- Native Japanese only (no pinyin/G2P preprocessing).
- Dedicated 0600 Unix Domain Socket (<base_dir>/tts.sock) protected by single-instance flock & inode ownership.
- Hard F0 >= 200 Hz vocal pitch gate + peak normalization/clipping guard + duration sanity check.
- Strict request schema validation + inline v5 tag injection defense (strips [...] and <...>).
- Atomic WAV cache writes + managed-path-only bounded LRU cache eviction & startup reconciliation.
- Backend follows the model path: a checkpoint file runs on PyTorch/MPS, an mlx-audio model directory runs on MLX.
- Voice profiles & reference audio paths are loaded from external <base_dir>/voices.json (no bundled third-party audio).
"""
from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import dataclass
import fcntl
import gc
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import random
import re
import select
import signal
import socket
import stat
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

os.environ.setdefault("HF_HUB_OFFLINE", "1")

MIN_F0_HZ = 200.0
MIN_PEAK = 0.08
MAX_TEXT_CHARS = 120
MAX_CACHE_ITEMS = 250
MAX_REQ_BYTES = 16_384
MAX_CONCURRENT_CONNS = 16
MAX_PENDING_SYNTH = 4
MAX_VARIANT_KEYS = 64
INDEX_FLUSH_EVERY_HITS = 5
SOCK_PROBE_INTERVAL_SEC = 2.0
SOCK_PROBE_MAX_FAILURES = 3
REQ_DEADLINE_SEC = 40.0
CACHE_KEY_RE = re.compile(r"^[0-9a-f]{24}$")
SYNTH_MODULES = ("librosa", "numpy", "soundfile", "torch", "torchaudio", "irodori_tts")
MLX_SYNTH_MODULES = ("librosa", "numpy", "soundfile", "mlx_audio")
# Unbounded, MLX's buffer cache keeps 3+ GB resident between clips.
MLX_CACHE_LIMIT_BYTES = 256 * 1024 * 1024
ALLOWED_OPS = {"ping", "unload", "synthesize"}
BANNED_STYLE_RE = re.compile(r"\b(?:whisper\w*|quiet\w*|soft\w*|male\w*|gentl\w*)\b", re.IGNORECASE)

DEFAULT_STYLE_CAPTION = "Clear, natural, fluent, polite young female announcer tone."
ALT_STYLE_CAPTION = "Bright, polite, cheerful young female announcer tone."


def default_base_dir() -> Path:
    env_dir = os.environ.get("VOICE_NOTIFY_BASE_DIR", "").strip()
    if env_dir:
        return Path(os.path.expanduser(env_dir))
    cfg_file = Path.home() / ".config" / "voice-notify" / "base_dir"
    try:
        if cfg_file.is_file():
            first_line = cfg_file.read_text(encoding="utf-8").splitlines()
            if first_line and first_line[0].strip():
                return Path(os.path.expanduser(first_line[0].strip()))
    except OSError:
        pass
    return Path.home() / "Library" / "Application Support" / "voice-notify"


def default_model_candidates(base_dir: Path | None = None) -> list[str]:
    env_model = os.environ.get("VOICE_NOTIFY_MODEL", "").strip()
    cands: list[str] = []
    if env_model:
        cands.append(os.path.expanduser(env_model))
    root = base_dir or default_base_dir()
    cands.extend(
        [
            str(root / "models" / "Irodori-TTS-v5-Small-MF" / "model.safetensors"),
            str(root / "models" / "Irodori-TTS-v5-Small" / "model.safetensors"),
        ]
    )
    return cands


def default_codec_path(base_dir: Path | None = None) -> str:
    env_codec = os.environ.get("VOICE_NOTIFY_CODEC", "").strip()
    if env_codec:
        return os.path.expanduser(env_codec)
    root = base_dir or default_base_dir()
    return str(root / "models" / "Semantic-DACVAE-Japanese-32dim" / "weights.pth")


def is_mlx_model_dir(path_str: str) -> bool:
    return bool(path_str) and not path_str.endswith((".safetensors", ".pth", ".pt")) and os.path.isdir(path_str)


def resolve_model_path(requested: str, base_dir: Path | None = None) -> str:
    if requested and requested != "auto":
        return os.path.expanduser(requested)
    cands = default_model_candidates(base_dir)
    for cand in cands:
        if os.path.isfile(cand) or (
            os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "model.safetensors"))
        ):
            return cand
    return cands[0]


@dataclass(frozen=True)
class VoiceProfile:
    name: str
    ref_wav: str
    style: str
    duration_scale: float
    seed: int


@dataclass(frozen=True)
class VoiceConfig:
    default_voice: str
    voice_by_agent: dict[str, str]
    voices: dict[str, VoiceProfile]

    def resolve_voice(self, agent: str, requested: str | None = None) -> VoiceProfile | None:
        if requested:
            return self.voices.get(requested)
        vname = self.voice_by_agent.get(agent.lower(), self.default_voice)
        return self.voices.get(vname) or self.voices.get(self.default_voice)


def builtin_voice_config() -> VoiceConfig:
    """Neutral built-in voice slots. Supply real licensed ref_wav paths via <base_dir>/voices.json."""
    voices = {
        "default": VoiceProfile(
            name="default",
            ref_wav=os.path.expanduser(os.environ.get("VOICE_NOTIFY_REF_WAV", "").strip()),
            style=DEFAULT_STYLE_CAPTION,
            duration_scale=1.10,
            seed=101,
        ),
        "alt": VoiceProfile(
            name="alt",
            ref_wav=os.path.expanduser(os.environ.get("VOICE_NOTIFY_ALT_REF_WAV", "").strip()),
            style=ALT_STYLE_CAPTION,
            duration_scale=1.0,
            seed=42,
        ),
    }
    return VoiceConfig(
        default_voice="default",
        voice_by_agent={
            "claude": "default",
            "agy": "default",
            "codex": "default",
            "pi": "default",
            "omp": "default",
            "herdr": "default",
        },
        voices=voices,
    )


def load_voice_config(base_dir: Path, explicit_path: Path | None = None) -> VoiceConfig:
    env_cfg = os.environ.get("VOICE_NOTIFY_VOICES_CONFIG", "").strip()
    is_explicit = explicit_path is not None or bool(env_cfg)
    cfg_path = explicit_path or (Path(os.path.expanduser(env_cfg)) if env_cfg else (base_dir / "voices.json"))
    if not cfg_path.is_file():
        if is_explicit:
            raise FileNotFoundError(f"Explicit voices config not found: {cfg_path}")
        return builtin_voice_config()

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("voices"), dict) or not raw["voices"]:
        raise ValueError(f"Invalid voices config (expected non-empty 'voices' object): {cfg_path}")

    cfg_dir = cfg_path.resolve().parent
    voices: dict[str, VoiceProfile] = {}
    for name, spec in raw["voices"].items():
        if not isinstance(name, str) or not name.strip() or not isinstance(spec, dict):
            raise ValueError(f"Invalid voice entry {name!r} in {cfg_path}")

        raw_ref = spec.get("ref_wav", "")
        if not isinstance(raw_ref, str):
            raise ValueError(f"Invalid ref_wav type for voice {name!r} in {cfg_path}")
        ref_str = raw_ref.strip()
        if ref_str:
            expanded = Path(os.path.expanduser(ref_str))
            ref_wav = str(expanded if expanded.is_absolute() else (cfg_dir / expanded).resolve())
        else:
            ref_wav = ""

        raw_style = spec.get("style")
        if raw_style is None:
            style = DEFAULT_STYLE_CAPTION
        elif isinstance(raw_style, str) and raw_style.strip():
            style = raw_style.strip()
        else:
            raise ValueError(f"Invalid style for voice {name!r} in {cfg_path}")
        if BANNED_STYLE_RE.search(style):
            raise ValueError(f"Disallowed style token in voice {name!r} of {cfg_path}")

        ds_raw = spec.get("duration_scale", 1.0)
        if isinstance(ds_raw, bool) or not isinstance(ds_raw, (int, float)) or not math.isfinite(float(ds_raw)):
            raise ValueError(f"Invalid duration_scale for voice {name!r} in {cfg_path}")
        ds = float(ds_raw)
        if not (0.5 <= ds <= 2.0):
            raise ValueError(f"duration_scale out of range [0.5, 2.0] for voice {name!r} in {cfg_path}")

        seed_raw = spec.get("seed", 101)
        if isinstance(seed_raw, bool) or not isinstance(seed_raw, int) or not (0 <= seed_raw <= 2_147_483_647):
            raise ValueError(f"Invalid seed for voice {name!r} in {cfg_path}")
        voices[name] = VoiceProfile(name=name, ref_wav=ref_wav, style=style, duration_scale=ds, seed=seed_raw)

    raw_default = raw.get("default_voice")
    if raw_default is None:
        default_voice = next(iter(voices.keys()))
    elif isinstance(raw_default, str) and raw_default in voices:
        default_voice = raw_default
    else:
        raise ValueError(f"default_voice {raw_default!r} not found in voices of {cfg_path}")

    raw_map = raw.get("voice_by_agent")
    if raw_map is None:
        raw_map = {}
    elif not isinstance(raw_map, dict):
        raise ValueError(f"voice_by_agent must be a dict in {cfg_path}")
    voice_by_agent: dict[str, str] = {}
    for agent_name, vname in raw_map.items():
        if not isinstance(agent_name, str) or not isinstance(vname, str) or vname not in voices:
            raise ValueError(f"Invalid voice_by_agent mapping {agent_name!r} -> {vname!r} in {cfg_path}")
        voice_by_agent[agent_name.lower()] = vname

    return VoiceConfig(default_voice=default_voice, voice_by_agent=voice_by_agent, voices=voices)


HARNESS_LABEL_JA = {
    "claude": "クロード",
    "agy": "アンティグラビティ",
    "codex": "コデックス",
    "pi": "パイ",
    "omp": "オーエムピー",
    "herdr": "ハーダー",
}

# Harness-specific polite Japanese variations (5-6 per scenario, plain polite です/ます, no exclamation marks).
PHRASE_VARIANTS: dict[tuple[str, str], list[str]] = {
    # Claude Code (クロード)
    ("claude", "stop"): [
        "クロードのタスクが完了しました。",
        "クロードの作業が終わりましたよ。",
        "クロードの処理が完了しました。ご確認ください。",
        "クロードからの応答がまとまりました。",
        "クロードの作業がひと区切りつきました。",
        "クロードのタスク、完了しています。",
    ],
    ("claude", "permission_prompt"): [
        "クロードが許可の確認をお待ちしています。",
        "クロードが承認を求めています。ご確認ください。",
        "クロードから権限の許可リクエストが届いています。",
        "クロードの実行許可が必要です。",
        "クロードが操作の承認をお待ちしていますよ。",
        "クロードの権限確認をお願いします。",
    ],
    ("claude", "needs_input"): [
        "クロードがご入力をお待ちしています。",
        "クロードがご判断をお待ちしています。",
        "クロードから確認をお願いしたい事項があります。",
        "クロードが次のご指示をお待ちしていますよ。",
        "クロードへのご回答をお願いします。",
        "クロードがあなたの対応をお待ちしています。",
    ],
    ("claude", "error"): [
        "クロードでエラーが発生しました。ご確認ください。",
        "クロードの処理中に問題が起きました。",
        "クロードが途中で停止してしまいました。",
        "クロードで不具合が発生しています。ご確認をお願いします。",
        "クロードの処理がうまく進みませんでした。",
        "クロードからエラーの報告が届いています。",
    ],
    ("claude", "notification"): [
        "クロードから新しい通知があります。",
        "クロードからのお知らせが届いています。",
        "クロードに新しい動きがありましたよ。",
        "クロードからの連絡をご確認ください。",
        "クロードからメッセージが届いています。",
        "クロードに更新があります。",
    ],
    ("claude", "auth_success"): [
        "クロードの認証が完了しました。",
        "クロードのログインが確認できました。",
        "クロードの認証が正常に終わりましたよ。",
        "クロードの接続準備が整いました。",
        "クロードの認証手続きが完了しています。",
    ],
    # Antigravity (アンティグラビティ)
    ("agy", "stop"): [
        "アンティグラビティのタスクが完了しました。",
        "アンティグラビティの作業が終わりましたよ。",
        "アンティグラビティの処理が完了しました。ご確認ください。",
        "アンティグラビティからの回答がまとまりました。",
        "アンティグラビティの作業がひと区切りつきました。",
        "アンティグラビティのタスク、完了しています。",
    ],
    ("agy", "permission_prompt"): [
        "アンティグラビティが許可の確認をお待ちしています。",
        "アンティグラビティが承認を求めています。ご確認ください。",
        "アンティグラビティから権限の許可リクエストが届いています。",
        "アンティグラビティの実行許可が必要です。",
        "アンティグラビティが操作の承認をお待ちしていますよ。",
        "アンティグラビティの権限確認をお願いします。",
    ],
    ("agy", "needs_input"): [
        "アンティグラビティがご入力をお待ちしています。",
        "アンティグラビティから確認をお願いしたい事項があります。",
        "アンティグラビティがご判断をお待ちしています。",
        "アンティグラビティが次のご指示をお待ちしていますよ。",
        "アンティグラビティへのご回答をお願いします。",
        "アンティグラビティがあなたの対応をお待ちしています。",
    ],
    ("agy", "error"): [
        "アンティグラビティでエラーが発生しました。ご確認ください。",
        "アンティグラビティの処理中に問題が起きました。",
        "アンティグラビティが途中で停止してしまいました。",
        "アンティグラビティで不具合が発生しています。ご確認をお願いします。",
        "アンティグラビティの処理がうまく進みませんでした。",
        "アンティグラビティからエラーの報告が届いています。",
    ],
    ("agy", "notification"): [
        "アンティグラビティから新しい通知があります。",
        "アンティグラビティからのお知らせが届いています。",
        "アンティグラビティに新しい動きがありましたよ。",
        "アンティグラビティからの連絡をご確認ください。",
        "アンティグラビティからメッセージが届いています。",
        "アンティグラビティに更新があります。",
    ],
    # Codex (コデックス)
    ("codex", "stop"): [
        "コデックスのタスクが完了しました。",
        "コデックスの作業が終わりましたよ。",
        "コデックスの処理が完了しました。ご確認ください。",
        "コデックスの実行がまとまりました。",
        "コデックスの作業がひと区切りつきました。",
        "コデックスのタスク、完了しています。",
    ],
    ("codex", "permission_prompt"): [
        "コデックスが許可の確認をお待ちしています。",
        "コデックスが承認を求めています。ご確認ください。",
        "コデックスから権限の許可リクエストが届いています。",
        "コデックスの実行許可が必要です。",
        "コデックスが操作の承認をお待ちしていますよ。",
        "コデックスの権限確認をお願いします。",
    ],
    ("codex", "needs_input"): [
        "コデックスがご入力をお待ちしています。",
        "コデックスがご判断をお待ちしています。",
        "コデックスから確認をお願いしたい事項があります。",
        "コデックスが次のご指示をお待ちしていますよ。",
        "コデックスへのご回答をお願いします。",
        "コデックスがあなたの対応をお待ちしています。",
    ],
    ("codex", "error"): [
        "コデックスでエラーが発生しました。ご確認ください。",
        "コデックスの処理中に問題が起きました。",
        "コデックスが途中で停止してしまいました。",
        "コデックスで不具合が発生しています。ご確認をお願いします。",
        "コデックスの処理がうまく進みませんでした。",
        "コデックスからエラーの報告が届いています。",
    ],
    ("codex", "notification"): [
        "コデックスから新しい通知があります。",
        "コデックスからのお知らせが届いています。",
        "コデックスに新しい動きがありましたよ。",
        "コデックスからの連絡をご確認ください。",
        "コデックスからメッセージが届いています。",
        "コデックスに更新があります。",
    ],
    # Pi (パイ)
    ("pi", "stop"): [
        "パイのタスクが完了しました。",
        "パイの作業が終わりましたよ。",
        "パイの処理が完了しました。ご確認ください。",
        "パイからの応答がまとまりました。",
        "パイの作業がひと区切りつきました。",
        "パイのタスク、完了しています。",
    ],
    ("pi", "permission_prompt"): [
        "パイが許可の確認をお待ちしています。",
        "パイが承認を求めています。ご確認ください。",
        "パイから権限の許可リクエストが届いています。",
        "パイの実行許可が必要です。",
        "パイが操作の承認をお待ちしていますよ。",
        "パイの権限確認をお願いします。",
    ],
    ("pi", "needs_input"): [
        "パイがご入力をお待ちしています。",
        "パイがご判断をお待ちしています。",
        "パイから確認をお願いしたい事項があります。",
        "パイが次のご指示をお待ちしていますよ。",
        "パイへのご回答をお願いします。",
        "パイがあなたの対応をお待ちしています。",
    ],
    ("pi", "error"): [
        "パイでエラーが発生しました。ご確認ください。",
        "パイの処理中に問題が起きました。",
        "パイが途中で停止してしまいました。",
        "パイで不具合が発生しています。ご確認をお願いします。",
        "パイの処理がうまく進みませんでした。",
        "パイからエラーの報告が届いています。",
    ],
    ("pi", "notification"): [
        "パイから新しい通知があります。",
        "パイからのお知らせが届いています。",
        "パイに新しい動きがありましたよ。",
        "パイからの連絡をご確認ください。",
        "パイからメッセージが届いています。",
        "パイに更新があります。",
    ],
    # OMP (オーエムピー)
    ("omp", "stop"): [
        "オーエムピーのタスクが完了しました。",
        "オーエムピーの作業が終わりましたよ。",
        "オーエムピーの処理が完了しました。ご確認ください。",
        "オーエムピーからの応答がまとまりました。",
        "オーエムピーの作業がひと区切りつきました。",
        "オーエムピーのタスク、完了しています。",
    ],
    ("omp", "permission_prompt"): [
        "オーエムピーが許可の確認をお待ちしています。",
        "オーエムピーが承認を求めています。ご確認ください。",
        "オーエムピーから権限の許可リクエストが届いています。",
        "オーエムピーの実行許可が必要です。",
        "オーエムピーが操作の承認をお待ちしていますよ。",
        "オーエムピーの権限確認をお願いします。",
    ],
    ("omp", "needs_input"): [
        "オーエムピーがご入力をお待ちしています。",
        "オーエムピーがご判断をお待ちしています。",
        "オーエムピーから確認をお願いしたい事項があります。",
        "オーエムピーが次のご指示をお待ちしていますよ。",
        "オーエムピーへのご回答をお願いします。",
        "オーエムピーがあなたの対応をお待ちしています。",
    ],
    ("omp", "error"): [
        "オーエムピーでエラーが発生しました。ご確認ください。",
        "オーエムピーの処理中に問題が起きました。",
        "オーエムピーが途中で停止してしまいました。",
        "オーエムピーで不具合が発生しています。ご確認をお願いします。",
        "オーエムピーの処理がうまく進みませんでした。",
        "オーエムピーからエラーの報告が届いています。",
    ],
    ("omp", "notification"): [
        "オーエムピーから新しい通知があります。",
        "オーエムピーからのお知らせが届いています。",
        "オーエムピーに新しい動きがありましたよ。",
        "オーエムピーからの連絡をご確認ください。",
        "オーエムピーからメッセージが届いています。",
        "オーエムピーに更新があります。",
    ],
    # Herdr (ハーダー)
    ("herdr", "notification"): [
        "ハーダーから新しい通知があります。",
        "ハーダーに新しい動きがありましたよ。",
        "ハーダーからのお知らせが届いています。",
        "ハーダーの画面をご確認ください。",
        "ハーダーから連絡が届いています。",
    ],
    # Tern Agent-neutral pools (long-running commands & unknown ACP agents; resolves via default_voice)
    ("tern", "command_finished"): [
        "コマンドの実行が完了しました。",
        "お待たせしました、コマンドが終わりました。",
        "コマンドの処理が無事に完了しました。",
        "実行中だったコマンドが完了しています。",
        "コマンドの完了をお知らせします。",
    ],
    ("tern", "command_failed"): [
        "コマンドがエラーで終了しました。",
        "コマンドの実行に失敗しました。確認してください。",
        "コマンドでエラーが発生しています。",
        "実行中だったコマンドが失敗しました。",
        "コマンドが異常終了しました。",
    ],
    ("tern", "stop"): [
        "作業が完了しました。",
        "お待たせしました、タスクが終わりました。",
        "処理が無事に完了しました。",
        "実行中だったタスクが完了しています。",
        "作業の完了をお知らせします。",
    ],
    ("tern", "needs_input"): [
        "確認をお願いしたいことがあります。",
        "入力をお待ちしています。",
        "進める前にご確認をお願いします。",
        "ご判断が必要な項目があります。",
        "お返事をお待ちしています。",
    ],
    ("tern", "error"): [
        "エラーが発生しました。確認してください。",
        "処理中に問題が起きています。",
        "エラーのため停止しました。",
        "異常が発生しています。ご確認ください。",
        "実行中にエラーが見つかりました。",
    ],
    ("tern", "permission_prompt"): [
        "操作の許可をお願いします。",
        "実行の承認をお待ちしています。",
        "続けるには許可が必要です。",
        "確認と許可をお願いできますか。",
        "権限の確認をお願いします。",
    ],
}

PHRASE_TEMPLATES: dict[tuple[str, str], str] = {k: v[0] for k, v in PHRASE_VARIANTS.items()}

TOOL_LABELS_JA = {
    "bash": "コマンド実行",
    "run_command": "コマンド実行",
    "edit": "ファイル編集",
    "edit_file": "ファイル編集",
    "multi_edit": "ファイル編集",
    "write": "ファイル作成",
    "write_file": "ファイル作成",
    "read": "ファイル読み取り",
    "read_file": "ファイル読み取り",
    "grep_search": "検索",
    "find_by_name": "検索",
    "webfetch": "ウェブ取得",
    "websearch": "ウェブ検索",
    "call_mcp_tool": "外部ツール",
    "ask_question": "質問の確認",
}


def _check_volumes_path(resolved: Path) -> None:
    parts = resolved.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        # Verify real active mount point (not a stale empty folder under /Volumes/).
        if os.path.islink(str(vol_root)):
            if not os.path.exists(str(vol_root)):
                raise FileNotFoundError(f"Volume not mounted: {vol_root}")
        elif not os.path.ismount(str(vol_root)):
            raise FileNotFoundError(f"Volume not mounted: {vol_root}")


def ensure_volume_mounted(path: Path) -> None:
    p = Path(os.path.abspath(os.path.expanduser(str(path))))
    _check_volumes_path(p)
    if p.parts[:2] != ("/", "Volumes"):
        anc = p
        while True:
            if anc.exists() or anc.is_symlink():
                real_anc = Path(os.path.realpath(str(anc)))
                if real_anc != anc:
                    _check_volumes_path(real_anc)
                break
            if anc.parent == anc:
                break
            anc = anc.parent


def sanitize_fragment(value: str | None, max_len: int = 32) -> str:
    if not value:
        return ""
    # Normalize fullwidth/compatibility forms (e.g. ［...］, ＜...＞) before stripping inline control tags.
    normed = unicodedata.normalize("NFKC", value)
    normed = "".join(
        ch for ch in normed
        if ch in ("\t", "\n", "\r", " ") or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    # Strip Irodori v5 inline control tags ([...] and <...>) plus stray brackets and control chars.
    cleaned = re.sub(r"\[[^\]]*\]", "", normed)
    cleaned = re.sub(r"<[^>]*>", "", cleaned)
    cleaned = re.sub(r"[\x00-\x1f\x7f<>\[\]]", "", cleaned).strip()
    cleaned = re.sub(r"[-_/]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:max_len]


def render_phrase(
    agent: str,
    event: str,
    *,
    project: str | None = None,
    tool: str | None = None,
    text: str | None = None,
    variant_index: int | None = 0,
) -> str:
    if text:
        custom = sanitize_fragment(text, max_len=MAX_TEXT_CHARS)
        if custom:
            return custom

    agent_key = agent.lower()
    event_key = event.lower()
    harness_ja = HARNESS_LABEL_JA.get(agent_key, "")
    clean_proj = sanitize_fragment(project, max_len=24)
    clean_tool = TOOL_LABELS_JA.get((tool or "").lower(), sanitize_fragment(tool, max_len=20))

    if event_key in ("permission_prompt", "permission_request") and clean_tool:
        if harness_ja:
            return f"{harness_ja}が{clean_tool}の許可をお待ちしています。"
        return f"{clean_tool}の許可をお待ちしています。"

    if event_key == "stop" and clean_proj:
        if harness_ja:
            return f"{clean_proj}、{harness_ja}のタスクが完了しました。"
        return f"{clean_proj}の作業が完了しました。"

    variants = PHRASE_VARIANTS.get((agent_key, event_key))
    if variants:
        idx = 0 if variant_index is None else (variant_index % len(variants))
        return variants[idx]

    # Never borrow another harness's named phrases for an unknown scenario.
    if event_key == "stop":
        return f"{harness_ja}のタスクが完了しました。" if harness_ja else "作業が完了しました。"
    if event_key in ("permission_prompt", "permission_request"):
        return f"{harness_ja}の実行許可が必要です。" if harness_ja else "実行許可が必要です。"
    if event_key == "needs_input":
        return f"{harness_ja}がご入力をお待ちしています。" if harness_ja else "ご入力をお待ちしています。"
    if event_key == "error":
        return f"{harness_ja}でエラーが発生しました。" if harness_ja else "エラーが発生しました。"

    agent_notif = PHRASE_VARIANTS.get((agent_key, "notification"))
    if agent_notif:
        idx = 0 if variant_index is None else (variant_index % len(agent_notif))
        return agent_notif[idx]
    return "新しい通知があります。"


def file_fingerprint(path_str: str) -> str:
    try:
        st = os.stat(path_str)
        return f"{path_str}:{st.st_size}:{int(st.st_mtime_ns)}"
    except OSError:
        return path_str


def cache_key(
    *,
    model_id: str,
    codec_id: str,
    voice: str,
    ref_wav: str,
    text: str,
    style: str,
    seed: int,
    duration_scale: float = 1.0,
) -> str:
    raw = json.dumps(
        {
            "model": model_id,
            "codec": codec_id,
            "voice": voice,
            "ref": file_fingerprint(ref_wav),
            "text": text,
            "style": style,
            "seed": seed,
            "duration_scale": round(float(duration_scale), 3),
            "v": 5,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def measure_f0_and_normalize(arr, sr: int, librosa_mod, np_mod) -> tuple[float, Any, float]:
    """Return (f0_med_hz, safe_audio_array, peak)."""
    mono = arr.mean(axis=1) if arr.ndim == 2 else arr
    f0, _, _ = librosa_mod.pyin(mono, fmin=60, fmax=600, sr=sr, frame_length=2048)
    vf0 = f0[~np_mod.isnan(f0)]
    f0_med = float(np_mod.median(vf0)) if len(vf0) else 0.0
    peak = float(np_mod.max(np_mod.abs(arr))) if arr.size else 0.0
    # Prevent clipping while keeping level consistent (~0.89 peak ceiling = -1 dBFS).
    if peak > 0.92:
        arr = arr * (0.89 / peak)
        peak = float(np_mod.max(np_mod.abs(arr)))
    return f0_med, arr, peak


def _read_jsonl_frame(conn: socket.socket, max_bytes: int, deadline: float) -> tuple[str | None, str | None]:
    """Read a single newline-delimited UTF-8 frame within max_bytes and monotonic deadline."""
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        try:
            rlist, _, _ = select.select([conn], [], [], remaining)
        except OSError:
            return None, "io_error"
        if not rlist:
            return None, "timeout"

        to_read = min(4096, (max_bytes + 1) - len(buf))
        if to_read <= 0:
            return None, "frame_too_large"
        try:
            chunk = conn.recv(to_read)
        except OSError:
            return None, "io_error"
        if not chunk:
            return (None, "eof_empty") if len(buf) == 0 else (None, "incomplete_frame")

        nl_pos = chunk.find(b"\n")
        if nl_pos != -1:
            buf.extend(chunk[:nl_pos])
            if len(buf) > max_bytes:
                return None, "frame_too_large"
            try:
                return buf.decode("utf-8").strip(), None
            except UnicodeDecodeError:
                return None, "bad_json"

        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None, "frame_too_large"


def _send_all_with_deadline(conn: socket.socket, data: bytes, deadline: float) -> bool:
    view = memoryview(data)
    sent = 0
    total = len(data)
    while sent < total:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            _, wlist, _ = select.select([], [conn], [], remaining)
        except OSError:
            return False
        if not wlist:
            return False
        try:
            n = conn.send(view[sent:])
        except OSError:
            return False
        if n <= 0:
            return False
        sent += n
    return True


def _is_peer_disconnected(conn: socket.socket) -> bool:
    try:
        rlist, _, _ = select.select([conn], [], [], 0.0)
        if not rlist:
            return False
        peek = conn.recv(1, socket.MSG_PEEK)
        return len(peek) == 0
    except OSError:
        return True


def _safe_unlink_socket(path: Path, expected_id: tuple[int, int] | None = None) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError(f"Refusing to unlink non-socket path: {path}")
    if expected_id is not None and (st.st_dev, st.st_ino) != expected_id:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class TTSWorker:
    def __init__(
        self,
        *,
        base_dir: Path,
        sock_path: Path,
        model_path: str,
        codec_path: str,
        idle_unload_sec: float,
        preload: bool,
        seed: int = 101,
        max_cache_items: int = MAX_CACHE_ITEMS,
        allow_custom_style: bool = False,
        voices_config_path: Path | None = None,
        init_storage: bool = False,
    ) -> None:
        ensure_volume_mounted(base_dir)
        self.base_dir = base_dir
        self.sock_path = sock_path
        self.lock_path = base_dir / ".tts-worker.lock"
        self.cache_dir = base_dir / "cache" / "runtime"
        self.meta_path = self.cache_dir / "index.json"
        self._raw_model_arg = model_path
        self._raw_codec_arg = codec_path
        self.is_mlx = False
        self.model_path = model_path
        self.model_id = ""
        self.model_label = ""
        self.codec_path = codec_path
        self.codec_id = ""
        self._refresh_model_layout()
        self.idle_unload_sec = idle_unload_sec
        self.preload = preload
        self.seed = seed
        self.max_cache_items = max_cache_items
        self.allow_custom_style = allow_custom_style
        self.voice_config = load_voice_config(base_dir, explicit_path=voices_config_path)

        self._rt = None
        self._np = None
        self._sf = None
        self._librosa = None
        self._torch = None

        # Separate lightweight metadata lock from heavy MPS inference lock so ping never blocks behind GPU.
        self._state_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
        self._synth_pending_sem = threading.BoundedSemaphore(MAX_PENDING_SYNTH)

        # Monotonic timestamp of real model load/inference activity (separate from disk cache hits).
        self._model_last_used = 0.0
        self._last_variant: dict[tuple[str, str], int] = {}
        self._dirty_hits = 0
        self._running = True
        self._meta: dict[str, dict[str, Any]] = {}
        self._lock_fd: int | None = None
        self._bound_sock_id: tuple[int, int] | None = None
        self._storage_initialized = False

        # HIGH-02: Do NOT touch shared cache/index or preload until single-instance flock is held in serve()
        # (direct unit tests pass init_storage=True).
        if init_storage:
            self._init_storage_and_preload()

    def _refresh_model_layout(self) -> None:
        """Resolve MLX directory vs PyTorch checkpoint layout and refresh weight fingerprints."""
        is_mlx = is_mlx_model_dir(self._raw_model_arg)
        if is_mlx:
            # MLX conversions ship their own codec next to the weights.
            resolved_model = os.path.join(self._raw_model_arg, "model.safetensors")
            resolved_codec = os.path.join(self._raw_model_arg, "dacvae", "model.safetensors")
        else:
            resolved_model = self._raw_model_arg
            resolved_codec = self._raw_codec_arg
        self.is_mlx = is_mlx
        self.model_path = resolved_model
        self.codec_path = resolved_codec
        self.model_label = Path(resolved_model).parent.name + "/" + Path(resolved_model).name
        self.model_id = file_fingerprint(resolved_model)
        self.codec_id = file_fingerprint(resolved_codec)

    def _init_storage_and_preload(self) -> None:
        if self._storage_initialized:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cache_dir, 0o700)
        self._load_and_reconcile_index()
        self._storage_initialized = True
        if self.preload:
            with self._infer_lock:
                self._ensure_runtime()

    def _managed_wav_path(self, key: str) -> Path | None:
        """Strictly construct a managed cache path from a validated 24-hex cache key."""
        if not isinstance(key, str) or not CACHE_KEY_RE.fullmatch(key):
            return None
        cand = self.cache_dir / f"{key}.wav"
        try:
            if cand.is_symlink():
                return None
            if cand.parent.resolve() != self.cache_dir.resolve():
                return None
        except OSError:
            return None
        return cand

    def _load_and_reconcile_index(self) -> None:
        loaded: dict[str, dict[str, Any]] = {}
        if self.meta_path.exists():
            try:
                data = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    loaded = data
            except Exception:
                loaded = {}

        reconciled: dict[str, dict[str, Any]] = {}
        dirty = False
        for k, entry in loaded.items():
            wav_path = self._managed_wav_path(k)
            if wav_path is None or not isinstance(entry, dict) or not wav_path.is_file():
                dirty = True
                continue
            normalized = dict(entry)
            if normalized.get("wav") != str(wav_path):
                normalized["wav"] = str(wav_path)
                dirty = True
            reconciled[k] = normalized

        try:
            for item in self.cache_dir.iterdir():
                if item.name == self.meta_path.name or item.name == self.meta_path.with_suffix(".tmp").name:
                    continue
                if item.is_symlink() or not item.is_file():
                    continue
                if item.name.endswith(".tmp.wav") or (item.name.startswith("ref-") and item.name.endswith(".tmp")):
                    try:
                        item.unlink(missing_ok=True)
                    except OSError:
                        pass
                elif item.suffix == ".wav":
                    stem = item.stem
                    if stem not in reconciled:
                        try:
                            item.unlink(missing_ok=True)
                        except OSError:
                            pass
        except OSError:
            pass

        self._meta = reconciled
        if dirty or len(self._meta) > self.max_cache_items:
            self._save_index_locked()

    def _evict_if_needed_locked(self) -> None:
        if len(self._meta) <= self.max_cache_items:
            return
        ordered = sorted(
            self._meta.items(),
            key=lambda kv: float(kv[1].get("last_used_at", 0.0)),
        )
        excess = len(self._meta) - self.max_cache_items
        for k, _entry in ordered[:excess]:
            wav_path = self._managed_wav_path(k)
            if wav_path is None:
                self._meta.pop(k, None)
                continue
            try:
                wav_path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"[tts-worker] warn: failed to evict {wav_path.name}: {exc}", flush=True)
                continue
            self._meta.pop(k, None)

    def _save_index_locked(self) -> None:
        ensure_volume_mounted(self.cache_dir)
        self._evict_if_needed_locked()
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.meta_path)
        self._dirty_hits = 0

    def _synth_problems(self) -> list[str]:
        """Cheap readiness check (no heavy imports, no model load) reported by ping."""
        self._refresh_model_layout()
        modules = MLX_SYNTH_MODULES if self.is_mlx else SYNTH_MODULES
        problems = [f"missing_module:{m}" for m in modules if importlib.util.find_spec(m) is None]
        if self.is_mlx and "missing_module:mlx_audio" not in problems:
            try:
                ver = importlib.metadata.version("mlx-audio")
            except importlib.metadata.PackageNotFoundError:
                ver = None
            if ver is not None and ver != "0.6.13":
                problems.append(f"unverified_mlx_audio_version:{ver}")
        if not os.path.isfile(self.model_path):
            problems.append("missing_model")
        if os.path.isabs(self.codec_path) and not os.path.isfile(self.codec_path):
            problems.append("missing_codec")
        for profile in self.voice_config.voices.values():
            in_use = profile.name == self.voice_config.default_voice or profile.name in self.voice_config.voice_by_agent.values()
            if in_use and not os.path.isfile(profile.ref_wav):
                problems.append(f"missing_ref_wav:{profile.name}")
        return problems

    def _ensure_imports(self) -> None:
        if self._np is not None:
            return
        import librosa
        import numpy as np
        import soundfile as sf

        if self.is_mlx:
            self._librosa, self._sf, self._np = librosa, sf, np
            return
        import torch
        import torchaudio

        def _sf_load(path, *args, **kwargs):
            data, sr = sf.read(str(path), dtype="float32", always_2d=True)
            return torch.from_numpy(data.T.copy()), sr

        torchaudio.load = _sf_load
        self._librosa = librosa
        self._np = np
        self._sf = sf
        self._torch = torch

    def _ensure_runtime(self) -> float:
        if self._rt is not None:
            return 0.0
        self._refresh_model_layout()
        self._ensure_imports()

        t0 = time.perf_counter()
        if self.is_mlx:
            import mlx.core as mx
            from mlx_audio.tts.utils import load_model

            mx.set_cache_limit(MLX_CACHE_LIMIT_BYTES)
            self._rt = load_model(Path(self.model_path).parent)
        else:
            from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey

            self._rt = InferenceRuntime.from_key(
                RuntimeKey(
                    checkpoint=self.model_path,
                    codec_repo=self.codec_path,
                    model_device="mps",
                    codec_device="mps",
                    model_precision="fp32",
                    codec_precision="fp32",
                )
            )
        self._model_last_used = time.monotonic()
        load_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[tts-worker] loaded {self.model_label} in {load_ms:.0f} ms", flush=True)
        return load_ms

    def _ref_latent_path(self, ref_wav: str) -> Path:
        raw = json.dumps([self.codec_id, file_fingerprint(ref_wav)], ensure_ascii=False)
        return self.cache_dir / f"ref-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}.npy"

    def _mlx_ref_latent(self, ref_wav: str) -> Any:
        """Encode the reference once and reuse it from disk (encoding adds ~3 GB and seconds to every cold start)."""
        import mlx.core as mx

        path = self._ref_latent_path(ref_wav)
        tmp = path.with_suffix(".tmp")
        if path.is_symlink() or tmp.is_symlink():
            raise RuntimeError(f"Refusing to access symlinked reference latent: {path}")
        try:
            return mx.array(self._np.load(path, allow_pickle=False))
        except (OSError, ValueError, EOFError):
            pass
        cfg = self._rt.config
        latent, _ = self._rt._v5_encode_reference(
            [ref_wav],
            max_ref_seconds=cfg.ref_max_seconds,
            normalize_db=cfg.sampler.ref_normalize_db,
            ensure_max=cfg.sampler.ref_ensure_max,
        )
        arr = self._np.array(latent.astype(mx.float32))
        del latent
        mx.clear_cache()
        ensure_volume_mounted(self.cache_dir)
        if path.is_symlink() or tmp.is_symlink():
            raise RuntimeError(f"Refusing to overwrite symlinked reference latent: {path}")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            self._np.save(f, arr)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return mx.array(arr)

    def _infer(self, *, text: str, ref_wav: str, style: str, duration_scale: float, seed: int) -> tuple[Any, int]:
        """Run one synthesis on the loaded backend and return (samples-first float32 array, sample_rate)."""
        if self.is_mlx:
            chunks = list(
                self._rt.generate(
                    text,
                    ref_latent=self._mlx_ref_latent(ref_wav),
                    style_caption=style,
                    duration_scale=duration_scale,
                    seed=seed,
                )
            )
            if not chunks:
                raise RuntimeError("empty_mlx_audio")
            if len(chunks) == 1:
                arr = self._np.asarray(chunks[0].audio, dtype=self._np.float32)
            else:
                arr = self._np.concatenate(
                    [self._np.array(c.audio, dtype=self._np.float32) for c in chunks],
                    axis=0,
                )
            return arr, int(chunks[0].sample_rate)

        from irodori_tts.inference_runtime import SamplingRequest

        res = self._rt.synthesize(
            SamplingRequest(
                text=text,
                ref_wav=ref_wav,
                style_caption=style,
                duration_scale=duration_scale,
                seed=seed,
            )
        )
        arr = res.audio.detach().cpu().float().numpy()
        return (arr.T if arr.ndim == 2 else arr), int(res.sample_rate)

    def _unload_runtime(self) -> None:
        if self._rt is None:
            return
        if not self.is_mlx:
            self._rt.unload()
        self._rt = None
        self._model_last_used = 0.0
        gc.collect()
        if self.is_mlx:
            import mlx.core as mx

            mx.synchronize()
            mx.clear_cache()
        if self._torch is not None and self._torch.backends.mps.is_available():
            self._torch.mps.empty_cache()
        print("[tts-worker] idle-unloaded model weights", flush=True)

    def _maybe_idle_unload_once(self) -> bool:
        if self.idle_unload_sec <= 0:
            return False
        with self._infer_lock:
            if self._rt is not None and self._model_last_used > 0.0:
                if time.monotonic() - self._model_last_used >= self.idle_unload_sec:
                    self._unload_runtime()
                    return True
        return False

    def _idle_watchdog(self) -> None:
        while self._running:
            time.sleep(10.0)
            self._maybe_idle_unload_once()

    def _pick_variant_index_locked(self, agent: str, event: str, requested: int | None) -> int:
        variants = PHRASE_VARIANTS.get((agent, event)) or []
        if not variants:
            return 0
        if requested is not None:
            return int(requested) % len(variants)
        key = (agent, event)
        prev = self._last_variant.get(key)
        choices = [i for i in range(len(variants)) if i != prev] or [0]
        picked = random.choice(choices)
        if key not in self._last_variant and len(self._last_variant) >= MAX_VARIANT_KEYS:
            oldest_key = next(iter(self._last_variant))
            self._last_variant.pop(oldest_key, None)
        self._last_variant[key] = picked
        return picked

    def _normalize_identifier(self, raw: str, limit: int, fallback: str) -> str | None:
        # Match Swift's scalar-level trim + ASCII control rejection (P1-01).
        def _is_trim(ch: str) -> bool:
            o = ord(ch)
            return o <= 0x20 or o == 0x7F or o == 0x85 or ch.isspace()

        start = 0
        end = len(raw)
        while start < end and _is_trim(raw[start]):
            start += 1
        while end > start and _is_trim(raw[end - 1]):
            end -= 1
        s = raw[start:end].lower()[:limit]
        start2 = 0
        end2 = len(s)
        while start2 < end2 and _is_trim(s[start2]):
            start2 += 1
        while end2 > start2 and _is_trim(s[end2 - 1]):
            end2 -= 1
        out = s[start2:end2]
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in out):
            return None
        return out or fallback

    def _validate_synth_request(self, req: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        raw_agent = req.get("agent", "agy")
        raw_event = req.get("event", "notification")
        if not isinstance(raw_agent, str) or not isinstance(raw_event, str):
            return None, "invalid_agent_or_event"
        agent = self._normalize_identifier(raw_agent, 32, "agy")
        event = self._normalize_identifier(raw_event, 40, "notification")
        if agent is None or event is None:
            return None, "invalid_agent_or_event"

        raw_voice = req.get("voice")
        if raw_voice is not None and raw_voice != "":
            if not isinstance(raw_voice, str):
                return None, "unknown_voice"
            profile = self.voice_config.resolve_voice(agent, requested=raw_voice)
            if profile is None:
                return None, "unknown_voice"
        else:
            profile = self.voice_config.resolve_voice(agent)
            if profile is None:
                return None, "unknown_voice"

        raw_style = req.get("style")
        if raw_style is not None and raw_style != "":
            if not self.allow_custom_style:
                return None, "custom_style_disabled"
            if not isinstance(raw_style, str) or len(raw_style) > 160:
                return None, "invalid_style"
            if BANNED_STYLE_RE.search(raw_style):
                return None, "disallowed_style_token"
            style = raw_style.strip()
        else:
            style = profile.style

        raw_ds = req.get("duration_scale", profile.duration_scale)
        if isinstance(raw_ds, bool) or not isinstance(raw_ds, (int, float)):
            return None, "invalid_duration_scale"
        duration_scale = float(raw_ds)
        if not math.isfinite(duration_scale) or not (0.5 <= duration_scale <= 2.0):
            return None, "duration_scale_out_of_range"

        default_seed = profile.seed if profile.seed is not None else self.seed
        raw_seed = req.get("seed", default_seed)
        if isinstance(raw_seed, bool) or not isinstance(raw_seed, int) or not (0 <= raw_seed <= 2_147_483_647):
            return None, "invalid_seed"

        raw_variant = req.get("variant")
        variant: int | None = None
        if raw_variant is not None:
            if isinstance(raw_variant, bool) or not isinstance(raw_variant, int):
                return None, "invalid_variant"
            variant = raw_variant

        for field_name in ("project", "tool", "text"):
            val = req.get(field_name)
            if val is not None and not isinstance(val, str):
                return None, f"invalid_{field_name}"

        return {
            "agent": agent,
            "event": event,
            "voice": profile.name,
            "ref_wav": profile.ref_wav,
            "style": style,
            "duration_scale": duration_scale,
            "seed": raw_seed,
            "variant": variant,
            "project": req.get("project"),
            "tool": req.get("tool"),
            "text": req.get("text"),
        }, None

    def synthesize(
        self,
        req: dict[str, Any],
        *,
        deadline: float | None = None,
        conn: socket.socket | None = None,
    ) -> dict[str, Any]:
        parsed, err = self._validate_synth_request(req)
        if err or parsed is None:
            return {"status": "bad_request", "error": err or "invalid_request"}

        raw_text = parsed["text"]
        if raw_text is not None and raw_text.strip() != "" and sanitize_fragment(raw_text, max_len=MAX_TEXT_CHARS) == "":
            return {"status": "bad_request", "error": "empty_text"}

        agent = parsed["agent"]
        event = parsed["event"]
        voice = parsed["voice"]
        ref_wav = parsed["ref_wav"]
        style = parsed["style"]
        duration_scale = parsed["duration_scale"]
        seed = parsed["seed"]

        with self._state_lock:
            var_idx = self._pick_variant_index_locked(agent, event, parsed["variant"])

        text = render_phrase(
            agent,
            event,
            project=parsed["project"],
            tool=parsed["tool"],
            text=parsed["text"],
            variant_index=var_idx,
        )

        self._refresh_model_layout()
        key = cache_key(
            model_id=self.model_id,
            codec_id=self.codec_id,
            voice=voice,
            ref_wav=ref_wav,
            text=text,
            style=style,
            seed=seed,
            duration_scale=duration_scale,
        )
        wav_path = self._managed_wav_path(key)
        if wav_path is None:
            return {"status": "error", "error": "invalid_cache_key"}

        # Fast path: disk cache hit under lightweight _state_lock (never blocks on MPS, never refreshes _model_last_used).
        with self._state_lock:
            cached = self._meta.get(key)
            if cached and wav_path.is_file() and float(cached.get("f0_med_hz", 0.0)) >= MIN_F0_HZ:
                cached["last_used_at"] = time.time()
                self._dirty_hits += 1
                if self._dirty_hits >= INDEX_FLUSH_EVERY_HITS:
                    try:
                        self._save_index_locked()
                    except OSError:
                        pass
                return {
                    "status": "ok",
                    "wav": str(wav_path),
                    "voice": voice,
                    "text": text,
                    "f0_med_hz": cached["f0_med_hz"],
                    "duration_s": cached.get("duration_s", 0.0),
                    "cache_hit": True,
                    "synth_ms": 0.0,
                }

        if not ref_wav or not os.path.isfile(ref_wav):
            return {"status": "error", "error": f"missing_ref_wav:{voice}"}

        if not self._synth_pending_sem.acquire(blocking=False):
            return {"status": "busy", "error": "synth_queue_full"}

        try:
            with self._infer_lock:
                if not self._running:
                    return {"status": "error", "error": "shutting_down"}
                if deadline is not None and time.monotonic() >= deadline:
                    return {"status": "error", "error": "deadline_exceeded"}
                if conn is not None and _is_peer_disconnected(conn):
                    return {"status": "error", "error": "client_disconnected"}

                with self._state_lock:
                    cached = self._meta.get(key)
                    if cached and wav_path.is_file() and float(cached.get("f0_med_hz", 0.0)) >= MIN_F0_HZ:
                        cached["last_used_at"] = time.time()
                        return {
                            "status": "ok",
                            "wav": str(wav_path),
                            "voice": voice,
                            "text": text,
                            "f0_med_hz": cached["f0_med_hz"],
                            "duration_s": cached.get("duration_s", 0.0),
                            "cache_hit": True,
                            "synth_ms": 0.0,
                        }

                t_start = time.perf_counter()
                try:
                    self._ensure_runtime()
                    if not self._running:
                        return {"status": "error", "error": "shutting_down"}
                    if conn is not None and _is_peer_disconnected(conn):
                        return {"status": "error", "error": "client_disconnected"}
                    key = cache_key(
                        model_id=self.model_id,
                        codec_id=self.codec_id,
                        voice=voice,
                        ref_wav=ref_wav,
                        text=text,
                        style=style,
                        seed=seed,
                        duration_scale=duration_scale,
                    )
                    wav_path = self._managed_wav_path(key)
                    if wav_path is None:
                        return {"status": "error", "error": "invalid_cache_key"}

                    clean_chars = max(1, sum(1 for c in text if c not in "。、！？!?., "))
                    max_dur_s = max(10.0, clean_chars * 0.45)

                    last_reason = "no_attempt"
                    for attempt in range(3):
                        if not self._running:
                            return {"status": "error", "error": "shutting_down"}
                        if deadline is not None and time.monotonic() >= deadline:
                            return {"status": "error", "error": "deadline_exceeded"}
                        if conn is not None and _is_peer_disconnected(conn):
                            return {"status": "error", "error": "client_disconnected"}
                        cur_seed = seed + attempt
                        arr, sample_rate = self._infer(
                            text=text,
                            ref_wav=ref_wav,
                            style=style,
                            duration_scale=duration_scale,
                            seed=cur_seed,
                        )
                        n_samples = arr.shape[0] if hasattr(arr, "shape") else len(arr)
                        dur = float(n_samples) / float(sample_rate)
                        f0_med, safe_arr, peak = measure_f0_and_normalize(
                            arr, sample_rate, self._librosa, self._np
                        )
                        if peak < MIN_PEAK:
                            last_reason = f"too_quiet:{peak:.3f}"
                            continue
                        if f0_med < MIN_F0_HZ:
                            last_reason = f"f0_too_low:{f0_med:.1f}"
                            continue
                        if dur < 0.4 or dur > max_dur_s:
                            last_reason = f"duration_out_of_range:{dur:.2f}s"
                            continue

                        ensure_volume_mounted(self.cache_dir)
                        tmp_wav = wav_path.with_suffix(".tmp.wav")
                        self._sf.write(str(tmp_wav), safe_arr, sample_rate)
                        os.chmod(tmp_wav, 0o600)
                        os.replace(tmp_wav, wav_path)

                        synth_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                        done_ts = time.time()
                        entry = {
                            "agent": agent,
                            "event": event,
                            "voice": voice,
                            "text": text,
                            "seed": cur_seed,
                            "model": self.model_label,
                            "duration_s": round(dur, 2),
                            "sample_rate": sample_rate,
                            "f0_med_hz": round(f0_med, 1),
                            "peak": round(peak, 3),
                            "wav": str(wav_path),
                            "last_used_at": done_ts,
                        }
                        with self._state_lock:
                            self._meta[key] = entry
                            self._save_index_locked()
                        return {
                            "status": "ok",
                            "wav": str(wav_path),
                            "voice": voice,
                            "text": text,
                            "f0_med_hz": entry["f0_med_hz"],
                            "duration_s": entry["duration_s"],
                            "cache_hit": False,
                            "synth_ms": synth_ms,
                        }

                    return {"status": "error", "error": f"qa_failed:{last_reason}"}
                except Exception as exc:
                    return {"status": "error", "error": str(exc)}
                finally:
                    if self._rt is not None:
                        self._model_last_used = time.monotonic()
        finally:
            self._synth_pending_sem.release()

    def handle_conn(self, conn: socket.socket) -> None:
        try:
            with conn:
                deadline = time.monotonic() + REQ_DEADLINE_SEC
                raw, frame_err = _read_jsonl_frame(conn, MAX_REQ_BYTES, deadline)
                if frame_err == "eof_empty":
                    return
                if frame_err is not None:
                    _send_all_with_deadline(
                        conn,
                        (json.dumps({"status": frame_err}) + "\n").encode("utf-8"),
                        min(deadline, time.monotonic() + 1.0),
                    )
                    return
                if not raw:
                    _send_all_with_deadline(
                        conn,
                        b'{"status":"bad_json"}\n',
                        min(deadline, time.monotonic() + 1.0),
                    )
                    return

                try:
                    req = json.loads(raw)
                except Exception:
                    _send_all_with_deadline(
                        conn,
                        b'{"status":"bad_json"}\n',
                        min(deadline, time.monotonic() + 1.0),
                    )
                    return

                if not isinstance(req, dict):
                    resp: dict[str, Any] = {"status": "bad_request", "error": "request_must_be_object"}
                else:
                    op_val = req.get("op", "synthesize")
                    if not isinstance(op_val, str) or op_val not in ALLOWED_OPS:
                        resp = {"status": "bad_request", "error": "unsupported_op"}
                    elif op_val == "ping":
                        with self._state_lock:
                            cached_count = len(self._meta)
                        problems = self._synth_problems()
                        resp = {
                            "status": "ok",
                            "loaded": self._rt is not None,
                            "synth_ready": not problems,
                            "synth_problems": problems,
                            "model": self.model_label,
                            "voices": sorted(self.voice_config.voices.keys()),
                            "default_voice": self.voice_config.default_voice,
                            "cached_items": cached_count,
                            "idle_unload_sec": self.idle_unload_sec,
                        }
                    elif op_val == "unload":
                        with self._infer_lock:
                            self._unload_runtime()
                        resp = {"status": "ok", "loaded": False}
                    else:
                        resp = self.synthesize(req, deadline=deadline, conn=conn)

                payload = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                _send_all_with_deadline(conn, payload, max(deadline, time.monotonic() + 1.0))
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            self._conn_sem.release()

    def _socket_lost(self) -> bool:
        """True when the volume is mounted but clients can no longer connect to sock_path."""
        try:
            ensure_volume_mounted(self.base_dir)
        except FileNotFoundError:
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            try:
                probe.connect(str(self.sock_path))
            except OSError:
                return True
        return False

    def _acquire_instance_lock(self) -> None:
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RuntimeError(f"Another tts_worker instance holds lock: {self.lock_path}") from exc
        self._lock_fd = fd

    def _release_instance_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def serve(self) -> None:
        ensure_volume_mounted(self.base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        bst = os.lstat(self.base_dir)
        if not stat.S_ISDIR(bst.st_mode) or bst.st_uid != os.getuid():
            raise RuntimeError(f"Invalid or unsafe base_dir: {self.base_dir}")
        os.chmod(self.base_dir, 0o700)
        # HIGH-02: Acquire single-instance flock BEFORE touching cache/runtime/index.json or preloading MPS.
        self._acquire_instance_lock()

        srv: socket.socket | None = None
        executor: concurrent.futures.ThreadPoolExecutor | None = None
        try:
            self._init_storage_and_preload()
            _safe_unlink_socket(self.sock_path)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old_umask = os.umask(0o077)
            try:
                srv.bind(str(self.sock_path))
            finally:
                os.umask(old_umask)
            os.chmod(self.sock_path, 0o600)
            st = os.lstat(self.sock_path)
            self._bound_sock_id = (st.st_dev, st.st_ino)
            srv.listen(16)
            srv.settimeout(1.0)
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=MAX_CONCURRENT_CONNS,
                thread_name_prefix="tts-conn",
            )

            def _stop(_sig, _frame):
                self._running = False

            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)

            watchdog = threading.Thread(target=self._idle_watchdog, daemon=True)
            watchdog.start()

            print(
                f"[tts-worker] listening on {self.sock_path} (model={self.model_label}, idle_unload={self.idle_unload_sec}s)",
                flush=True,
            )
            next_probe = time.monotonic() + SOCK_PROBE_INTERVAL_SEC
            probe_failures = 0
            while self._running:
                if time.monotonic() >= next_probe:
                    next_probe = time.monotonic() + SOCK_PROBE_INTERVAL_SEC
                    probe_failures = probe_failures + 1 if self._socket_lost() else 0
                    if probe_failures >= SOCK_PROBE_MAX_FAILURES:
                        # Non-zero exit makes launchd (KeepAlive.SuccessfulExit=false) start a fresh instance.
                        raise RuntimeError(f"Socket no longer reachable: {self.sock_path}")
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                if not self._conn_sem.acquire(blocking=False):
                    try:
                        conn.settimeout(0.1)
                        conn.sendall(b'{"status":"busy"}\n')
                    except OSError:
                        pass
                    finally:
                        conn.close()
                    continue
                try:
                    executor.submit(self.handle_conn, conn)
                except RuntimeError:
                    self._conn_sem.release()
                    conn.close()
        finally:
            self._running = False
            if srv is not None:
                srv.close()
            if self._bound_sock_id is not None:
                _safe_unlink_socket(self.sock_path, expected_id=self._bound_sock_id)
                self._bound_sock_id = None
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
            with self._state_lock:
                if self._dirty_hits > 0:
                    try:
                        self._save_index_locked()
                    except OSError:
                        pass
            with self._infer_lock:
                self._unload_runtime()
            self._release_instance_lock()


def main() -> None:
    p = argparse.ArgumentParser(description="Runtime Japanese Irodori-TTS v5 UDS worker")
    p.add_argument("--base-dir", type=Path, default=None)
    p.add_argument("--sock", type=Path, default=None)
    p.add_argument("--voices-config", type=Path, default=None)
    p.add_argument("--model", default="auto")
    p.add_argument("--codec", default=None)
    p.add_argument("--idle-unload-sec", type=float, default=600.0)
    p.add_argument("--preload", action="store_true")
    p.add_argument("--allow-custom-style", action="store_true")
    p.add_argument("--seed", type=int, default=101)
    args = p.parse_args()

    base_dir = args.base_dir or default_base_dir()
    sock_path = args.sock or (base_dir / "tts.sock")
    model_path = resolve_model_path(args.model, base_dir=base_dir)
    codec_path = args.codec or default_codec_path(base_dir)
    worker = TTSWorker(
        base_dir=base_dir,
        sock_path=sock_path,
        model_path=model_path,
        codec_path=codec_path,
        idle_unload_sec=args.idle_unload_sec,
        preload=args.preload,
        seed=args.seed,
        allow_custom_style=args.allow_custom_style,
        voices_config_path=args.voices_config,
    )
    worker.serve()


if __name__ == "__main__":
    main()
