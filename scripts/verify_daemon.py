#!/usr/bin/env python3
"""End-to-end dry-run verification & audit regression suite for voice-notifyd, voice-notify-hook,
tts_worker.py, and generate_cache.py.
"""
from __future__ import annotations

import ast
import concurrent.futures
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

if not __debug__:
    raise SystemExit("Refuse to run verify_daemon.py with Python -O (assertions disabled)")

REPO = Path(__file__).resolve().parent.parent
DAEMON_BIN = REPO / "build" / "voice-notifyd"
HOOK_BIN = REPO / "build" / "voice-notify-hook"
WORKER_PY = REPO / "scripts" / "tts_worker.py"
GEN_CACHE_PY = REPO / "scripts" / "generate_cache.py"
CHECK_SOCKS_PY = REPO / "scripts" / "check_sockets.py"
RENDER_PLIST_PY = REPO / "scripts" / "render_plist.py"


def send_uds_raw(sock_path: str, raw_bytes: bytes, timeout: float = 2.0, chunk_size: int | None = None, delay: float = 0.0) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(timeout)
        cli.connect(sock_path)
        if chunk_size is None:
            cli.sendall(raw_bytes)
        else:
            for i in range(0, len(raw_bytes), chunk_size):
                cli.sendall(raw_bytes[i : i + chunk_size])
                if delay > 0:
                    time.sleep(delay)
        if not raw_bytes.endswith(b"\n"):
            cli.shutdown(socket.SHUT_WR)
        buf = bytearray()
        while True:
            part = cli.recv(4096)
            if not part:
                break
            buf.extend(part)
            if b"\n" in part:
                break
        return bytes(buf)


def send_uds(sock_path: str, payload: dict, timeout: float = 2.0) -> dict:
    raw = send_uds_raw(sock_path, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"), timeout=timeout)
    assert raw, f"Empty response from {sock_path}"
    return json.loads(raw.decode("utf-8"))


class MockTTSServer:
    """Controllable local mock for <base_dir>/tts.sock with deterministic gate support."""

    def __init__(self, sock_path: Path, wav_path: Path):
        self.sock_path = sock_path
        self.wav_path = wav_path
        self.running = True
        self.requests: list[dict] = []
        self.mode = "ok"  # ok | low_f0 | slow | error | gated
        self.gate_entered = threading.Event()
        self.gate_release = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if sock_path.exists():
            sock_path.unlink()
        self._srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        self._srv.listen(16)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while self.running:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(5.0)
                buf = bytearray()
                while len(buf) < 16_384:
                    part = conn.recv(4096)
                    if not part:
                        break
                    buf.extend(part)
                    if b"\n" in part:
                        break
                raw = buf.decode("utf-8").strip()
                if not raw:
                    return
                req = json.loads(raw)
                self.requests.append(req)
                if self.mode == "gated":
                    self.gate_entered.set()
                    self.gate_release.wait(timeout=5.0)
                    resp = {
                        "status": "ok",
                        "wav": str(self.wav_path),
                        "voice": "default",
                        "f0_med_hz": 355.0,
                        "cache_hit": False,
                        "synth_ms": 25.0,
                    }
                elif self.mode == "slow":
                    time.sleep(0.8)
                    resp = {"status": "ok", "wav": str(self.wav_path), "voice": "default", "f0_med_hz": 350.0, "cache_hit": False, "synth_ms": 800.0}
                elif self.mode == "low_f0":
                    resp = {"status": "ok", "wav": str(self.wav_path), "voice": "bad", "f0_med_hz": 150.0, "cache_hit": False, "synth_ms": 12.0}
                elif self.mode == "error":
                    resp = {"status": "error", "error": "mock_boom"}
                else:
                    hit = req.get("text") != "動的テストです。"
                    resp = {
                        "status": "ok",
                        "wav": str(self.wav_path),
                        "voice": "default",
                        "f0_med_hz": 355.0,
                        "cache_hit": hit,
                        "synth_ms": 0.0 if hit else 42.0,
                    }
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except OSError:
                pass

    def close(self) -> None:
        self.running = False
        self.gate_release.set()
        self._srv.close()
        self._thread.join(timeout=2.0)
        if self.sock_path.exists():
            self.sock_path.unlink()


def read_logs(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text("utf-8").splitlines() if line.strip()]


def wait_for_log(log_path: Path, predicate, timeout: float = 4.0, desc: str = "log predicate") -> list[dict]:
    """Strictly raise AssertionError on timeout instead of silently returning stale logs."""
    deadline = time.monotonic() + timeout
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = read_logs(log_path)
        if predicate(rows):
            return rows
        time.sleep(0.03)
    rows = read_logs(log_path)
    if predicate(rows):
        return rows
    tail = rows[-10:]
    raise AssertionError(f"wait_for_log timed out after {timeout:.2f}s waiting for: {desc}\nLast logs: {json.dumps(tail, ensure_ascii=False)}")


def load_module(name: str, path: Path):
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_worker_and_generator_unit() -> None:
    # 0a. Verify wait_for_log actually fails on a permanently false predicate
    with tempfile.TemporaryDirectory(prefix="vn-wfl-") as td:
        raised = False
        try:
            wait_for_log(Path(td) / "missing.jsonl", lambda _rs: False, timeout=0.08, desc="must fail")
        except AssertionError:
            raised = True
        assert raised, "wait_for_log did NOT raise AssertionError on timeout!"

    # 0b. AST check: zero jieba/pypinyin in tts_worker.py and generate_cache.py
    banned = {"jieba", "pypinyin"}
    for py_path in (WORKER_PY, GEN_CACHE_PY):
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned, f"Banned import in {py_path.name}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod_name = (node.module or "").split(".")[0]
                assert mod_name not in banned, f"Banned import in {py_path.name}: {mod_name}"

    worker_mod = load_module("tts_worker", WORKER_PY)
    gen_mod = load_module("generate_cache", GEN_CACHE_PY)

    # 0c. Inline v5 tag injection defense (incl. NFKC fullwidth tags & derived banned styles) + voice config + phrase contracts
    assert worker_mod.sanitize_fragment("[whisper]hello<soft>world</soft>[male]") == "helloworld"
    assert worker_mod.sanitize_fragment("テスト［whisper］と＜laugh＞です") == "テストとです"
    assert worker_mod.BANNED_STYLE_RE.search("speaking softly and whispering") is not None
    with tempfile.TemporaryDirectory(prefix="vn-volsym-") as td_sym:
        sym_link = Path(td_sym) / "vn"
        sym_link.symlink_to("/Volumes/__nonexistent_vn_vol__/data")
        try:
            worker_mod.ensure_volume_mounted(sym_link / "cache")
            raise AssertionError("Symlink into unmounted /Volumes path must raise FileNotFoundError")
        except FileNotFoundError:
            pass
    builtin_cfg = worker_mod.builtin_voice_config()
    assert builtin_cfg.default_voice == "default"
    assert "alt" in builtin_cfg.voices
    assert builtin_cfg.voices["default"].duration_scale == 1.10

    required_tern_scenarios = {
        ("tern", "command_finished"),
        ("tern", "command_failed"),
        ("tern", "stop"),
        ("tern", "needs_input"),
        ("tern", "error"),
        ("tern", "permission_prompt"),
    }
    assert required_tern_scenarios.issubset(worker_mod.PHRASE_VARIANTS.keys()), (
        f"Missing tern phrase scenarios: {required_tern_scenarios - set(worker_mod.PHRASE_VARIANTS.keys())}"
    )
    brand_labels = tuple(worker_mod.HARNESS_LABEL_JA.values())
    disallowed_tag_chars = ("!", "！", "[", "]", "<", ">", "［", "］", "＜", "＞")
    for (agent, event), phrases in worker_mod.PHRASE_VARIANTS.items():
        if agent == "tern":
            assert len(phrases) == 5, f"Expected exactly 5 variants for tern:{event}, got {len(phrases)}"
        else:
            assert 5 <= len(phrases) <= 8, f"Expected 5-8 variants for {agent}:{event}, got {len(phrases)}"
        assert len(set(phrases)) == len(phrases), f"Duplicate phrase in {agent}:{event}"
        for ph in phrases:
            assert not any(ch in ph for ch in disallowed_tag_chars), f"Disallowed tag/mark in {agent}:{event}: {ph}"
            if agent == "tern":
                assert not any(lbl in ph for lbl in brand_labels), f"Brand label leaked into tern:{event}: {ph}"
            else:
                expected_label = worker_mod.HARNESS_LABEL_JA[agent]
                assert expected_label in ph, f"Missing harness label {expected_label} in {agent}:{event}: {ph}"
    assert sum(len(v) for v in worker_mod.PHRASE_VARIANTS.values()) == 190
    assert ("pi", "stop") in worker_mod.PHRASE_VARIANTS and ("omp", "permission_prompt") in worker_mod.PHRASE_VARIANTS
    assert worker_mod.render_phrase("tern", "command_finished") == worker_mod.PHRASE_VARIANTS[("tern", "command_finished")][0]
    assert worker_mod.render_phrase("tern", "command_failed") == worker_mod.PHRASE_VARIANTS[("tern", "command_failed")][0]

    assert worker_mod.render_phrase("claude", "permission_prompt", tool="Bash") == "クロードがコマンド実行の許可をお待ちしています。"
    assert worker_mod.render_phrase("agy", "stop", project="voice-notify") == "voice notify、アンティグラビティのタスクが完了しました。"

    # Missing scenario fallback must NEVER borrow another harness's name
    herdr_stop = worker_mod.render_phrase("herdr", "stop")
    assert "アンティグラビティ" not in herdr_stop and "ハーダー" in herdr_stop, f"Bad herdr fallback: {herdr_stop}"
    unknown_stop = worker_mod.render_phrase("mystery", "stop")
    assert "アンティグラビティ" not in unknown_stop and unknown_stop == "作業が完了しました。", f"Bad unknown fallback: {unknown_stop}"

    # External voices.json loading + strict schema/type/relative-path/explicit-missing checks (MEDIUM-03)
    with tempfile.TemporaryDirectory(prefix="vn-vcfg-") as td:
        bdir = Path(td)
        fake_ref = bdir / "refs" / "ref.wav"
        fake_ref.parent.mkdir(parents=True)
        fake_ref.write_bytes(b"RIFF")
        (bdir / "voices.json").write_text(
            json.dumps(
                {
                    "default_voice": "studio_a",
                    "voice_by_agent": {"claude": "studio_a", "agy": "studio_b"},
                    "voices": {
                        "studio_a": {"ref_wav": "refs/ref.wav", "style": "Clear polite announcer tone.", "duration_scale": 1.1, "seed": 101},
                        "studio_b": {"ref_wav": str(fake_ref), "style": "Bright polite announcer tone.", "duration_scale": 1.0, "seed": 42},
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded_cfg = worker_mod.load_voice_config(bdir)
        assert loaded_cfg.resolve_voice("claude").name == "studio_a"
        assert loaded_cfg.resolve_voice("claude").ref_wav == str(fake_ref.resolve()), "Relative ref_wav must resolve against voices.json dir"
        assert loaded_cfg.resolve_voice("agy").name == "studio_b"
        # "tern" omitted from voice_by_agent must resolve to actual default_voice (never hardcoded "default")
        assert loaded_cfg.resolve_voice("tern").name == "studio_a"
        assert loaded_cfg.resolve_voice("TERN").name == "studio_a"

        custom_cfg_path = bdir / "custom_default_voices.json"
        custom_cfg_path.write_text(
            json.dumps(
                {
                    "default_voice": "custom_announcer",
                    "voice_by_agent": {"claude": "studio_b"},
                    "voices": {
                        "custom_announcer": {"ref_wav": "refs/ref.wav", "style": "Clear polite announcer tone.", "duration_scale": 1.05, "seed": 202},
                        "studio_b": {"ref_wav": str(fake_ref), "style": "Bright polite announcer tone.", "duration_scale": 1.0, "seed": 42},
                    },
                }
            ),
            encoding="utf-8",
        )
        custom_cfg = worker_mod.load_voice_config(bdir, explicit_path=custom_cfg_path)
        assert "default" not in custom_cfg.voices
        assert custom_cfg.resolve_voice("tern").name == "custom_announcer"
        assert custom_cfg.resolve_voice("TERN").name == "custom_announcer"
        assert custom_cfg.resolve_voice("claude").name == "studio_b"

        # config/voices.example.json must remain valid schema and resolve "tern" to its default_voice
        example_cfg = worker_mod.load_voice_config(bdir, explicit_path=REPO / "config" / "voices.example.json")
        assert example_cfg.resolve_voice("tern").name == example_cfg.default_voice

        # Incremental cache generation with custom default_voice reuses existing 160 non-tern clips and synthesizes only the 30 new tern:* clips
        inc_cache = bdir / "inc_cache"
        non_tern_phrases = {k: v for k, v in worker_mod.PHRASE_VARIANTS.items() if k[0] != "tern"}
        assert sum(len(v) for v in non_tern_phrases.values()) == 160
        inc_synth_calls: list[tuple[str, str, int]] = []

        def _inc_stub_synth(raw_text: str, prof, seed: int, tmp_wav: Path) -> tuple[float, float, int, float]:
            inc_synth_calls.append((prof.name, raw_text, seed))
            tmp_wav.write_bytes(b"RIFF-INC")
            return 1.1, 340.0, 24000, 0.5

        with contextlib.redirect_stdout(io.StringIO()):
            m_base_path = gen_mod.publish_generation(
                inc_cache,
                lambda gd: gen_mod.build_generation_manifest(
                    gd,
                    voice_cfg=custom_cfg,
                    model_id="m-inc",
                    codec_id="c-inc",
                    model_label="Irodori-TTS-v5-Small/model.safetensors",
                    synthesize_clip_fn=_inc_stub_synth,
                    phrases_map=non_tern_phrases,
                ),
                gen_id="20260101-000010",
            )
            assert len(inc_synth_calls) == 160
            base_manifest = json.loads(m_base_path.read_text("utf-8"))
            inc_synth_calls.clear()
            m_full_path = gen_mod.publish_generation(
                inc_cache,
                lambda gd: gen_mod.build_generation_manifest(
                    gd,
                    voice_cfg=custom_cfg,
                    model_id="m-inc",
                    codec_id="c-inc",
                    model_label="Irodori-TTS-v5-Small/model.safetensors",
                    synthesize_clip_fn=_inc_stub_synth,
                    existing_manifest=base_manifest,
                    reuse_existing=True,
                ),
                gen_id="20260101-000011",
            )
        assert len(inc_synth_calls) == 30, f"Expected exactly 30 newly synthesized tern:* clips, got {len(inc_synth_calls)}"
        assert all(vname == "custom_announcer" for vname, _, _ in inc_synth_calls), "All tern:* clips must use custom default_voice"
        full_manifest = json.loads(m_full_path.read_text("utf-8"))
        assert len(full_manifest) == 190
        tern_entries = [v for k, v in full_manifest.items() if k.startswith("tern:")]
        assert len(tern_entries) == 30 and all(e["voice"] == "custom_announcer" for e in tern_entries)

        # Explicit missing config must raise FileNotFoundError (never silently fall back)
        try:
            worker_mod.load_voice_config(bdir, explicit_path=bdir / "does_not_exist.json")
            raise AssertionError("Expected explicit missing voices config to raise FileNotFoundError")
        except FileNotFoundError:
            pass

        for bad_obj in (
            {"voices": {"bad": {"ref_wav": str(fake_ref), "style": "whisper soft tone"}}},
            {"voices": {"bad": {"ref_wav": 12345, "style": "Clear polite tone."}}},
            {"voices": {"bad": {"ref_wav": str(fake_ref), "style": ["not-a-str"]}}},
            {"voices": {"ok": {"ref_wav": str(fake_ref)}}, "voice_by_agent": []},
        ):
            bad_cfg = bdir / "bad_voices.json"
            bad_cfg.write_text(json.dumps(bad_obj), encoding="utf-8")
            try:
                worker_mod.load_voice_config(bdir, explicit_path=bad_cfg)
                raise AssertionError(f"Expected invalid voices config to raise ValueError: {bad_obj}")
            except ValueError:
                pass

    # MEDIUM-02: plistlib template renderer safely handles '&' and spaces in paths, single-pass substitution, and placeholder checks
    render_mod = load_module("render_plist", RENDER_PLIST_PY)
    matched_keys: set[str] = set()
    assert render_mod.substitute({"k": "__A__ and __B__"}, {"__A__": "__B__", "__B__": "expanded"}, matched_keys) == {
        "k": "__B__ and expanded"
    }
    assert matched_keys == {"__A__", "__B__"}, matched_keys
    try:
        render_mod.substitute({"k": "v"}, {})
        raise AssertionError("Empty placeholder mapping should raise ValueError")
    except ValueError:
        pass
    with tempfile.TemporaryDirectory(prefix="vn-plist-") as td:
        out_plist = Path(td) / "test.plist"
        special_base = "/tmp/a & b/__HOME__/voice notify"
        render_mod.render_plist(
            REPO / "config" / "com.local.voice-notify.plist.template",
            out_plist,
            {"__PREFIX__": "/tmp/bin & tools", "__BASE_DIR__": special_base, "__HOME__": "/tmp/home & user"},
        )
        subprocess.check_call(["plutil", "-lint", str(out_plist)], stdout=subprocess.DEVNULL)
        loaded_plist = plistlib.loads(out_plist.read_bytes())
        assert loaded_plist["ProgramArguments"][2] == special_base, loaded_plist

        unreplaced_tpl = Path(td) / "unreplaced.plist"
        unreplaced_tpl.write_bytes(plistlib.dumps({"Label": "__PREFIX__", "Extra": "__MISSING_TOKEN__"}))
        try:
            render_mod.render_plist(unreplaced_tpl, Path(td) / "out_unreplaced.plist", {"__PREFIX__": "/opt/bin"})
            raise AssertionError("Unreplaced placeholder should raise ValueError")
        except ValueError:
            pass

        unused_tpl = Path(td) / "unused.plist"
        unused_tpl.write_bytes(plistlib.dumps({"Label": "__PREFIX__"}))
        try:
            render_mod.render_plist(unused_tpl, Path(td) / "out_unused.plist", {"__PREFIX__": "/opt/bin", "__TYPO__": "/unused"})
            raise AssertionError("Unused placeholder key should raise ValueError")
        except ValueError:
            pass

        cli_plist = Path(td) / "cli_notts.plist"
        subprocess.check_call(
            [
                sys.executable,
                str(RENDER_PLIST_PY),
                "--append-program-arg=--no-tts",
                "--append-program-arg=--require-headphones",
                str(REPO / "config" / "com.local.voice-notify.plist.template"),
                str(cli_plist),
                "__PREFIX__=/opt/bin",
                "__BASE_DIR__=/tmp/vn",
                "__HOME__=/Users/demo",
            ]
        )
        subprocess.check_call(["plutil", "-lint", str(cli_plist)], stdout=subprocess.DEVNULL)
        cli_loaded = plistlib.loads(cli_plist.read_bytes())
        assert cli_loaded["ProgramArguments"][-2:] == ["--no-tts", "--require-headphones"], cli_loaded

    make_off = subprocess.check_output(["make", "-n", "-C", str(REPO), "install-agent", "RUNTIME_TTS=0 "], text=True)
    assert "--append-program-arg=--no-tts" in make_off, make_off
    assert "--append-program-arg=--require-headphones" not in make_off, make_off
    assert "launchctl disable" in make_off, make_off
    assert "com.local.voice-notify-tts.plist" in make_off, make_off

    make_on = subprocess.check_output(["make", "-n", "-C", str(REPO), "install-agent", "RUNTIME_TTS=1", "REQUIRE_HEADPHONES=1 "], text=True)
    assert "launchctl enable" in make_on, make_on
    assert "--append-program-arg=--no-tts" not in make_on, make_on
    assert "--append-program-arg=--require-headphones" in make_on, make_on

    make_default_route = subprocess.check_output(["make", "-n", "-C", str(REPO), "check-route"], text=True)
    assert "--require-headphones" not in make_default_route, make_default_route
    make_hp_route = subprocess.check_output(["make", "-n", "-C", str(REPO), "check-route", "REQUIRE_HEADPHONES=1"], text=True)
    assert "--require-headphones" in make_hp_route, make_hp_route

    # Cache key varies with codec_id, ref_wav, and duration_scale
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(b"1234")
        tmp_ref = Path(f.name)
    try:
        k1 = worker_mod.cache_key(model_id="m1", codec_id="c1", voice="default", ref_wav=str(tmp_ref), text="テスト", style="s", seed=101, duration_scale=1.0)
        k_codec = worker_mod.cache_key(model_id="m1", codec_id="c2", voice="default", ref_wav=str(tmp_ref), text="テスト", style="s", seed=101, duration_scale=1.0)
        k_ds = worker_mod.cache_key(model_id="m1", codec_id="c1", voice="default", ref_wav=str(tmp_ref), text="テスト", style="s", seed=101, duration_scale=1.10)
        assert k1 != k_codec, "cache_key did not vary with codec_id!"
        assert k1 != k_ds, "cache_key did not vary with duration_scale!"
        tmp_ref.write_bytes(b"12345678")
        k2 = worker_mod.cache_key(model_id="m1", codec_id="c1", voice="default", ref_wav=str(tmp_ref), text="テスト", style="s", seed=101, duration_scale=1.0)
        assert k1 != k2, "cache_key did not invalidate when reference WAV changed!"
    finally:
        tmp_ref.unlink(missing_ok=True)

    # Incremental cache reuse requires an identical input fingerprint (ref WAV, style, seed, model, codec)
    with tempfile.TemporaryDirectory(prefix="vn-reuse-") as td:
        clip = Path(td) / "clip.wav"
        clip.write_bytes(b"RIFF")
        entry = {"wav": str(clip), "f0_med_hz": 350.0, "fingerprint": "fp-a"}
        assert gen_mod.reusable_clip(entry, "fp-a") == clip
        assert gen_mod.reusable_clip(entry, "fp-b") is None, "Changed inputs must not reuse the old clip"
        assert gen_mod.reusable_clip({"wav": str(clip), "f0_med_hz": 350.0}, "fp-a") is None, "Legacy entries must be regenerated"
        assert gen_mod.reusable_clip({**entry, "f0_med_hz": 150.0}, "fp-a") is None
        assert gen_mod.reusable_clip({**entry, "wav": str(clip) + ".missing"}, "fp-a") is None

        # Targeted --reroll helpers: key validation, legacy clip preservation, and non-repeating seed advance
        valid_keys = {"claude:stop#0", "agy:stop#1", "codex:error#2"}
        assert gen_mod.parse_reroll_keys(["claude:stop#0, agy:stop#1", "codex:error#2"], valid_keys) == valid_keys
        try:
            gen_mod.parse_reroll_keys(["claude:stop#99"], valid_keys)
            raise AssertionError("Unknown --reroll key was not rejected!")
        except ValueError:
            pass
        legacy_ok = {"wav": str(clip), "f0_med_hz": 340.0, "voice": "youmiya", "text": "テスト", "seed": 108}
        assert gen_mod.reroll_preserved_clip(legacy_ok, expected_voice="youmiya", expected_text="テスト") == clip
        assert gen_mod.reroll_preserved_clip(legacy_ok, expected_voice="other", expected_text="テスト") is None
        assert gen_mod.reroll_preserved_clip(legacy_ok, expected_voice="youmiya", expected_text="別") is None
        assert gen_mod.reroll_preserved_clip({**legacy_ok, "f0_med_hz": 180.0}, expected_voice="youmiya", expected_text="テスト") is None
        assert gen_mod.reroll_start_seed(101, legacy_ok, 37) == 145
        assert gen_mod.reroll_start_seed(101, None, 37) == 138
        try:
            gen_mod.reroll_start_seed(101, legacy_ok, 0)
            raise AssertionError("Non-positive --seed-offset was not rejected!")
        except ValueError:
            pass

    # Cache eviction must NEVER delete paths outside cache/runtime, and startup reconciles orphans + perms
    with tempfile.TemporaryDirectory(prefix="vn-h3-") as td:
        base = Path(td) / "base"
        outside = Path(td) / "outside_secret.wav"
        outside.write_bytes(b"KEEP_ME")
        rt_dir = base / "cache" / "runtime"
        rt_dir.mkdir(parents=True)

        valid_k1 = "a" * 24
        valid_k2 = "b" * 24
        (rt_dir / f"{valid_k1}.wav").write_bytes(b"RIFF1")
        (rt_dir / f"{valid_k2}.wav").write_bytes(b"RIFF2")
        orphan = rt_dir / ("c" * 24 + ".wav")
        orphan.write_bytes(b"ORPHAN")
        stale_tmp = rt_dir / ("d" * 24 + ".tmp.wav")
        stale_tmp.write_bytes(b"TMP")

        poisoned_index = {
            valid_k1: {"wav": str(outside), "last_used_at": 1.0, "f0_med_hz": 350.0},
            valid_k2: {"wav": str(rt_dir / f"{valid_k2}.wav"), "last_used_at": 2.0, "f0_med_hz": 350.0},
            "../../outside_secret": {"wav": str(outside), "last_used_at": 0.5, "f0_med_hz": 350.0},
        }
        (rt_dir / "index.json").write_text(json.dumps(poisoned_index), encoding="utf-8")

        w = worker_mod.TTSWorker(
            base_dir=base,
            sock_path=base / "tts.sock",
            model_path="/nonexistent/model.safetensors",
            codec_path="/nonexistent/weights.pth",
            idle_unload_sec=60.0,
            preload=False,
            max_cache_items=1,
            init_storage=True,
        )
        assert outside.exists(), "Cache eviction deleted a file outside cache/runtime!"
        assert not (rt_dir / f"{valid_k1}.wav").exists(), "Oldest managed WAV should have been evicted"
        assert (rt_dir / f"{valid_k2}.wav").exists(), "Newest managed WAV should remain"
        assert not orphan.exists() and not stale_tmp.exists(), "Orphan/tmp WAVs should be reconciled on startup"
        assert (os.stat(rt_dir).st_mode & 0o777) == 0o700
        assert (os.stat(rt_dir / "index.json").st_mode & 0o777) == 0o600
        assert list(w._meta.keys()) == [valid_k2]

    # Idle unload timestamp initialized on preload AND on inference exception; NOT refreshed by disk cache hit
    with tempfile.TemporaryDirectory(prefix="vn-m9-") as td:
        base = Path(td)
        fake_ref = base / "ref.wav"
        fake_ref.write_bytes(b"RIFF")
        (base / "voices.json").write_text(
            json.dumps(
                {
                    "default_voice": "default",
                    "voice_by_agent": {"claude": "default"},
                    "voices": {"default": {"ref_wav": str(fake_ref), "style": worker_mod.DEFAULT_STYLE_CAPTION, "duration_scale": 1.1, "seed": 101}},
                }
            ),
            encoding="utf-8",
        )
        w = worker_mod.TTSWorker(
            base_dir=base,
            sock_path=base / "tts.sock",
            model_path="/nonexistent/model.safetensors",
            codec_path="/nonexistent/weights.pth",
            idle_unload_sec=0.05,
            preload=False,
            init_storage=True,
        )

        class DummyRT:
            def __init__(self, should_fail=False):
                self.unloaded = False
                self.should_fail = should_fail

            def synthesize(self, _req):
                if self.should_fail:
                    raise RuntimeError("boom")
                raise RuntimeError("unused")

            def unload(self):
                self.unloaded = True

        # Case 1: preload sets monotonic timestamp and unloads after idle_unload_sec
        rt1 = DummyRT()
        w._rt = rt1
        w._model_last_used = time.monotonic() - 0.1
        assert w._maybe_idle_unload_once() is True and rt1.unloaded and w._rt is None

        # Case 2: disk cache hit does NOT refresh _model_last_used
        k_hit = worker_mod.cache_key(
            model_id=w.model_id,
            codec_id=w.codec_id,
            voice="default",
            ref_wav=str(fake_ref),
            text="キャッシュテスト。",
            style=worker_mod.DEFAULT_STYLE_CAPTION,
            seed=101,
            duration_scale=1.10,
        )
        (w.cache_dir / f"{k_hit}.wav").write_bytes(b"RIFF")
        w._meta[k_hit] = {"wav": str(w.cache_dir / f"{k_hit}.wav"), "f0_med_hz": 350.0, "duration_s": 1.0, "last_used_at": time.time()}
        rt2 = DummyRT()
        w._rt = rt2
        old_stamp = time.monotonic() - 10.0
        w._model_last_used = old_stamp
        res_hit = w.synthesize({"agent": "claude", "event": "stop", "text": "キャッシュテスト。"})
        assert res_hit["status"] == "ok" and res_hit["cache_hit"] is True
        assert w._model_last_used == old_stamp, "Disk cache hit must not refresh _model_last_used!"
        assert w._maybe_idle_unload_once() is True and rt2.unloaded

        # Case 3: exception during inference still stamps _model_last_used so watchdog unloads
        rt3 = DummyRT(should_fail=True)
        w._ensure_runtime = lambda: (setattr(w, "_rt", rt3), setattr(w, "_model_last_used", 0.0))[0] or 0.0
        res_err = w.synthesize({"agent": "claude", "event": "stop", "text": "失敗テスト。"})
        assert res_err["status"] == "error" and w._model_last_used > 0.0
        time.sleep(0.07)
        assert w._maybe_idle_unload_once() is True and rt3.unloaded

    # Missing ref_wav returns clean error without loading MPS
    with tempfile.TemporaryDirectory(prefix="vn-noref-") as td:
        base = Path(td)
        w = worker_mod.TTSWorker(
            base_dir=base,
            sock_path=base / "tts.sock",
            model_path="/nonexistent/model.safetensors",
            codec_path="/nonexistent/weights.pth",
            idle_unload_sec=60.0,
            preload=False,
            init_storage=True,
        )
        res_noref = w.synthesize({"agent": "claude", "event": "stop", "text": "テスト。"})
        assert res_noref["status"] == "error" and res_noref["error"].startswith("missing_ref_wav:"), res_noref

    # A model *directory* selects the MLX backend: own module list, codec inside the directory, ref-latent files kept apart from WAVs
    with tempfile.TemporaryDirectory(prefix="vn-mlx-") as td:
        base = Path(td)
        mlx_dir = base / "models" / "Irodori-mlx"
        (mlx_dir / "dacvae").mkdir(parents=True)
        (mlx_dir / "model.safetensors").write_bytes(b"W1")
        mlx_ref = base / "ref.wav"
        mlx_ref.write_bytes(b"RIFF")
        (base / "voices.json").write_text(json.dumps({"voices": {"default": {"ref_wav": str(mlx_ref)}}}), encoding="utf-8")

        def make_mlx_worker():
            return worker_mod.TTSWorker(
                base_dir=base,
                sock_path=base / "tts.sock",
                model_path=str(mlx_dir),
                codec_path="/nonexistent/weights.pth",
                idle_unload_sec=60.0,
                preload=False,
                init_storage=True,
            )

        w = make_mlx_worker()
        problems = w._synth_problems()
        assert w.model_label == "Irodori-mlx/model.safetensors", w.model_label
        assert "missing_model" not in problems and "missing_codec" in problems, problems
        assert not {"missing_module:torch", "missing_module:irodori_tts"} & set(problems), problems
        (mlx_dir / "dacvae" / "model.safetensors").write_bytes(b"C1")
        assert "missing_codec" not in w._synth_problems()

        # In-place weight replacement must change the runtime cache identity
        old_model_id = w.model_id
        (mlx_dir / "model.safetensors").write_bytes(b"W2-longer")
        w = make_mlx_worker()
        assert w.model_id != old_model_id

        # Encoded reference is keyed by reference + codec content and survives startup reconciliation, while ref-*.tmp is cleaned
        lat = w._ref_latent_path(str(mlx_ref))
        assert lat.parent == w.cache_dir and lat.suffix == ".npy"
        lat.write_bytes(b"LATENT")
        stale_ref_tmp = w.cache_dir / "ref-stale.tmp"
        stale_ref_tmp.write_bytes(b"STALE")
        assert make_mlx_worker()._ref_latent_path(str(mlx_ref)) == lat and lat.exists()
        assert not stale_ref_tmp.exists(), "Stale ref-*.tmp should be cleaned on startup"
        mlx_ref.write_bytes(b"RIFF-changed")
        assert w._ref_latent_path(str(mlx_ref)) != lat

        # resolve_model_path("auto") accepts an MLX model directory in VOICE_NOTIFY_MODEL
        prev_model_env = os.environ.get("VOICE_NOTIFY_MODEL")
        os.environ["VOICE_NOTIFY_MODEL"] = str(mlx_dir)
        try:
            assert worker_mod.resolve_model_path("auto", base_dir=base) == str(mlx_dir)
        finally:
            if prev_model_env is None:
                os.environ.pop("VOICE_NOTIFY_MODEL", None)
            else:
                os.environ["VOICE_NOTIFY_MODEL"] = prev_model_env

    # Stdlib-only stubbed TTSWorker cache-miss QA retry, disk cache hit, unload op, and post-load disconnect abort
    with tempfile.TemporaryDirectory(prefix="vn-synthstub-") as td:
        base = Path(td)
        fake_ref = base / "ref.wav"
        fake_ref.write_bytes(b"RIFF-REF")
        (base / "voices.json").write_text(
            json.dumps(
                {
                    "default_voice": "default",
                    "voice_by_agent": {"claude": "default"},
                    "voices": {
                        "default": {
                            "ref_wav": str(fake_ref),
                            "style": worker_mod.DEFAULT_STYLE_CAPTION,
                            "duration_scale": 1.1,
                            "seed": 101,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        w = worker_mod.TTSWorker(
            base_dir=base,
            sock_path=base / "tts.sock",
            model_path="/nonexistent/model.safetensors",
            codec_path="/nonexistent/weights.pth",
            idle_unload_sec=60.0,
            preload=False,
            init_storage=True,
        )

        class _StubSF:
            @staticmethod
            def write(path: str, _arr, _sr: int) -> None:
                Path(path).write_bytes(b"RIFF-STUB")

        infer_seeds: list[int] = []
        w._sf = _StubSF()
        w._librosa = object()
        w._np = object()
        w._ensure_runtime = lambda: 0.0

        def _stub_infer(*, text: str, ref_wav: str, style: str, duration_scale: float, seed: int):
            infer_seeds.append(seed)
            return [0.2] * 24000, 24000

        w._infer = _stub_infer
        orig_measure = worker_mod.measure_f0_and_normalize
        try:
            def _stub_measure(_arr, _sr, _librosa, _np):
                if len(infer_seeds) == 1:
                    return 120.0, [0.2] * 24000, 0.4  # attempt 0 fails F0 gate
                return 350.0, [0.2] * 24000, 0.4

            worker_mod.measure_f0_and_normalize = _stub_measure
            res1 = w.synthesize({"agent": "claude", "event": "stop", "text": "スタブ合成テスト。"})
            assert res1["status"] == "ok" and res1["cache_hit"] is False, res1
            assert infer_seeds == [101, 102], infer_seeds
            out_wav = Path(res1["wav"])
            assert out_wav.is_file() and out_wav.parent == w.cache_dir
            assert (os.stat(out_wav).st_mode & 0o777) == 0o600
            idx_data = json.loads((w.cache_dir / "index.json").read_text("utf-8"))
            assert out_wav.stem in idx_data

            # Identical second synthesize hits disk cache without calling _infer again
            res2 = w.synthesize({"agent": "claude", "event": "stop", "text": "スタブ合成テスト。"})
            assert res2["status"] == "ok" and res2["cache_hit"] is True and infer_seeds == [101, 102], res2

            # op == "unload" invokes _unload_runtime via handle_conn
            unloaded: list[bool] = []
            w._unload_runtime = lambda: unloaded.append(True)
            c_u, s_u = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c_u.sendall(b'{"op":"unload"}\n')
                w._conn_sem.acquire()
                w.handle_conn(s_u)
                u_resp = json.loads(c_u.recv(4096).decode("utf-8"))
                assert u_resp == {"status": "ok", "loaded": False} and unloaded == [True], (u_resp, unloaded)
            finally:
                c_u.close()

            # Client disconnect during _ensure_runtime() aborts before calling _infer()
            c_d, s_d = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                infer_seeds.clear()

                def _ensure_then_disconnect() -> float:
                    c_d.close()
                    return 0.0

                w._ensure_runtime = _ensure_then_disconnect
                res_d = w.synthesize({"agent": "claude", "event": "stop", "text": "切断テスト。"}, conn=s_d)
                assert res_d == {"status": "error", "error": "client_disconnected"}, res_d
                assert infer_seeds == [], f"Disconnected client should not run _infer: {infer_seeds}"
            finally:
                c_d.close()
                s_d.close()
        finally:
            worker_mod.measure_f0_and_normalize = orig_measure

    # Immutable generation publish leaves previous manifest & WAVs completely intact on mid-batch failure
    with tempfile.TemporaryDirectory(prefix="vn-m7-") as td:
        cdir = Path(td) / "cache"

        def build_gen1(gdir: Path) -> dict[str, dict]:
            wav = gdir / "clip.wav"
            wav.write_bytes(b"GEN1_WAV")
            return {"claude:stop#0": {"wav": str(wav), "f0_med_hz": 350.0}}

        mpath = gen_mod.publish_generation(cdir, build_gen1, gen_id="20260101-000001")
        gen1_manifest = json.loads(mpath.read_text("utf-8"))
        gen1_wav = Path(gen1_manifest["claude:stop#0"]["wav"])
        assert gen1_wav.read_bytes() == b"GEN1_WAV"

        def build_gen2_fail(gdir: Path) -> dict[str, dict]:
            (gdir / "clip.wav").write_bytes(b"PARTIAL_BAD")
            raise RuntimeError("simulated crash at clip 60/100")

        failed = False
        try:
            gen_mod.publish_generation(cdir, build_gen2_fail, gen_id="20260101-000002")
        except RuntimeError:
            failed = True
        assert failed
        assert json.loads(mpath.read_text("utf-8")) == gen1_manifest
        assert gen1_wav.read_bytes() == b"GEN1_WAV"
        assert not (cdir / "generations" / "20260101-000002").exists(), "Failed staging generation should be cleaned up"

    # End-to-end build_generation_manifest: QA-retried & rerolled fingerprints, reuse, ref invalidation, mixed-model guard
    with tempfile.TemporaryDirectory(prefix="vn-gencache-") as td:
        base = Path(td)
        cdir = base / "cache"
        ref_wav = base / "ref.wav"
        ref_wav.write_bytes(b"RIFF-REF-1")
        (base / "voices.json").write_text(
            json.dumps(
                {
                    "default_voice": "default",
                    "voice_by_agent": {"claude": "default"},
                    "voices": {
                        "default": {
                            "ref_wav": str(ref_wav),
                            "style": "Clear polite announcer tone.",
                            "duration_scale": 1.1,
                            "seed": 101,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        vcfg = worker_mod.load_voice_config(base)
        prof = vcfg.resolve_voice("claude")
        assert prof is not None
        mini_phrases = {("claude", "stop"): ["クロードの作業が完了しました。", "クロードのタスクが終わりました。"]}
        synth_calls: list[tuple[str, int]] = []

        def stub_synth(raw_text: str, _prof, seed: int, tmp_wav: Path) -> tuple[float, float, int, float]:
            synth_calls.append((raw_text, seed))
            if raw_text == mini_phrases[("claude", "stop")][0] and seed == 101:
                return 1.2, 150.0, 24000, 0.5  # QA fail on attempt 0 -> retry at seed 102
            tmp_wav.write_bytes(f"RIFF-{seed}".encode("utf-8"))
            return 1.2, 345.0, 24000, 0.5

        mpath = gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-rf24",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small/model.safetensors",
                synthesize_clip_fn=stub_synth,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000001",
        )
        m1 = json.loads(mpath.read_text("utf-8"))
        assert m1["claude:stop#0"]["seed"] == 102, m1["claude:stop#0"]
        expected_fp0 = worker_mod.cache_key(
            model_id="m-rf24",
            codec_id="c-v1",
            voice=prof.name,
            ref_wav=prof.ref_wav,
            text=mini_phrases[("claude", "stop")][0],
            style=prof.style,
            seed=102,
            duration_scale=prof.duration_scale,
        )
        default_fp0 = worker_mod.cache_key(
            model_id="m-rf24",
            codec_id="c-v1",
            voice=prof.name,
            ref_wav=prof.ref_wav,
            text=mini_phrases[("claude", "stop")][0],
            style=prof.style,
            seed=101,
            duration_scale=prof.duration_scale,
        )
        assert m1["claude:stop#0"]["fingerprint"] == expected_fp0 and expected_fp0 != default_fp0

        # Subsequent --reuse-existing must reuse QA-retried clip with 0 synthesis calls
        synth_calls.clear()
        mpath = gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-rf24",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small/model.safetensors",
                synthesize_clip_fn=stub_synth,
                existing_manifest=m1,
                reuse_existing=True,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000002",
        )
        assert len(synth_calls) == 0, f"Expected 0 synth calls on unchanged reuse, got {synth_calls}"
        m2 = json.loads(mpath.read_text("utf-8"))

        # Targeted --reroll on claude:stop#1 advances seed by >= 37, updates fingerprint, and is reusable
        synth_calls.clear()
        mpath = gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-rf24",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small/model.safetensors",
                synthesize_clip_fn=stub_synth,
                existing_manifest=m2,
                reroll_keys={"claude:stop#1"},
                seed_offset=37,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000003",
        )
        assert len(synth_calls) == 1 and synth_calls[0][1] == 108 + 37, synth_calls
        m3 = json.loads(mpath.read_text("utf-8"))
        assert m3["claude:stop#1"]["seed"] == 145
        expected_fp1 = worker_mod.cache_key(
            model_id="m-rf24",
            codec_id="c-v1",
            voice=prof.name,
            ref_wav=prof.ref_wav,
            text=mini_phrases[("claude", "stop")][1],
            style=prof.style,
            seed=145,
            duration_scale=prof.duration_scale,
        )
        assert m3["claude:stop#1"]["fingerprint"] == expected_fp1

        synth_calls.clear()
        mpath = gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-rf24",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small/model.safetensors",
                synthesize_clip_fn=stub_synth,
                existing_manifest=m3,
                reuse_existing=True,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000004",
        )
        assert len(synth_calls) == 0, f"Expected 0 synth calls after reroll reuse, got {synth_calls}"
        m4 = json.loads(mpath.read_text("utf-8"))

        # Modifying ref_wav must invalidate all clips on --reuse-existing
        ref_wav.write_bytes(b"RIFF-REF-2-CHANGED")
        synth_calls.clear()
        gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-rf24",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small/model.safetensors",
                synthesize_clip_fn=stub_synth,
                existing_manifest=m4,
                reuse_existing=True,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000005",
        )
        # claude:stop#0 attempts 101 (QA fail) + 102 (pass), claude:stop#1 attempts 108 (pass) = 3 calls
        assert len(synth_calls) == 3, synth_calls

        # Offline/legacy manifest (different model, no fingerprint): mixed-model reroll refused unless --allow-mixed-pool
        legacy_m = {
            k: {**{ek: ev for ek, ev in v.items() if ek not in ("fingerprint", "config_fingerprint")}, "model": "Offline-RF24"}
            for k, v in json.loads(mpath.read_text("utf-8")).items()
        }
        mixed_blocked = False
        try:
            gen_mod.publish_generation(
                cdir,
                lambda gd: gen_mod.build_generation_manifest(
                    gd,
                    voice_cfg=vcfg,
                    model_id="m-local",
                    codec_id="c-v1",
                    model_label="Irodori-TTS-v5-Small-MF/model.safetensors",
                    synthesize_clip_fn=stub_synth,
                    existing_manifest=legacy_m,
                    reroll_keys={"claude:stop#1"},
                    allow_mixed_pool=False,
                    phrases_map=mini_phrases,
                ),
                gen_id="20260101-000006",
            )
        except RuntimeError:
            mixed_blocked = True
        assert mixed_blocked, "Mixed-model --reroll must fail without --allow-mixed-pool"
        assert not (cdir / "generations" / "20260101-000006").exists()

        mpath = gen_mod.publish_generation(
            cdir,
            lambda gd: gen_mod.build_generation_manifest(
                gd,
                voice_cfg=vcfg,
                model_id="m-local",
                codec_id="c-v1",
                model_label="Irodori-TTS-v5-Small-MF/model.safetensors",
                synthesize_clip_fn=stub_synth,
                existing_manifest=legacy_m,
                reroll_keys={"claude:stop#1"},
                allow_mixed_pool=True,
                phrases_map=mini_phrases,
            ),
            gen_id="20260101-000007",
        )
        m_mixed = json.loads(mpath.read_text("utf-8"))
        assert "fingerprint" not in m_mixed["claude:stop#0"], "Preserved legacy clip must not get a forged fingerprint"
        assert m_mixed["claude:stop#1"]["model"] == "Irodori-TTS-v5-Small-MF/model.safetensors"

    # Backup manifest protection, rollback-aware pruning, and single-writer flock in publish_generation
    with tempfile.TemporaryDirectory(prefix="vn-prune-") as td:
        cdir = Path(td) / "cache"

        def make_gen(label: str):
            def _b(gd: Path) -> dict[str, dict]:
                w = gd / "clip.wav"
                w.write_bytes(label.encode("utf-8"))
                return {"claude:stop#0": {"wav": str(w), "f0_med_hz": 350.0}}

            return _b

        mpath = gen_mod.publish_generation(cdir, make_gen("G1"), gen_id="20260101-000001")
        bak_path = cdir / "manifest.mf.bak.json"
        shutil.copy2(mpath, bak_path)
        gen_mod.publish_generation(cdir, make_gen("G2"), gen_id="20260101-000002")
        gen_mod.publish_generation(cdir, make_gen("G3"), gen_id="20260101-000003")
        gen_mod.publish_generation(cdir, make_gen("G4"), gen_id="20260101-000004")

        gens = cdir / "generations"
        assert (gens / "20260101-000001").is_dir(), "Backup manifest generation G1 must survive pruning"
        assert not (gens / "20260101-000002").exists(), "Stale unreferenced generation G2 should be pruned"
        assert (gens / "20260101-000003").is_dir(), "Previous active generation G3 should be kept"
        assert (gens / "20260101-000004").is_dir(), "Current generation G4 should be kept"

        # Simulate rollback of manifest.json back to G1, then publish G5: G1 and G5 survive while G4 is pruned
        shutil.copy2(bak_path, mpath)
        gen_mod.publish_generation(cdir, make_gen("G5"), gen_id="20260101-000005")
        assert (gens / "20260101-000001").is_dir(), "Rolled-back generation G1 must survive pruning"
        assert (gens / "20260101-000005").is_dir(), "New generation G5 must exist"
        assert not (gens / "20260101-000004").exists(), "Superseded pre-rollback generation G4 should be pruned"

        # Single-writer flock rejects concurrent publish_generation
        lock_fd = os.open(str(cdir / ".generate-cache.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_blocked = False
            try:
                gen_mod.publish_generation(cdir, make_gen("G6"), gen_id="20260101-000006")
            except RuntimeError:
                lock_blocked = True
            assert lock_blocked, "Concurrent publish_generation must fail when .generate-cache.lock is held"
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


def check_real_tts_worker_ipc() -> None:
    """Spawn real scripts/tts_worker.py (without loading MPS) to verify 0600 socket, framing, flock, schema."""
    with tempfile.TemporaryDirectory(prefix="vn-rtw-") as td:
        base = Path(td)
        sock = base / "tts.sock"
        proc = subprocess.Popen(
            [sys.executable, str(WORKER_PY), "--base-dir", str(base), "--model", "/nonexistent/model.safetensors", "--idle-unload-sec", "60"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if sock.exists():
                    break
                time.sleep(0.05)
            assert sock.exists(), "Real tts_worker.py socket did not appear"
            assert (os.stat(sock).st_mode & 0o777) == 0o600, "Real tts.sock must be 0600"
            assert (os.stat(base).st_mode & 0o777) == 0o700, "tts_worker base_dir must be 0700"

            pong = send_uds(str(sock), {"op": "ping"})
            assert pong["status"] == "ok" and pong["loaded"] is False and pong["default_voice"] == "default", pong
            # ping stays "ok" (static clips still work) but must report that synthesis cannot run
            assert pong["synth_ready"] is False, pong
            assert {"missing_model", "missing_codec", "missing_ref_wav:default"} <= set(pong["synth_problems"]), pong

            # 0-byte connect+close (self-probe) closes quietly without disrupting subsequent pings
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe_cli:
                probe_cli.settimeout(1.0)
                probe_cli.connect(str(sock))
            assert send_uds(str(sock), {"op": "ping"})["status"] == "ok"

            # Fragmented JSONL frame succeeds; non-empty incomplete/oversized still rejected
            frag_raw = send_uds_raw(str(sock), b'{"op": "ping"}\n', chunk_size=3, delay=0.01)
            assert json.loads(frag_raw.decode("utf-8"))["status"] == "ok"
            inc_raw = send_uds_raw(str(sock), b'{"op":"ping"}')
            assert json.loads(inc_raw.decode("utf-8"))["status"] == "incomplete_frame", inc_raw
            big_raw = send_uds_raw(str(sock), b'{"op":"ping","pad":"' + (b"x" * 20_000) + b'"}\n')
            assert json.loads(big_raw.decode("utf-8"))["status"] == "frame_too_large", big_raw

            # Strict request validation
            bad_cases = [
                b"[1, 2, 3]\n",
                b'{"op":"exec"}\n',
                b'{"op":"synthesize","voice":"evil_voice"}\n',
                b'{"op":"synthesize","style":"whisper male"}\n',
                b'{"op":"synthesize","style":"whispering tone"}\n',
                b'{"op":"synthesize","text":"[whisper] <sigh>"}\n',
                b'{"op":"synthesize","duration_scale":9.5}\n',
                b'{"op":"synthesize","duration_scale":true}\n',
                b'{"op":"synthesize","seed":"abc"}\n',
            ]
            for raw_req in bad_cases:
                resp = json.loads(send_uds_raw(str(sock), raw_req).decode("utf-8"))
                assert resp["status"] == "bad_request", f"Expected bad_request for {raw_req!r}, got {resp}"

            # HIGH-02: second worker instance fails on flock BEFORE touching shared cache/tmp files!
            rt_dir = base / "cache" / "runtime"
            in_progress_tmp = rt_dir / ("f" * 24 + ".tmp.wav")
            active_unindexed = rt_dir / ("e" * 24 + ".wav")
            in_progress_tmp.write_bytes(b"IN_PROGRESS_TMP")
            active_unindexed.write_bytes(b"ACTIVE_WAV")

            dup = subprocess.run(
                [sys.executable, str(WORKER_PY), "--base-dir", str(base), "--model", "/nonexistent/model.safetensors"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=3.0,
            )
            assert dup.returncode != 0, "Duplicate tts_worker instance should have been blocked by flock!"
            assert in_progress_tmp.read_bytes() == b"IN_PROGRESS_TMP", "HIGH-02 VIOLATION: duplicate worker deleted .tmp.wav before acquiring flock!"
            assert active_unindexed.read_bytes() == b"ACTIVE_WAV", "HIGH-02 VIOLATION: duplicate worker deleted unindexed WAV before acquiring flock!"
            assert send_uds(str(sock), {"op": "ping"})["status"] == "ok", "First tts_worker socket was disrupted!"

            # MEDIUM-01: check_sockets.py rejects non-0600 socket permissions and accepts 0600
            check_mod = load_module("check_sockets", CHECK_SOCKS_PY)
            os.chmod(sock, 0o644)
            assert check_mod.check_one("tts", sock, {"op": "ping"}, wait_sec=0.0) is False, "check_sockets must reject 0644 socket!"
            os.chmod(sock, 0o600)
            assert check_mod.check_one("tts", sock, {"op": "ping"}, wait_sec=0.0) is True, "check_sockets must accept 0600 healthy socket!"

            # Hardened check_sockets: missing synth_problems never raises KeyError, and --no-tts warns on stale tts.sock
            with tempfile.TemporaryDirectory(prefix="vn-cs-") as cs_td:
                cs_base = Path(cs_td)
                mock_tts_sock = cs_base / "mock_tts.sock"
                mock_notify_sock = cs_base / "notify.sock"
                (cs_base / "tts.sock").write_text("stale", encoding="utf-8")

                def _serve_once(sock_file: Path, reply_bytes: bytes) -> tuple[socket.socket, threading.Thread]:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.bind(str(sock_file))
                    os.chmod(sock_file, 0o600)
                    s.listen(2)
                    s.settimeout(3.0)

                    def _run() -> None:
                        try:
                            conn, _ = s.accept()
                            with conn:
                                conn.settimeout(2.0)
                                _ = conn.recv(4096)
                                conn.sendall(reply_bytes)
                        except OSError:
                            pass
                        finally:
                            s.close()

                    t = threading.Thread(target=_run, daemon=True)
                    t.start()
                    return s, t

                _s1, t1 = _serve_once(mock_tts_sock, b'{"status":"ok","synth_ready":false}\n')
                assert check_mod.check_one("tts", mock_tts_sock, {"op": "ping"}, wait_sec=0.0) is True
                t1.join(timeout=2.0)

                _s2, t2 = _serve_once(mock_notify_sock, b'{"status":"ok"}\n')
                cs_res = subprocess.run(
                    [sys.executable, str(CHECK_SOCKS_PY), "--base-dir", str(cs_base), "--no-tts"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                )
                t2.join(timeout=2.0)
                assert cs_res.returncode == 0, cs_res.stderr
                assert "[WARN] tts: --no-tts" in cs_res.stderr, cs_res.stderr
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def check_prod_daemon_security_and_locks() -> None:
    """Verify production rejects sim_route, daemon flock, and non-socket unlink refusal."""
    with tempfile.TemporaryDirectory(prefix="vn-prod-") as td:
        base = Path(td)
        sock = base / "notify.sock"
        log_path = base / "logs" / "daemon.jsonl"

        sock.write_text("NOT_A_SOCKET", encoding="utf-8")
        bad_start = subprocess.run(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3.0,
        )
        assert bad_start.returncode != 0, "Daemon should refuse to unlink regular file at sockPath!"
        assert sock.read_text("utf-8") == "NOT_A_SOCKET"
        sock.unlink()

        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                if sock.exists():
                    break
                time.sleep(0.05)
            assert sock.exists(), "Prod daemon socket did not appear"

            ping = send_uds(str(sock), {"agent": "claude", "event": "ping"})
            assert ping["allow_sim_route"] is False and ping["require_headphones"] is False and "mic_state" in ping

            r1 = send_uds(str(sock), {"agent": "claude", "event": "stop", "session": "h1-a", "sim_route": "airpods_ok", "dry_run": False})
            r2 = send_uds(str(sock), {"agent": "claude", "event": "stop", "session": "h1-b", "sim_route_post": "airpods_ok", "dry_run": True})
            assert r1["status"] == "sim_route_disabled", r1
            assert r2["status"] == "sim_route_disabled", r2
            rows = wait_for_log(
                log_path,
                lambda rs: sum(1 for r in rs if r.get("action") == "sim_route_rejected") >= 2,
                desc="sim_route_rejected logs",
            )
            assert not any(r.get("action") in ("played", "dry_run_play") for r in rows)
            assert (os.stat(base).st_mode & 0o777) == 0o700, "daemon base_dir must be 0700"

            # POSIX log writer must re-tighten 0644 daemon.jsonl back to 0600 on next write
            os.chmod(log_path, 0o644)
            assert send_uds(str(sock), {"agent": "claude", "event": "stop", "session": "h1-perm", "sim_route": "airpods_ok"})["status"] == "sim_route_disabled"
            wait_for_log(
                log_path,
                lambda rs: sum(1 for r in rs if r.get("action") == "sim_route_rejected") >= 3,
                desc="sim_route_rejected tighten log perms",
            )
            assert (os.stat(log_path).st_mode & 0o777) == 0o600, "daemon.jsonl must be tightened back to 0600 on write"

            # Symlinked daemon.jsonl must be ignored via O_NOFOLLOW without modifying target or crashing daemon
            outside_target = base / "outside_target.txt"
            outside_target.write_text("UNTOUCHED", encoding="utf-8")
            log_path.unlink()
            log_path.symlink_to(outside_target)
            assert send_uds(str(sock), {"agent": "claude", "event": "stop", "session": "h1-sym", "sim_route": "airpods_ok"})["status"] == "sim_route_disabled"
            time.sleep(0.15)
            assert outside_target.read_text("utf-8") == "UNTOUCHED", "Daemon followed symlinked daemon.jsonl!"
            assert send_uds(str(sock), {"agent": "claude", "event": "ping"})["status"] == "ok", "Daemon crashed on symlinked daemon.jsonl!"

            dup = subprocess.run(
                [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=3.0,
            )
            assert dup.returncode != 0, "Duplicate voice-notifyd should be blocked by flock!"
            assert send_uds(str(sock), {"agent": "claude", "event": "ping"})["status"] == "ok"
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def check_lost_socket_exits_nonzero() -> None:
    """Both services must exit non-zero (so launchd restarts them) once their socket path is unreachable."""
    with tempfile.TemporaryDirectory(prefix="vn-lost-") as td:
        base = Path(td)
        procs = {
            base / "notify.sock": subprocess.Popen([str(DAEMON_BIN), "--base-dir", str(base), "--no-tts"], stderr=subprocess.DEVNULL),
            base / "tts.sock": subprocess.Popen(
                [sys.executable, str(WORKER_PY), "--base-dir", str(base), "--model", "/nonexistent/model.safetensors"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ),
        }
        try:
            for sock in procs:
                for _ in range(60):
                    if sock.exists():
                        break
                    time.sleep(0.05)
                assert sock.exists(), f"{sock.name} did not appear"
            time.sleep(2.5)  # at least one successful probe must not stop a healthy service
            for sock, proc in procs.items():
                assert proc.poll() is None, f"Healthy service for {sock.name} exited"
                sock.unlink()
            for sock, proc in procs.items():
                assert proc.wait(timeout=12.0) != 0, f"Service for {sock.name} must exit non-zero after losing its socket"
        finally:
            for proc in procs.values():
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)


def check_claude_voice_summary() -> None:
    """Drive the Claude Code summary mod with a fake engine; needs a node that strips TypeScript types."""
    node = shutil.which("node")
    if not node or subprocess.run([node, "-p", "process.features.typescript"], capture_output=True, text=True).stdout.strip() != "strip":
        if os.environ.get("STRICT_TESTS") == "1":
            raise AssertionError("STRICT_TESTS=1: node >= 22.18 is required for voice-summary tests")
        print("[SKIP] Claude voice-summary mod (needs node >= 22.18)")
        return
    mod = REPO / "integrations" / "claude-voice-summary" / "hooks" / "register.ts"
    with tempfile.TemporaryDirectory(prefix="vn-sum-") as td_sum:
        tts_sock_path = Path(td_sum) / "tts.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(tts_sock_path))
            os.chmod(tts_sock_path, 0o600)
            driver = (
                "import { clip, describe, hasSecret, register, spoken } from "
                + json.dumps(mod.as_uri())
                + ";\nconst DEFAULT_BASE_DIR = "
                + json.dumps(td_sum)
                + r""";
import assert from "node:assert/strict";

assert.equal(spoken("PRをmainにpushしました。。"), "プルリクエストをメインにプッシュしました。");
assert.equal(spoken("omarchyの作業が完了。", { omarchy: "オマーチー" }), "オマーチーの作業が完了。");
assert.equal(spoken("Kubernetesを更新しました。"), undefined);
assert.equal(spoken("あ".repeat(121)), undefined);
assert.equal(spoken(" 。"), undefined);
const long = clip("始" + "x".repeat(9000) + "终");
assert.ok(long.length < 6100 && long.startsWith("始") && long.endsWith("终"));
for (const s of [
  "token: abcd1234",
  "ghp_" + "a".repeat(30),
  "github_pat_" + "a".repeat(24),
  "hf_" + "b".repeat(24),
  "ASIA" + "A".repeat(16),
  "AIza" + "c".repeat(32),
  "xoxb-" + "d".repeat(20),
  "npm_" + "e".repeat(24),
  "pypi-" + "f".repeat(24),
  "AWS_SECRET_ACCESS_KEY=" + "z".repeat(12),
  "PRIVATE_KEY=" + "p".repeat(12),
  "Authorization: Bearer " + "t".repeat(20),
  "curl --api-key " + "k".repeat(12),
  "https://user:pass1234@example.com/api",
  "验证码 482913",
  '"api_key": "zzzzzz"',
]) assert.ok(hasSecret(s), s);
for (const s of ["超时已修复，测试通过。", "密钥出现在启动参数里，建议更换。", "used 1200 tokens"]) assert.ok(!hasSecret(s), s);
assert.match(describe("AskUserQuestion", { questions: [{ question: "装吗？", options: [{ label: "装" }, { label: "不装" }] }] }), /装吗？ 选项：装；不装/);

async function session({ reply, interactive = true, entrypoint = "cli", baseDir = DEFAULT_BASE_DIR, kanaRaw, cwd = "/w/p", hookBin } = {}) {
  const hooks = {};
  const env = {
    HOME: "/h",
    CLAUDE_CODE_ENTRYPOINT: entrypoint,
    ...(baseDir !== undefined ? { VOICE_NOTIFY_BASE_DIR: baseDir } : {}),
    ...(hookBin !== undefined ? { VOICE_NOTIFY_HOOK_BIN: hookBin } : {}),
  };
  const sent = [], asked = [], timers = [];
  register((name, fn) => { hooks[name] = fn; });
  const $ = {
    env: { get: async k => env[k], set: async (k, v) => { env[k] = v; return {}; } },
    fs: { read: async (p) => { if (kanaRaw !== undefined && p.endsWith("/kana.json")) return kanaRaw; throw new Error("absent"); } },
    clock: { after: (_, fn) => { timers.push(fn); } },
    session: { id: async () => "s", cwd: async () => cwd },
    process: { run: async (argv, init) => { sent.push({ argv, init }); return { exitCode: 0 }; } },
    model: { complete: async (req, opt) => { asked.push(req); return reply(req, opt); } },
  };
  const fire = async (name, e, result = {}) => hooks[name]($, { session_id: "s", cwd, ...e }, async () => result);
  const settle = async () => { for (const fn of timers.splice(0)) fn(); await new Promise(r => setTimeout(r, 10)); };
  await fire("session.start", { isInteractive: interactive });
  return { env, sent, asked, fire, settle };
}
const says = (speak, ja) => async () => ({ isAnswered: true, text: JSON.stringify({ speak, ja }) });
const texts = s => s.sent.map(x => [x.argv[x.argv.indexOf("--event") + 1], x.argv.includes("--text") ? x.argv.at(-1) : null]);

let s = await session({ reply: says(true, "テストは通りました。"), hookBin: "/custom/voice-notify-hook" });
assert.equal(s.env.VOICE_NOTIFY_SUMMARY, "1");
await s.fire("classic.Stop", { last_assistant_message: "测试通过" }); await s.settle();
assert.deepEqual(texts(s), [["stop", "テストは通りました。"]]);
assert.equal(s.sent[0].argv[0], "/custom/voice-notify-hook");
assert.equal(s.sent[0].init.env.VOICE_NOTIFY_SUMMARY, ""); // its own call must not be muted
assert.equal(JSON.parse(s.sent[0].init.stdin).session_id, "s");

// Missing tts.sock skips Haiku completely and falls back immediately to the static clip.
s = await session({ reply: says(true, "呼ばれないはずです。"), baseDir: "/nonexistent-vn-dir" });
await s.fire("classic.Stop", { last_assistant_message: "测试完成" }); await s.settle();
assert.equal(s.asked.length, 0);
assert.deepEqual(texts(s), [["stop", null]]);

// Paused, blocked and "nothing to report" turns stay silent.
s = await session({ reply: says(false, "") });
await s.fire("classic.Stop", { last_assistant_message: "x", background_tasks: [{}] }); await s.settle();
await s.fire("classic.Stop", { last_assistant_message: "x" }, { block: "go on" }); await s.settle();
assert.equal(s.asked.length, 0);
await s.fire("classic.Stop", { last_assistant_message: "好的" }); await s.settle();
assert.deepEqual([s.asked.length, s.sent.length], [1, 0]);

// Every failure falls back to the static clip, and a secret never reaches the model.
for (const reply of [async () => ({ isAnswered: false, reason: "aborted" }), async () => ({ isAnswered: true, text: "{" }), async () => { throw new Error("blocked"); }, says(true, "Kubernetesです。")]) {
  s = await session({ reply });
  await s.fire("classic.Stop", { last_assistant_message: "done" }); await s.settle();
  assert.deepEqual(texts(s), [["stop", null]]);
}
s = await session({ reply: says(true, "はい。") });
await s.fire("classic.Stop", { last_assistant_message: "password: hunter22" }); await s.settle();
assert.deepEqual([s.asked.length, texts(s)], [0, [["stop", null]]]);

// Questions and permissions are always announced, once each, and dropped when already answered.
s = await session({ reply: says(false, "プッシュを許可しますか。") });
await s.fire("classic.PermissionRequest", { tool_name: "Bash", tool_input: { command: "git push" } }); await s.settle();
await s.fire("classic.PreToolUse", { tool: "AskUserQuestion", questions: [] }); await s.settle();
await s.fire("classic.PermissionRequest", { tool_name: "AskUserQuestion", tool_input: {} }); await s.settle();
await s.fire("classic.PreToolUse", { tool: "Bash", command: "ls" }); await s.settle();
assert.deepEqual(texts(s).map(x => x[0]), ["permission_prompt", "needs_input"]);
for (const [name, e] of [["classic.PostToolUse", { tool_name: "Bash" }], ["classic.UserPromptSubmit", {}]]) {
  s = await session({ reply: says(true, "許可しますか。") });
  await s.fire("classic.PermissionRequest", { tool_name: "Bash", tool_input: {} });
  await s.fire(name, e); await s.settle();
  assert.equal(s.sent.length, 0);
}

// Concurrent same-name Bash tools: unrelated PostToolUse(tu_1) must not cancel pending PermissionRequest(tu_2).
s = await session({ reply: says(true, "ステータス確認を許可しますか。") });
await s.fire("classic.PermissionRequest", { tool_name: "Bash", tool_use_id: "tu_2", tool_input: { command: "git status" } });
await s.fire("classic.PostToolUse", { tool_name: "Bash", tool_use_id: "tu_1" }); await s.settle();
assert.equal(s.sent.length, 1);

s = await session({ reply: says(true, "ステータス確認を許可しますか。") });
await s.fire("classic.PermissionRequest", { tool_name: "Bash", tool_use_id: "tu_2", tool_input: { command: "git status" } });
await s.fire("classic.PostToolUse", { tool_name: "Bash", tool_use_id: "tu_2" }); await s.settle();
assert.equal(s.sent.length, 0);

// Non-interactive SDK sessions (`sdk-cli`, `sdk-ts`) leave alerts to the settings hooks.
for (const ep of ["sdk-cli", "sdk-ts"]) {
  s = await session({ reply: says(true, "はい。"), interactive: false, entrypoint: ep });
  assert.equal(s.env.VOICE_NOTIFY_SUMMARY, undefined);
  await s.fire("classic.Stop", { last_assistant_message: "x" }); await s.settle();
  assert.equal(s.sent.length, 0);
}

// Hardened kana.json: `null` never throws, and project lookup is case-insensitive.
s = await session({ reply: says(true, "完了しました。"), kanaRaw: "null" });
await s.fire("classic.Stop", { last_assistant_message: "done" }); await s.settle();
assert.equal(JSON.parse(s.asked[0].prompt).reading, "");
assert.deepEqual(texts(s), [["stop", "完了しました。"]]);

s = await session({ reply: says(true, "マイプロの作業が完了。"), kanaRaw: JSON.stringify({ MyProj: "マイプロ" }), cwd: "/w/myproj" });
await s.fire("classic.Stop", { last_assistant_message: "done" }); await s.settle();
assert.equal(JSON.parse(s.asked[0].prompt).reading, "マイプロ");
assert.deepEqual(texts(s), [["stop", "マイプロの作業が完了。"]]);

s = await session({ reply: says(true, "はい。") });
await s.fire("session.end", { reason: "unload" });
assert.equal(s.env.VOICE_NOTIFY_SUMMARY, undefined);
"""
            )
            subprocess.run([node, "--input-type=module", "-e", driver], check=True, timeout=30)
        finally:
            srv.close()
    print("[PASS] Claude voice-summary mod: text gates, static fallback, answered/paused suppression")


class ControlClient:
    """Line-buffered persistent UDS client for testing voice-notifyd's ControlHub."""

    def __init__(self, sock_path: str, timeout: float = 2.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(sock_path)
        self._buf = bytearray()

    def send_raw(self, raw: bytes, chunk_size: int | None = None, delay: float = 0.0) -> None:
        if chunk_size is None:
            self.sock.sendall(raw)
        else:
            for i in range(0, len(raw), chunk_size):
                self.sock.sendall(raw[i : i + chunk_size])
                if delay > 0:
                    time.sleep(delay)

    def send_json(self, obj: dict, chunk_size: int | None = None, delay: float = 0.0) -> None:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_raw(raw, chunk_size=chunk_size, delay=delay)

    def recv_line(self, timeout: float = 2.0) -> bytes | None:
        self.sock.settimeout(timeout)
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                return line
            part = self.sock.recv(4096)
            if not part:
                if self._buf:
                    rem = bytes(self._buf)
                    self._buf.clear()
                    return rem
                return None
            self._buf.extend(part)

    def recv_json(self, timeout: float = 2.0) -> dict | None:
        line = self.recv_line(timeout=timeout)
        if line is None:
            return None
        return json.loads(line.decode("utf-8"))

    def recv_op(self, op: str, timeout: float = 2.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise AssertionError(f"Timed out waiting for op={op}")
            msg = self.recv_json(timeout=rem)
            assert msg is not None, f"EOF while waiting for op={op}"
            if msg.get("op") == op:
                return msg

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "ControlClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def check_control_channel_and_bridge() -> None:
    """Ticket 01: daemon protocol discovery, ControlHub FD handover/lease lifecycle, and --bridge."""
    required_tern_pools = [
        "tern:command_failed",
        "tern:command_finished",
        "tern:error",
        "tern:needs_input",
        "tern:permission_prompt",
        "tern:stop",
    ]

    # T1.1: ping discovery fields, tern_pools_ready (5/6 vs 6/6 + low-F0 gate), bad_op/protocol_error, prod sim_frontmost, --dry-run-all
    with tempfile.TemporaryDirectory(prefix="vn-t01-disc-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")

        # Start with 5/6 tern pools valid + 1 low-F0 tern:command_failed -> tern_pools_ready must be False
        manifest: dict[str, dict] = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "ok", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:notification#0": {"agent": "claude", "event": "notification", "voice": "default", "text": "n", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "t1", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_failed#0": {"agent": "tern", "event": "command_failed", "voice": "default", "text": "t2", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 120.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "t3", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "t4", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "t5", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "t6", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        # Production mode (NO --allow-sim-route), WITH --dry-run-all so no real audio can ever play
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--dry-run-all"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock) and (os.stat(sock).st_mode & 0o777) == 0o600:
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "T1.1 daemon socket did not appear"

            ping = send_uds(sock, {"event": "ping"})
            for existing_key in (
                "status", "output", "transport", "allowed", "reason",
                "mic_busy", "mic_state", "clips", "pools",
                "tts_sock_present", "allow_sim_route", "require_headphones",
            ):
                assert existing_key in ping, f"Missing existing ping key {existing_key}: {ping}"
            assert ping["bridge_protocol"] == 1, ping
            assert ping["lease_active"] is False, ping
            assert ping["tern_pools_ready"] is False, ping
            assert sorted(ping["tern_pools_available"]) == [p for p in required_tern_pools if p != "tern:command_failed"], ping

            # Hot-reload manifest with valid F0 for tern:command_failed -> all 6 ready
            time.sleep(0.05)
            manifest["tern:command_failed#0"]["f0_med_hz"] = 340.0
            (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            ping2 = send_uds(sock, {"event": "ping"})
            assert ping2["tern_pools_ready"] is True, ping2
            assert sorted(ping2["tern_pools_available"]) == required_tern_pools, ping2

            # Unknown op and unauthenticated control frames must be rejected and NEVER fall back to claude:notification
            r_bad_op = send_uds(sock, {"op": "totally_unknown_op"})
            assert r_bad_op["status"] == "bad_op", r_bad_op
            for unauth_frame in (
                {"op": "lease_update", "window_count": 2},
                {"op": "heartbeat", "ts_ms": 123},
                {"op": "emit", "agent": "claude", "event": "stop", "session": "unauth-emit"},
                {"op": "ping_route"},
                {"op": "pane_lifecycle", "tern_pane": "1", "kind": "pane_closed"},
                {"op": "lease_open", "protocol": 99, "client": "tern"},
            ):
                r_unauth = send_uds(sock, unauth_frame)
                assert r_unauth["status"] == "protocol_error", f"Expected protocol_error for {unauth_frame}, got {r_unauth}"

            # Production mode rejects ANY sim_* prefix key (including ping, empty string, null, unknown sim_foo)
            for bad_short in (
                {"event": "ping", "sim_route": "airpods_ok"},
                {"event": "ping", "sim_route": ""},
                {"event": "ping", "sim_frontmost": None},
                {"event": "ping", "sim_foo": "bar"},
                {"agent": "claude", "event": "stop", "session": "sf-1", "sim_frontmost": "so.stencil.tern"},
                {"agent": "claude", "event": "stop", "session": "sf-2", "sim_frontmost": None},
                {"agent": "claude", "event": "stop", "session": "sf-3", "sim_route": ""},
                {"agent": "claude", "event": "stop", "session": "sf-4", "sim_route": None},
                {"agent": "claude", "event": "stop", "session": "sf-5", "sim_route_post": ""},
                {"agent": "claude", "event": "stop", "session": "sf-6", "sim_foo": 123},
            ):
                r_sf = send_uds(sock, bad_short)
                assert r_sf["status"] == "sim_route_disabled", f"Prod failed to reject {bad_short}: {r_sf}"

            # --dry-run-all forces dry_run_play (or blocked_preplay if host mic busy), NEVER real played
            r_dry = send_uds(sock, {"agent": "claude", "event": "stop", "session": "dry-all-check", "dry_run": False})
            assert r_dry["status"] == "enqueued", r_dry
            rows = wait_for_log(
                log_path,
                lambda rs: any(
                    r.get("session") == "dry-all-check" and r.get("action") in ("dry_run_play", "blocked_preplay")
                    for r in rs
                ),
                desc="dry-all-check settled without real play",
            )
            assert not any(r.get("action") == "played" for r in rows), f"--dry-run-all allowed real audio playback: {rows}"
            assert not any(r.get("ev") == "notification" for r in rows), f"Unknown/unauth op fell back to notification: {rows}"
            # Production mode rejects sim_* on control frames (lease_open and active session frames)
            with ControlClient(sock) as c_sim_open:
                c_sim_open.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "sim-o", "epoch": 1, "sim_frontmost": "so.stencil.tern"})
                r_so = c_sim_open.recv_json()
                assert r_so and r_so.get("status") == "sim_route_disabled", r_so

            with ControlClient(sock) as c_sim_ctrl:
                c_sim_ctrl.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "sim-c", "epoch": 1})
                ack = c_sim_ctrl.recv_op("lease_ack")
                assert ack["status"] == "ok", ack
                c_sim_ctrl.send_json({"op": "lease_update", "sim_frontmost": "so.stencil.tern"})
                r_su = c_sim_ctrl.recv_json()
                assert r_su and r_su.get("status") == "sim_route_disabled", r_su
                c_sim_ctrl.send_json({"op": "emit", "event_id": "ev-sim-prod", "source": "tern_native", "agent": "claude", "event": "stop", "session": "s", "sim_route": "airpods_ok"})
                r_se = c_sim_ctrl.recv_json()
                assert r_se and r_se.get("status") == "sim_route_disabled", r_se
        finally:
            proc.terminate()
            proc.wait(timeout=3)
    print("[PASS] T1.1: ping discovery, tern_pools_ready, bad_op/protocol_error, prod sim_frontmost, --dry-run-all")

    # T1.2: Coalesced lease_open+lease_update+heartbeat, 1-byte & split-UTF-8 framing, 32 concurrent short conns,
    #       short TTL expiry, EOF revoke, and 8-connection hard cap (too_many_leases)
    with tempfile.TemporaryDirectory(prefix="vn-t01-ctrl-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "ok", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_failed#0": {"agent": "tern", "event": "command_failed", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--lease-ttl-sec", "0.6"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock) and (os.stat(sock).st_mode & 0o777) == 0o600:
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "T1.2 daemon socket did not appear"

            # Coalesced lease_open\nlease_update\nping_route\n in a SINGLE sendall -> leftover must NOT be lost!
            with ControlClient(sock) as c1:
                coalesced = (
                    json.dumps({
                        "op": "lease_open",
                        "protocol": 1,
                        "client": "tern",
                        "conn_id": "conn-coal",
                        "epoch": 7,
                        "app_bundle_id": "so.stencil.tern",
                        "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                        "window_count": 1,
                        "focused_pane_action": "clear",
                    })
                    + "\n"
                    + json.dumps({
                        "op": "lease_update",
                        "policy": {"mode": "unfocused_pane", "muted": True, "high_priority_passthrough": False},
                        "window_count": 3,
                        "focused_pane_action": "set",
                        "focused_pane": "2220498092049",
                    })
                    + "\n"
                    + json.dumps({"op": "ping_route"})
                    + "\n"
                ).encode("utf-8")
                c1.send_raw(coalesced)
                ack = c1.recv_op("lease_ack")
                assert ack["status"] == "ok" and ack["conn_id"] == "conn-coal" and ack["epoch"] == 7, ack
                assert ack["tern_pools_ready"] is True, ack
                rs = c1.recv_op("route_state")
                assert "route" in rs and rs["tern_pools_ready"] is True and "req_id" not in rs, rs

                # P1-14: ping_route echoes optional req_id verbatim
                c1.send_json({"op": "ping_route", "req_id": "req-echo-42"})
                rs_req = c1.recv_op("route_state")
                assert rs_req.get("req_id") == "req-echo-42" and "route" in rs_req, rs_req

                # P0-03: test mode rejects unknown sim_* fields with bad_sim_field on ping, short-conn, lease_open & control frames
                assert send_uds(sock, {"event": "ping", "sim_unknown_key": 1})["status"] == "bad_sim_field"
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "bad-sim-1", "sim_foo": "x"})["status"] == "bad_sim_field"
                with ControlClient(sock) as c_bad_sim:
                    c_bad_sim.send_json({"op": "lease_open", "protocol": 1, "client": "bad-sim", "conn_id": "bs1", "epoch": 1, "sim_foo": True})
                    assert c_bad_sim.recv_json() == {"status": "bad_sim_field"}
                c1.send_json({"op": "emit", "event_id": "bad-sim-emit", "source": "tern_test", "agent": "tern", "event": "stop", "sim_foo": ""})
                err_sim = c1.recv_op("error")
                assert err_sim["status"] == "bad_sim_field" and err_sim.get("event_id") == "bad-sim-emit", err_sim
                wait_for_log(
                    log_path,
                    lambda rows: any(
                        r.get("event") == "lease_updated"
                        and r.get("conn_id") == "conn-coal"
                        and r.get("window_count") == 3
                        and r.get("focused_pane") == "2220498092049"
                        and r.get("muted") is True
                        for r in rows
                    ),
                    desc="coalesced lease_update processed",
                )
                assert send_uds(sock, {"event": "ping"})["lease_active"] is True

                # 1-byte and split-UTF-8 framing over the active control channel
                # Use tern_test here because the coalesced lease_update above set muted=True
                # and pane_lifecycle immediately follows on the same pane.
                utf8_emit = {
                    "op": "emit",
                    "event_id": "ev-utf8-1",
                    "source": "tern_test",
                    "agent": "claude",
                    "event": "stop",
                    "session": "utf8-s1",
                    "tern_pane": "2220498092049",
                    "command_name": "日本語コマンド",
                    "sim_route": "airpods_ok",
                }
                c1.send_json(utf8_emit, chunk_size=1, delay=0.0005)
                c1.send_json({"op": "pane_lifecycle", "tern_pane": "2220498092049", "kind": "command_finished", "execution_generation": 2}, chunk_size=2)
                c1.send_json({"op": "heartbeat", "ts_ms": 1001}, chunk_size=1)
                hb_ack = c1.recv_op("heartbeat_ack")
                assert hb_ack["status"] == "ok", hb_ack
                wait_for_log(
                    log_path,
                    lambda rows: any(r.get("event_id") == "ev-utf8-1" and r.get("action") == "dry_run_play" for r in rows),
                    desc="1-byte split UTF-8 emit played",
                )

                # P2-06: Truly saturate all 32 concurrent short-connection slots simultaneously (verify 33rd gets busy),
                # then release and repeat a second round to prove zero connSem slot leak or over-signal!
                for round_i in range(2):
                    barrier = threading.Barrier(33)
                    release_ev = threading.Event()

                    def _hold_short_slot(i: int) -> dict:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s_cli:
                            s_cli.settimeout(2.0)
                            s_cli.connect(sock)
                            # Send partial line (no newline) so daemon holds connSem slot until released.
                            s_cli.sendall(b'{"event":"ping"')
                            barrier.wait(timeout=3.0)
                            assert release_ev.wait(timeout=3.0), "release_ev timed out"
                            s_cli.sendall(b"}\n")
                            buf = bytearray()
                            while b"\n" not in buf:
                                part = s_cli.recv(4096)
                                if not part:
                                    break
                                buf.extend(part)
                            return json.loads(buf.decode("utf-8"))

                    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as ex:
                        futs = [ex.submit(_hold_short_slot, i) for i in range(32)]
                        barrier.wait(timeout=3.0)
                        # Brief settle so all 32 accepts have acquired connSem in the daemon.
                        time.sleep(0.04)
                        r_33 = send_uds(sock, {"event": "ping"}, timeout=1.0)
                        assert r_33.get("status") == "busy", f"Round {round_i}: 33rd concurrent conn must get busy when 32 slots full, got {r_33}"
                        release_ev.set()
                        results = [f.result() for f in futs]
                    assert len(results) == 32 and all(r.get("status") == "ok" and r.get("lease_active") is True for r in results), (
                        f"Round {round_i} short-conn failure under active lease: {[r for r in results if r.get('status') != 'ok'][:3]}"
                    )
                    # Keep lease alive between rounds
                    c1.send_json({"op": "heartbeat", "ts_ms": 2000 + round_i})
                    assert c1.recv_op("heartbeat_ack")["status"] == "ok"

            # Closing c1 (EOF) must immediately revoke lease
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if send_uds(sock, {"event": "ping"})["lease_active"] is False:
                    break
                time.sleep(0.02)
            assert send_uds(sock, {"event": "ping"})["lease_active"] is False, "EOF did not revoke lease!"

            # Short TTL expiry (0.6s): heartbeat refreshes TTL, silence causes expiry
            with ControlClient(sock) as c_ttl:
                c_ttl.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "conn-ttl", "epoch": 1})
                assert c_ttl.recv_op("lease_ack")["status"] == "ok"
                time.sleep(0.35)
                c_ttl.send_json({"op": "heartbeat", "ts_ms": 3000})
                assert c_ttl.recv_op("heartbeat_ack")["status"] == "ok"
                time.sleep(0.35)
                # Still alive because heartbeat refreshed TTL at 0.35s (expires at ~0.95s)
                assert send_uds(sock, {"event": "ping"})["lease_active"] is True, "Heartbeat did not refresh lease TTL!"
                # Now stay silent past 0.6s TTL -> must expire and flip lease_active to False
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    if send_uds(sock, {"event": "ping"})["lease_active"] is False:
                        break
                    time.sleep(0.05)
                assert send_uds(sock, {"event": "ping"})["lease_active"] is False, "Lease did not expire after TTL!"

            # Hard cap of 8 concurrent control connections -> 9th receives too_many_leases
            clients: list[ControlClient] = []
            try:
                for idx in range(8):
                    cli = ControlClient(sock)
                    cli.send_json({"op": "lease_open", "protocol": 1, "client": f"cap-{idx}", "conn_id": f"cap-{idx}", "epoch": 1})
                    assert cli.recv_op("lease_ack")["status"] == "ok"
                    clients.append(cli)
                with ControlClient(sock) as c9:
                    c9.send_json({"op": "lease_open", "protocol": 1, "client": "cap-9", "conn_id": "cap-9", "epoch": 1})
                    r9 = c9.recv_json()
                    assert r9 and r9.get("status") == "too_many_leases", f"Expected too_many_leases on 9th conn, got {r9}"
            finally:
                for cli in clients:
                    cli.close()
            # Ensure all 8 slots were released after close
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if send_uds(sock, {"event": "ping"})["lease_active"] is False:
                    break
                time.sleep(0.03)
            assert send_uds(sock, {"event": "ping"})["lease_active"] is False

            # P0-01 regression: client sends lease_open then immediately closes socket while short conns hammer daemon
            # Verify daemon stays alive, zero FD mis-close/re-use corruption, and subsequent lease opens cleanly.
            short_stop = threading.Event()
            short_errors: list[str] = []

            def _hammer_short_pings() -> None:
                while not short_stop.is_set():
                    try:
                        resp = send_uds(sock, {"event": "ping"}, timeout=1.0)
                        if resp.get("status") != "ok":
                            short_errors.append(f"bad ping: {resp}")
                    except Exception as exc:
                        short_errors.append(f"exc: {exc}")

            hammer_threads = [threading.Thread(target=_hammer_short_pings, daemon=True) for _ in range(4)]
            for th in hammer_threads:
                th.start()
            try:
                for idx_rc in range(24):
                    s_ab = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s_ab.connect(sock)
                    s_ab.sendall(
                        (json.dumps({
                            "op": "lease_open",
                            "protocol": 1,
                            "client": "tern",
                            "conn_id": f"abort-{idx_rc}",
                            "epoch": idx_rc + 1,
                        }) + "\n").encode("utf-8")
                    )
                    # Immediately close without reading lease_ack to race first ACK write against FD teardown.
                    s_ab.close()
            finally:
                short_stop.set()
                for th in hammer_threads:
                    th.join(timeout=2.0)
            assert not short_errors, f"P0-01 short connections failed during immediate lease_open close storm: {short_errors[:5]}"
            assert proc.poll() is None, "Daemon crashed during P0-01 lease_open close storm!"
            # Wait briefly for aborted sessions to finish closing, then establish a healthy lease
            time.sleep(0.15)
            with ControlClient(sock) as c_after_abort:
                c_after_abort.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "after-abort", "epoch": 99})
                ack_aa = c_after_abort.recv_op("lease_ack")
                assert ack_aa["status"] == "ok" and ack_aa["conn_id"] == "after-abort", ack_aa

            # P1-02 regression: physical liveControlFDs hard cap applies even to same-client supersedure!
            # 7 other clients + 1 "tern" client = 8 live physical FDs -> same-client "tern" supersedure MUST get too_many_leases.
            p102_clients: list[ControlClient] = []
            try:
                for p_i in range(7):
                    pc = ControlClient(sock)
                    pc.send_json({"op": "lease_open", "protocol": 1, "client": f"p102-pad-{p_i}", "conn_id": f"p102-pad-{p_i}", "epoch": 1})
                    assert pc.recv_op("lease_ack")["status"] == "ok"
                    p102_clients.append(pc)
                pc_tern = ControlClient(sock)
                pc_tern.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "p102-tern-1", "epoch": 1})
                assert pc_tern.recv_op("lease_ack")["status"] == "ok"
                p102_clients.append(pc_tern)

                with ControlClient(sock) as pc_sup_over:
                    pc_sup_over.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "p102-tern-2", "epoch": 2})
                    r_sup_over = pc_sup_over.recv_json()
                    assert r_sup_over and r_sup_over.get("status") == "too_many_leases", (
                        f"Same-client supersedure exceeded 8 physical liveControlFDs cap: {r_sup_over}"
                    )
                # Closing one pad client frees 1 physical FD -> same-client supersedure now succeeds cleanly
                p102_clients.pop(0).close()
                time.sleep(0.08)
                with ControlClient(sock) as pc_sup_ok:
                    pc_sup_ok.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "p102-tern-3", "epoch": 3})
                    assert pc_sup_ok.recv_op("lease_ack")["conn_id"] == "p102-tern-3"
            finally:
                for pc in p102_clients:
                    pc.close()
            time.sleep(0.2)
            # Also stress rapid same-client supersedure storm and confirm clean recovery
            burst_clients: list[ControlClient] = []
            try:
                for b_i in range(12):
                    bc = ControlClient(sock)
                    bc.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                    bc.send_json({"op": "lease_open", "protocol": 1, "client": "burst-same", "conn_id": f"bs-{b_i}", "epoch": b_i + 1})
                    burst_clients.append(bc)
            finally:
                for bc in burst_clients:
                    bc.close()
            time.sleep(0.25)
            with ControlClient(sock) as c_after_burst:
                c_after_burst.send_json({"op": "lease_open", "protocol": 1, "client": "burst-same", "conn_id": "bs-recover", "epoch": 999})
                assert c_after_burst.recv_op("lease_ack")["conn_id"] == "bs-recover"

            # T1.3: Overlapping lease_open atomic supersedure + stale EOF/update/TTL callback isolation
            c_old = ControlClient(sock)
            c_new = ControlClient(sock)
            try:
                c_old.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "gen-A", "epoch": 1})
                ack_a = c_old.recv_op("lease_ack")
                assert ack_a["conn_id"] == "gen-A" and ack_a["epoch"] == 1, ack_a

                # New generation overlaps before old disconnects
                t0_sup = time.perf_counter()
                c_new.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "gen-B", "epoch": 2, "window_count": 2})
                ack_b = c_new.recv_op("lease_ack")
                sup_ms = (time.perf_counter() - t0_sup) * 1000.0
                assert ack_b["conn_id"] == "gen-B" and ack_b["epoch"] == 2 and sup_ms < 200.0, (ack_b, sup_ms)

                # Old client gets lease_superseded and then EOF
                sup_msg = c_old.recv_op("lease_superseded")
                assert sup_msg["conn_id"] == "gen-A", sup_msg
                assert c_old.recv_line(timeout=1.0) is None, "Superseded connection was not closed by daemon!"

                # Close old client + wait past old's 0.6s TTL while B heartbeats -> B must stay completely intact!
                c_old.close()
                for hb_i in range(3):
                    time.sleep(0.25)
                    c_new.send_json({"op": "heartbeat", "ts_ms": 5000 + hb_i})
                    assert c_new.recv_op("heartbeat_ack")["status"] == "ok"
                    assert send_uds(sock, {"event": "ping"})["lease_active"] is True

                # Verify even a backpressured/unread old client never blocks a new generation's lease_ack
                c_new.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                pad_cmd = "P" * 2048
                for i in range(60):
                    c_new.send_json({
                        "op": "emit",
                        "event_id": f"bp-sup-{i}",
                        "source": "tern_command",
                        "agent": "tern",
                        "event": "command_finished",
                        "session": f"bp-sup-{i}",
                        "tern_pane": "101",
                        "command_name": pad_cmd,
                        "sim_route": "airpods_ok",
                    })
                with ControlClient(sock) as c_gen_c:
                    t0_c = time.perf_counter()
                    c_gen_c.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "gen-C", "epoch": 3})
                    ack_c = c_gen_c.recv_op("lease_ack", timeout=1.0)
                    c_ms = (time.perf_counter() - t0_c) * 1000.0
                    assert ack_c["conn_id"] == "gen-C" and c_ms < 200.0, (ack_c, c_ms)
                    c_new.close()
                    time.sleep(0.15)
                    assert send_uds(sock, {"event": "ping"})["lease_active"] is True
            finally:
                c_old.close()
                c_new.close()

            # P1-R01 (real UDS): rapid A -> B -> C 3-gen supersedure keeping A & B sockets OPEN on client side ->
            # daemon MUST supersede & physically close BOTH A and B, leaving live_control_fds == 1!
            tri_a = ControlClient(sock)
            tri_b = ControlClient(sock)
            tri_c = ControlClient(sock)
            try:
                tri_a.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "uds-tri-A", "epoch": 11})
                assert tri_a.recv_op("lease_ack")["conn_id"] == "uds-tri-A"
                tri_b.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "uds-tri-B", "epoch": 12})
                tri_c.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "uds-tri-C", "epoch": 13})
                ack_tc = tri_c.recv_op("lease_ack", timeout=1.0)
                assert ack_tc["conn_id"] == "uds-tri-C" and ack_tc.get("route_seq", 0) >= 1, ack_tc
                # Do NOT close tri_a or tri_b; drain them and verify both get lease_superseded + EOF from daemon
                for label_t, cli_t, expected_cid in (("A", tri_a, "uds-tri-A"), ("B", tri_b, "uds-tri-B")):
                    saw_sup = False
                    saw_eof = False
                    dl = time.monotonic() + 1.5
                    while time.monotonic() < dl:
                        line = cli_t.recv_line(timeout=max(0.05, dl - time.monotonic()))
                        if line is None:
                            saw_eof = True
                            break
                        msg = json.loads(line.decode("utf-8"))
                        if msg.get("op") == "lease_superseded" and msg.get("conn_id") == expected_cid:
                            saw_sup = True
                    assert saw_sup and saw_eof, f"P1-R01 UDS {label_t} failed supersede+EOF: sup={saw_sup}, eof={saw_eof}"

                fd_dl = time.monotonic() + 1.0
                live_fds = -1
                while time.monotonic() < fd_dl:
                    p = send_uds(sock, {"event": "ping"})
                    live_fds = p.get("live_control_fds", -1)
                    if live_fds == 1:
                        break
                    time.sleep(0.02)
                assert live_fds == 1, f"P1-R01 UDS: expected live_control_fds == 1 while A & B kept open, got {live_fds}"
            finally:
                tri_a.close()
                tri_b.close()
                tri_c.close()

            print("[PASS] T1.3: overlapping lease_open atomic supersedure + P1-R01 A->B->C 3-gen cleanup + stale callback isolation")
        finally:
            proc.terminate()
            proc.wait(timeout=3)
    print("[PASS] T1.2: coalesced handover, 1-byte UTF-8 framing, 32 concurrent short conns, EOF/TTL revoke, 8-conn cap")

    # T1.4 + T1.5: Slow-subscriber mirror overflow + 10 concurrent Hooks (<80ms) + Voice Bridge (--bridge)
    with tempfile.TemporaryDirectory(prefix="vn-t01-bridge-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "ok", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "agy:stop#0": {"agent": "agy", "event": "stop", "voice": "default", "text": "ok", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_failed#0": {"agent": "tern", "event": "command_failed", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"

        # T1.5a: Bridge socket security checks (missing, non-socket regular file, 0644 perms)
        missing_res = subprocess.run(
            [str(HOOK_BIN), "--bridge", "--sock", str(base / "missing.sock")],
            input=b"",
            capture_output=True,
            timeout=3.0,
        )
        assert missing_res.returncode != 0 and "socket_not_found" in missing_res.stderr.decode("utf-8"), missing_res

        reg_file = base / "not_a_sock"
        reg_file.write_text("hi", encoding="utf-8")
        reg_res = subprocess.run(
            [str(HOOK_BIN), "--bridge", "--sock", str(reg_file)],
            input=b"",
            capture_output=True,
            timeout=3.0,
        )
        assert reg_res.returncode != 0 and "not_a_socket" in reg_res.stderr.decode("utf-8"), reg_res

        # T1.5b: Bridge rejects 0644 socket AND probes legacy daemon without ever sending lease_open
        legacy_sock = base / "legacy.sock"
        legacy_received: list[str] = []
        legacy_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        legacy_srv.bind(str(legacy_sock))
        os.chmod(legacy_sock, 0o644)
        legacy_srv.listen(4)
        legacy_srv.settimeout(0.2)
        legacy_stop = threading.Event()

        def _serve_legacy() -> None:
            while not legacy_stop.is_set():
                try:
                    conn, _ = legacy_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(1.0)
                    data = conn.recv(4096)
                    if data:
                        line = data.decode("utf-8", errors="replace").strip()
                        legacy_received.append(line)
                        # Old voice-notifyd ping response: NO bridge_protocol!
                        conn.sendall(b'{"status":"ok","clips":10,"pools":5}\n')

        legacy_thread = threading.Thread(target=_serve_legacy, daemon=True)
        legacy_thread.start()
        try:
            perm_res = subprocess.run(
                [str(HOOK_BIN), "--bridge", "--sock", str(legacy_sock)],
                input=b"",
                capture_output=True,
                timeout=3.0,
            )
            assert perm_res.returncode != 0 and "unsafe_socket_permissions" in perm_res.stderr.decode("utf-8"), perm_res
            assert legacy_received == [], f"Bridge connected to 0644 socket: {legacy_received}"

            os.chmod(legacy_sock, 0o600)
            old_res = subprocess.run(
                [str(HOOK_BIN), "--bridge", "--sock", str(legacy_sock)],
                input=b'{"op":"lease_open","protocol":1,"client":"tern","conn_id":"should-not-send","epoch":1}\n',
                capture_output=True,
                timeout=3.0,
            )
            assert old_res.returncode != 0, f"Bridge must fail against legacy daemon: {old_res}"
            old_err = json.loads(old_res.stderr.decode("utf-8").strip().splitlines()[-1])
            assert old_err.get("error") == "daemon_protocol_unsupported", old_err
            assert len(legacy_received) == 1 and '"ping"' in legacy_received[0], (
                f"Bridge sent non-ping frame to legacy daemon: {legacy_received}"
            )
        finally:
            legacy_stop.set()
            legacy_srv.close()
            legacy_thread.join(timeout=2.0)

        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--lease-ttl-sec", "15.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock) and (os.stat(sock).st_mode & 0o777) == 0o600:
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "T1.4 daemon socket did not appear"

            # Warm up hook binary so dyld/page cache doesn't skew the dedicated 80 ms budget check.
            subprocess.check_output(
                [str(HOOK_BIN), "--agent", "agy", "--sock", str(base / "missing.sock"), "--emit-empty-json"],
                input=b"{}",
            )

            # T1.4: Slow-subscriber mirror queue overflow + verified EAGAIN/partial-write recovery + 10 concurrent Hooks < 80 ms ALL enqueued (zero overflow_dropped)
            with ControlClient(sock) as c_slow:
                c_slow.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                c_slow.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "slow-sub", "epoch": 1})
                assert c_slow.recv_op("lease_ack")["status"] == "ok"

                # Stop reading on c_slow and flood 160 Tern-governed events (~3.6 KB prime-sized UTF-8 frames)
                # to guarantee UDS kernel buffer saturation (EAGAIN), partial writes, & bounded mirror overflow (> 64 frames).
                # 9450 UTF-8 bytes (~9.7 KiB total JSONL frame < 16 KiB limit, strictly > 8 KiB macOS AF_UNIX default
                # send buffer) guarantees deterministic partial writes (0 < n < len) whenever non-blocking flush runs.
                flood_pad = "あ" * 3150
                total_flood = 90
                for i in range(total_flood):
                    c_slow.send_json({
                        "op": "emit",
                        "event_id": f"flood-{i}",
                        "source": "tern_command",
                        "agent": "tern",
                        "event": "command_finished",
                        "session": f"flood-{i}",
                        "tern_pane": "102",
                        "command_name": flood_pad,
                        "sim_route": "airpods_ok",
                    })
                # Let the daemon finish processing flood events into workerLoop (c_slow remains unread, so its
                # kernel socket buffer and mirror queue stay completely saturated while worker queue drains!).
                wait_for_log(
                    log_path,
                    lambda rows: any(r.get("event_id") == f"flood-{total_flood - 1}" for r in rows),
                    timeout=4.0,
                    desc="slow-sub flood events processed",
                )
                time.sleep(0.08)

                # Enqueue a control frame while mirror output is saturated -> must NOT be dropped by mirror overflow
                c_slow.send_json({"op": "ping_route", "req_id": "slow-sub-req"})

                # While mirror output is saturated, run 10 concurrent real Hooks within dedicated 80 ms budget.
                # P2-06: All 10 Hooks MUST actually enqueue and play (never silently excused via overflow_dropped).
                def _run_saturated_hook(idx: int) -> tuple[int, float]:
                    t0_h = time.perf_counter()
                    out = subprocess.check_output(
                        [str(HOOK_BIN), "--agent", "agy", "--event", "stop", "--sock", sock, "--sim-route", "airpods_ok", "--emit-empty-json"],
                        input=json.dumps({
                            "conversationId": f"sat-hook-{idx}",
                            "rootConversationId": f"sat-hook-{idx}",
                            "hookEventName": "Stop",
                            "fullyIdle": True,
                        }).encode("utf-8"),
                    )
                    ms = (time.perf_counter() - t0_h) * 1000.0
                    assert out.decode("utf-8").strip() == "{}"
                    return idx, ms

                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
                    hook_results = [f.result() for f in [ex.submit(_run_saturated_hook, i) for i in range(10)]]
                max_sat_ms = max(ms for _, ms in hook_results)
                assert max_sat_ms < 80.0, f"Saturated-mirror concurrent Hook exceeded 80 ms budget: {hook_results}"

                sat_rows = wait_for_log(
                    log_path,
                    lambda rows: len({
                        r.get("session")
                        for r in rows
                        if str(r.get("session", "")).startswith("sat-hook-")
                        and r.get("action") == "enqueued"
                        and r.get("event_id")
                    }) == 10,
                    timeout=3.0,
                    desc="all 10 saturated-mirror hooks actually enqueued (no overflow_dropped)",
                )
                assert not any(
                    str(r.get("session", "")).startswith("sat-hook-") and r.get("action") == "overflow_dropped"
                    for r in sat_rows
                ), "10 concurrent Hooks must not hit overflow_dropped!"
                sat_event_ids = {
                    r["event_id"]
                    for r in sat_rows
                    if str(r.get("session", "")).startswith("sat-hook-")
                    and r.get("action") == "enqueued"
                    and r.get("event_id")
                }
                assert len(sat_event_ids) == 10, f"Expected 10 distinct event_ids, got {len(sat_event_ids)}"

                # P2-R03: Trickle-read a few small non-aligned chunks (513 B) first so the daemon's writeSource
                # wakes up with sub-frame kernel sendbuf space and deterministically executes partial writes!
                c_slow.sock.settimeout(1.0)
                for _ in range(8):
                    tiny = c_slow.sock.recv(513)
                    assert tiny, "Slow subscriber disconnected during partial-write trickle"
                    c_slow._buf.extend(tiny)
                    time.sleep(0.005)

                # Resume reading on c_slow and drain ALL buffered frames + heartbeat_ack
                c_slow.send_json({"op": "heartbeat", "ts_ms": 9999})
                saw_route_state = False
                saw_hb_ack = False
                mirror_count = 0
                drain_deadline = time.monotonic() + 4.0
                while time.monotonic() < drain_deadline:
                    try:
                        raw_line = c_slow.recv_line(timeout=0.15 if saw_hb_ack else max(0.1, drain_deadline - time.monotonic()))
                    except socket.timeout:
                        if saw_hb_ack:
                            break
                        continue
                    assert raw_line is not None, "Slow subscriber disconnected unexpectedly during drain"
                    msg = json.loads(raw_line.decode("utf-8"))
                    op = msg.get("op")
                    if op == "route_state" and msg.get("req_id") == "slow-sub-req":
                        saw_route_state = True
                    elif op == "heartbeat_ack":
                        saw_hb_ack = True
                    elif op == "mirror_event":
                        mirror_count += 1
                assert saw_route_state, "Control frame route_state was dropped during mirror overflow!"
                assert saw_hb_ack, "Did not receive heartbeat_ack after draining slow subscriber!"
                assert 10 < mirror_count < total_flood * 2, f"Expected bounded mirror queue (10 < n < {total_flood * 2}), got {mirror_count}"

            # P2-06 & P2-R03: Verify daemon actually observed EAGAIN backpressure, partial writes (> 0), and bounded mirror drops!
            slow_close_rows = wait_for_log(
                log_path,
                lambda rows: any(r.get("event") == "control_session_closed" and r.get("conn_id") == "slow-sub" for r in rows),
                timeout=2.0,
                desc="slow-sub control_session_closed metrics",
            )
            slow_metrics = next(r for r in slow_close_rows if r.get("event") == "control_session_closed" and r.get("conn_id") == "slow-sub")
            assert slow_metrics.get("write_would_block_count", 0) > 0, f"Slow-sub test did not trigger EAGAIN backpressure: {slow_metrics}"
            assert slow_metrics.get("partial_write_count", 0) > 0, f"P2-R03: Slow-sub test did not deterministically trigger partial_write_count > 0: {slow_metrics}"
            assert slow_metrics.get("dropped_mirror_frames", 0) > 0, f"Slow-sub test did not trigger bounded mirror drops: {slow_metrics}"
            print(f"[PASS] T1.4: slow-sub EAGAIN={slow_metrics['write_would_block_count']} partial={slow_metrics['partial_write_count']} drops={slow_metrics['dropped_mirror_frames']} mirrors={mirror_count}, 10 Hooks all enqueued max={max_sat_ms:.1f}ms (<80ms)")

            # T1.5c: Real --bridge full-duplex + no-text mirror + clean exit on lease_superseded
            b1 = subprocess.Popen(
                [str(HOOK_BIN), "--bridge", "--sock", sock],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                assert b1.stdin and b1.stdout
                b1.stdin.write(b'{"op":"lease_open","protocol":1,"client":"tern","conn_id":"bridge-1","epoch":1}\n')
                b1.stdin.flush()
                ack_line = b1.stdout.readline()
                ack_obj = json.loads(ack_line.decode("utf-8"))
                assert ack_obj["op"] == "lease_ack" and ack_obj["conn_id"] == "bridge-1", ack_obj
                assert send_uds(sock, {"event": "ping"})["lease_active"] is True

                b1.stdin.write(b'{"op":"heartbeat","ts_ms":111}\n')
                b1.stdin.flush()
                hb_obj = json.loads(b1.stdout.readline().decode("utf-8"))
                assert hb_obj["op"] == "heartbeat_ack" and hb_obj["status"] == "ok", hb_obj

                # Trigger a Tern-governed Hook (with tern_pane + raw text) and receive mirror_event over bridge stdout WITHOUT text!
                ev_resp = send_uds(sock, {
                    "agent": "claude",
                    "event": "stop",
                    "session": "bridge-mirror-1",
                    "tern_pane": "103",
                    "text": "PRIVATE_SUMMARY_MUST_NOT_MIRROR",
                    "sim_route": "airpods_ok",
                })
                assert ev_resp["status"] == "enqueued", ev_resp
                mir_obj = json.loads(b1.stdout.readline().decode("utf-8"))
                assert mir_obj["op"] == "mirror_event" and mir_obj["event_id"] == ev_resp["event_id"], mir_obj
                assert "text" not in mir_obj, f"P1-08: mirror_event leaked raw text field: {mir_obj}"

                # Supersede bridge-1 with a new ControlClient -> bridge-1 forwards lease_superseded and exits 0!
                with ControlClient(sock) as c_sup:
                    c_sup.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "bridge-2", "epoch": 2})
                    assert c_sup.recv_op("lease_ack")["conn_id"] == "bridge-2"
                    saw_sup = False
                    for _ in range(10):
                        line = b1.stdout.readline()
                        if not line:
                            break
                        obj = json.loads(line.decode("utf-8"))
                        if obj.get("op") == "lease_superseded":
                            saw_sup = True
                            break
                    assert saw_sup, "Bridge did not forward lease_superseded to stdout!"
                    assert b1.wait(timeout=2.0) == 0, f"Bridge exited with {b1.returncode} on lease_superseded"
            finally:
                if b1.poll() is None:
                    b1.kill()
                    b1.wait(timeout=2)

            # T1.5d: Bridge P1-04 dual-priority stdout queue (control frames overtake queued mirrors under stdout backpressure)
            b_prio = subprocess.Popen(
                [str(HOOK_BIN), "--bridge", "--sock", sock],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                assert b_prio.stdin and b_prio.stdout
                b_prio.stdin.write(b'{"op":"lease_open","protocol":1,"client":"tern","conn_id":"bridge-prio","epoch":1}\n')
                b_prio.stdin.flush()
                ack_p = json.loads(b_prio.stdout.readline().decode("utf-8"))
                assert ack_p["op"] == "lease_ack" and ack_p["conn_id"] == "bridge-prio", ack_p

                # Stop reading b_prio.stdout and flood >120 large (~2.5KB) Tern mirror events (>300KB > macOS pipe 64KB + Bridge 256KB mirror queue)
                prio_pad = "M" * 2400
                for i in range(120):
                    b_prio.stdin.write((json.dumps({
                        "op": "emit",
                        "event_id": f"bp-prio-{i}",
                        "source": "tern_command",
                        "agent": "tern",
                        "event": "command_finished",
                        "session": f"bp-prio-{i}",
                        "tern_pane": "104",
                        "command_name": prio_pad,
                        "sim_route": "airpods_ok",
                    }) + "\n").encode("utf-8"))
                b_prio.stdin.flush()
                wait_for_log(
                    log_path,
                    lambda rows: any(r.get("event_id") == "bp-prio-119" for r in rows),
                    timeout=4.0,
                    desc="bridge dual-priority flood processed",
                )
                time.sleep(0.1)

                # While stdout pipe is completely full & Bridge mirror queue is backlogged, send control frames!
                b_prio.stdin.write(b'{"op":"ping_route","req_id":"bridge-prio-req"}\n{"op":"heartbeat","ts_ms":777}\n')
                b_prio.stdin.flush()
                time.sleep(0.15)

                # Now drain stdout and verify:
                # 1) Every frame parses as clean complete JSON (zero active-frame split corruption)
                # 2) Control frames (route_state & heartbeat_ack) arrive BEFORE the trailing queued mirrors!
                drained_ops: list[tuple[str, str | None]] = []
                # Send a final trailing mirror AFTER control frames? No, the queued mirrors in Bridge are already behind controlFrames!
                fd_out = b_prio.stdout.fileno()
                fl_o = fcntl.fcntl(fd_out, fcntl.F_GETFL)
                fcntl.fcntl(fd_out, fcntl.F_SETFL, fl_o | os.O_NONBLOCK)
                out_buf = bytearray()
                saw_prio_rs = False
                saw_prio_hb = False
                drain_end = time.monotonic() + 3.0
                while time.monotonic() < drain_end:
                    try:
                        chunk_b = os.read(fd_out, 65536)
                        if not chunk_b:
                            break
                        out_buf.extend(chunk_b)
                    except BlockingIOError:
                        if saw_prio_rs and saw_prio_hb:
                            time.sleep(0.05)
                            try:
                                extra = os.read(fd_out, 65536)
                                if extra:
                                    out_buf.extend(extra)
                                    continue
                            except BlockingIOError:
                                pass
                            break
                        time.sleep(0.02)
                        continue
                    while b"\n" in out_buf:
                        nl = out_buf.find(b"\n")
                        raw_l = bytes(out_buf[:nl])
                        del out_buf[: nl + 1]
                        parsed = json.loads(raw_l.decode("utf-8"))
                        op_name = parsed.get("op", "")
                        drained_ops.append((op_name, parsed.get("req_id")))
                        if op_name == "route_state" and parsed.get("req_id") == "bridge-prio-req":
                            saw_prio_rs = True
                        elif op_name == "heartbeat_ack":
                            saw_prio_hb = True
                assert not out_buf, f"Partial trailing bytes left on bridge stdout: {len(out_buf)}"
                assert saw_prio_rs and saw_prio_hb, f"Control frames missing from bridge stdout: {drained_ops[-10:]}"
                rs_idx = next(idx for idx, (op_n, rid) in enumerate(drained_ops) if op_n == "route_state" and rid == "bridge-prio-req")
                hb_idx = next(idx for idx, (op_n, _rid) in enumerate(drained_ops) if op_n == "heartbeat_ack")
                mirrors_after_ctrl = sum(1 for op_n, _ in drained_ops[max(rs_idx, hb_idx) + 1 :] if op_n == "mirror_event")
                assert mirrors_after_ctrl > 0, (
                    f"P1-04: control frames did not overtake backlogged mirrors in Bridge stdout queue (rs_idx={rs_idx}, hb_idx={hb_idx}, total={len(drained_ops)})"
                )
                b_prio.stdin.close()
                assert b_prio.wait(timeout=2.0) == 0
            finally:
                if b_prio.poll() is None:
                    b_prio.kill()
                    b_prio.wait(timeout=2)

            # T1.5e: Bridge stdout stalled/backpressured + stdin EOF -> MUST immediately close UDS and exit 0!
            b2 = subprocess.Popen(
                [str(HOOK_BIN), "--bridge", "--sock", sock],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                assert b2.stdin and b2.stdout
                b2.stdin.write(b'{"op":"lease_open","protocol":1,"client":"tern","conn_id":"bridge-stall","epoch":1}\n')
                b2.stdin.flush()
                ack2 = json.loads(b2.stdout.readline().decode("utf-8"))
                assert ack2["op"] == "lease_ack" and ack2["conn_id"] == "bridge-stall", ack2

                # Stop reading b2.stdout completely and flood > 500 KB of Tern mirror events to backpressure stdout pipe!
                stall_pad = "Z" * 2400
                for i in range(120):
                    b2.stdin.write((json.dumps({
                        "op": "emit",
                        "event_id": f"bstall-{i}",
                        "source": "tern_command",
                        "agent": "tern",
                        "event": "command_finished",
                        "session": f"bstall-{i}",
                        "tern_pane": "104",
                        "command_name": stall_pad,
                        "sim_route": "airpods_ok",
                    }) + "\n").encode("utf-8"))
                b2.stdin.flush()
                time.sleep(0.15)
                assert b2.poll() is None, f"Bridge exited prematurely during stdout stall: {b2.returncode}"
                assert send_uds(sock, {"event": "ping"})["lease_active"] is True

                # Close stdin while stdout is completely unread/stalled -> bridge MUST exit 0 and release lease within ms!
                t0_eof = time.perf_counter()
                b2.stdin.close()
                rc = b2.wait(timeout=1.5)
                eof_ms = (time.perf_counter() - t0_eof) * 1000.0
                assert rc == 0 and eof_ms < 500.0, f"Stalled bridge failed stdin EOF exit: rc={rc}, ms={eof_ms:.1f}"

                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    if send_uds(sock, {"event": "ping"})["lease_active"] is False:
                        break
                    time.sleep(0.02)
                assert send_uds(sock, {"event": "ping"})["lease_active"] is False, "Daemon lease stayed active after stalled bridge stdin EOF!"

                # P1-R04a: Bridge exits non-zero with fcntl_getfl_failed if STDIN_FILENO is closed/invalid (nonblock setup fails)
                bad_fd_res = subprocess.run(
                    [str(HOOK_BIN), "--bridge", "--sock", sock],
                    preexec_fn=lambda: os.close(0),
                    capture_output=True,
                    timeout=3.0,
                )
                assert bad_fd_res.returncode != 0 and "fcntl_getfl_failed" in bad_fd_res.stderr.decode("utf-8"), bad_fd_res

                # P1-R04b: Continuous high-frequency mirror flood from socket while stdout is backpressured ->
                # per-round read budget MUST prevent starving STDIN EOF!
                flood_sock = base / "flood_mock.sock"
                flood_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                flood_srv.bind(str(flood_sock))
                os.chmod(flood_sock, 0o600)
                flood_srv.listen(4)
                flood_srv.settimeout(0.2)
                flood_stop = threading.Event()
                flood_connected = threading.Event()
                mirror_chunk = (
                    json.dumps({"op": "mirror_event", "event_id": "m-flood", "event_seq": 1, "verdict": "enqueued", "command_name": "X" * 1800}) + "\n"
                ).encode("utf-8") * 4

                def _serve_flood_mock() -> None:
                    while not flood_stop.is_set():
                        try:
                            conn, _ = flood_srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with conn:
                            conn.settimeout(1.0)
                            first = conn.recv(4096)
                            if b'"ping"' in first:
                                conn.sendall(b'{"status":"ok","bridge_protocol":1}\n')
                                continue
                            flood_connected.set()
                            conn.settimeout(0.2)
                            while not flood_stop.is_set():
                                try:
                                    conn.sendall(mirror_chunk)
                                except (BrokenPipeError, ConnectionResetError, OSError):
                                    break
                                except socket.timeout:
                                    continue

                flood_thr = threading.Thread(target=_serve_flood_mock, daemon=True)
                flood_thr.start()
                b_flood = subprocess.Popen(
                    [str(HOOK_BIN), "--bridge", "--sock", str(flood_sock)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    assert b_flood.stdin and b_flood.stdout
                    b_flood.stdin.write(b'{"op":"lease_open","protocol":1,"client":"tern","conn_id":"bf","epoch":1}\n')
                    b_flood.stdin.flush()
                    assert flood_connected.wait(timeout=2.0), "Flood mock did not receive bridge connection"
                    time.sleep(0.1)  # Let continuous mirror flood saturate stdout pipe & keep sockFD continuously readable
                    t0_fl = time.perf_counter()
                    b_flood.stdin.close()
                    rc_fl = b_flood.wait(timeout=1.5)
                    fl_ms = (time.perf_counter() - t0_fl) * 1000.0
                    assert rc_fl == 0 and fl_ms < 500.0, f"P1-R04: Bridge starved stdin EOF under continuous mirror flood: rc={rc_fl}, ms={fl_ms:.1f}"
                finally:
                    flood_stop.set()
                    flood_srv.close()
                    if b_flood.poll() is None:
                        b_flood.kill()
                        b_flood.wait(timeout=2)
                    flood_thr.join(timeout=2.0)

                print(f"[PASS] T1.5: --bridge security, legacy probe, full-duplex, P1-04/P1-R04 nonblock check & per-round budget ({eof_ms:.1f}ms / flood-EOF {fl_ms:.1f}ms)")
            finally:
                if b2.poll() is None:
                    b2.kill()
                    b2.wait(timeout=2)
        finally:
            proc.terminate()
            proc.wait(timeout=3)


class CaptureUDSServer:
    """Minimal 0600 UDS server that captures every JSONL payload sent by hooks/extensions."""

    def __init__(self, sock_path: Path):
        self.sock_path = sock_path
        self.running = True
        self.payloads: list[dict] = []
        self._lock = threading.Lock()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if sock_path.exists():
            sock_path.unlink()
        self._srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        self._srv.listen(32)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while self.running:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(0.5)
                    buf = bytearray()
                    while len(buf) < 16_384:
                        part = conn.recv(4096)
                        if not part:
                            break
                        buf.extend(part)
                        if b"\n" in part:
                            break
                    line = buf.decode("utf-8", errors="replace").strip()
                    if line:
                        with self._lock:
                            self.payloads.append(json.loads(line))
                    conn.sendall(b'{"status":"enqueued"}\n')
                except OSError:
                    pass

    def take_all(self) -> list[dict]:
        with self._lock:
            out = list(self.payloads)
            self.payloads.clear()
            return out

    def close(self) -> None:
        self.running = False
        self._srv.close()
        self._thread.join(timeout=2.0)
        if self.sock_path.exists():
            self.sock_path.unlink()


def check_hook_tern_pane_tagging() -> None:
    """Ticket 02 Slice 1: Swift Hook + OMP/Pi TS extensions canonical [0, 2^53 - 1] tern_pane & term_program tagging."""
    with tempfile.TemporaryDirectory(prefix="vn-t02-hook-") as td:
        sock_path = Path(td) / "notify.sock"
        cap = CaptureUDSServer(sock_path)
        try:
            # Warm up hook binary
            subprocess.check_output(
                [str(HOOK_BIN), "--agent", "claude", "--event", "stop", "--sock", str(Path(td) / "missing.sock")],
                input=b"{}",
            )

            valid_cases = [
                ("0", "tern", "0", "tern"),
                ("  42  ", "tern", "42", "tern"),
                ("2220498092049", "tern", "2220498092049", "tern"),
                ("9007199254740991", "tern", "9007199254740991", "tern"),  # 2^53 - 1 exact upper bound
                ("77", "", "77", None),  # valid tern_pane without TERM_PROGRAM omits term_program
            ]
            for idx, (raw_pane, raw_tp, exp_pane, exp_tp) in enumerate(valid_cases):
                env = dict(os.environ)
                env["TERN_PANE"] = raw_pane
                if raw_tp:
                    env["TERM_PROGRAM"] = raw_tp
                else:
                    env.pop("TERM_PROGRAM", None)
                t0 = time.perf_counter()
                rc = subprocess.run(
                    [
                        str(HOOK_BIN),
                        "--agent", "claude",
                        "--event", "permission_prompt",
                        "--project", "myproj",
                        "--text", "hello",
                        "--include-context",
                        "--sock", str(sock_path),
                    ],
                    input=json.dumps({"session_id": f"sv-ok-{idx}", "tool_name": "Bash"}).encode("utf-8"),
                    env=env,
                    capture_output=True,
                )
                ms = (time.perf_counter() - t0) * 1000.0
                assert rc.returncode == 0 and ms < 80.0, f"Hook valid case {idx} failed: rc={rc.returncode}, ms={ms:.1f}"
            got_valid = cap.take_all()
            assert len(got_valid) == len(valid_cases), f"Expected {len(valid_cases)} payloads, got {len(got_valid)}"
            for idx, (p, (_rp, _rtp, exp_pane, exp_tp)) in enumerate(zip(got_valid, valid_cases)):
                assert p.get("tern_pane") == exp_pane, f"valid[{idx}] bad tern_pane: {p}"
                if exp_tp is None:
                    assert "term_program" not in p, f"valid[{idx}] unexpected term_program: {p}"
                else:
                    assert p.get("term_program") == exp_tp, f"valid[{idx}] bad term_program: {p}"
                assert p.get("project") == "myproj" and p.get("tool") == "Bash" and p.get("text") == "hello", p

            # Invalid / out-of-range / leading-zero / absent TERN_PANE must omit tern_pane & term_program
            invalid_panes: list[str | None] = [
                None,
                "",
                "   ",
                "01",
                "000123",
                "-1",
                "+42",
                "123abc",
                "12.34",
                "9007199254740992",   # 2^53 (out of safe exact range)
                "18446744073709551615",  # UInt64.max
                "999999999999999999999999",
            ]
            for idx, raw_pane in enumerate(invalid_panes):
                env = dict(os.environ)
                if raw_pane is None:
                    env.pop("TERN_PANE", None)
                else:
                    env["TERN_PANE"] = raw_pane
                env["TERM_PROGRAM"] = "iTerm.app"
                rc = subprocess.run(
                    [str(HOOK_BIN), "--agent", "claude", "--event", "stop", "--sock", str(sock_path)],
                    input=json.dumps({"session_id": f"sv-bad-{idx}"}).encode("utf-8"),
                    env=env,
                    capture_output=True,
                )
                assert rc.returncode == 0, rc
            got_invalid = cap.take_all()
            assert len(got_invalid) == len(invalid_panes), f"Expected {len(invalid_panes)}, got {len(got_invalid)}"
            for idx, p in enumerate(got_invalid):
                assert "tern_pane" not in p, f"invalid[{idx}] ({invalid_panes[idx]!r}) leaked tern_pane: {p}"
                assert "term_program" not in p, f"invalid[{idx}] ({invalid_panes[idx]!r}) leaked term_program: {p}"

            # OMP & Pi TypeScript extensions with BigInt validation
            bun_bin = shutil.which("bun")
            if not bun_bin:
                if os.environ.get("STRICT_TESTS") == "1":
                    raise AssertionError("STRICT_TESTS=1: bun is required for OMP/Pi tern_pane tests")
                print("[SKIP] T2.1 TS extensions tern_pane tagging (needs bun)")
            else:
                ts_driver = f"""
import piExt from {json.dumps(str(REPO / "integrations" / "pi-voice-notify.ts"))};
import ompExt from {json.dumps(str(REPO / "integrations" / "omp-voice-notify.ts"))};

function makeBus() {{
  const map = new Map();
  return {{
    on(name, fn) {{
      if (!map.has(name)) map.set(name, []);
      map.get(name).push(fn);
    }},
    async emit(name, ev, ctx) {{
      for (const fn of (map.get(name) || [])) await fn(ev, ctx);
    }},
  }};
}}

const piBus = makeBus();
piExt(piBus);
const ompBus = makeBus();
ompExt(ompBus);
const piTui = (sid) => ({{ mode: "tui", hasUI: true, sessionManager: {{ getSessionId: () => sid, getSessionFile: () => "" }} }});
const ompMain = (sid) => ({{ agent: {{ kind: "main" }}, mode: "tui", hasUI: true, sessionManager: {{ getSessionId: () => sid }} }});
const ompHeadless = (sid) => ({{ agent: {{ kind: "main" }}, mode: "json", hasUI: false, sessionManager: {{ getSessionId: () => sid }} }});

const cases = [
  ["0", "tern"],
  ["  2220498092049  ", "tern"],
  ["9007199254740991", "tern"],
  ["9007199254740992", "tern"],
  ["000123", "tern"],
  ["01", "tern"],
  ["-5", "tern"],
  ["abc", "tern"],
  ["", "iTerm.app"],
];

for (let i = 0; i < cases.length; i++) {{
  const [pane, tp] = cases[i];
  if (pane) process.env.TERN_PANE = pane; else delete process.env.TERN_PANE;
  if (tp) process.env.TERM_PROGRAM = tp; else delete process.env.TERM_PROGRAM;
  await ompBus.emit("session_stop", {{ last_assistant_message: {{ stopReason: "end_turn" }} }}, ompMain("omp-tp-" + i));
  await ompBus.emit("session_stop", {{ last_assistant_message: {{ stopReason: "end_turn" }} }}, ompHeadless("omp-hl-" + i));
  await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "end_turn" }}] }}, piTui("pi-tp-" + i));
  await piBus.emit("agent_settled", {{}}, piTui("pi-tp-" + i));
  await ompBus.emit("session_shutdown", {{}}, ompMain("drain"));
  await piBus.emit("session_shutdown", {{}}, piTui("drain"));
}}
"""
                ts_env = dict(os.environ)
                ts_env["VOICE_NOTIFY_SOCK"] = str(sock_path)
                subprocess.check_call([bun_bin, "-e", ts_driver], env=ts_env)
                ts_payloads = cap.take_all()
                by_sid = {p["session"]: p for p in ts_payloads}
                assert not any(s.startswith("omp-hl-") for s in by_sid), f"Headless OMP leaked: {by_sid.keys()}"
                expected_valid_ts = {0: "0", 1: "2220498092049", 2: "9007199254740991"}
                for prefix in ("omp-tp-", "pi-tp-"):
                    for i in range(9):
                        p = by_sid.get(f"{prefix}{i}")
                        assert p is not None, f"Missing {prefix}{i} in {sorted(by_sid.keys())}"
                        if i in expected_valid_ts:
                            assert p.get("tern_pane") == expected_valid_ts[i], f"{prefix}{i}: {p}"
                            assert p.get("term_program") == "tern", f"{prefix}{i}: {p}"
                        else:
                            assert "tern_pane" not in p, f"{prefix}{i} leaked tern_pane: {p}"
                            assert "term_program" not in p, f"{prefix}{i} leaked term_program: {p}"
            print("[PASS] T2.1: Swift Hook + OMP/Pi TS canonical [0, 2^53 - 1] tern_pane & term_program tagging")
        finally:
            cap.close()


def _wait_mirror(
    client: ControlClient,
    predicate,
    timeout: float = 3.0,
    desc: str = "mirror_event",
    collected: list[dict] | None = None,
) -> dict:
    """Read frames from ControlClient until a mirror_event matches predicate."""
    if collected is not None:
        for m in collected:
            if m.get("op") == "mirror_event" and predicate(m):
                return m
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = client.recv_line(timeout=max(0.05, deadline - time.monotonic()))
        if raw is None:
            raise AssertionError(f"ControlClient EOF while waiting for {desc}")
        obj = json.loads(raw.decode("utf-8"))
        if collected is not None:
            collected.append(obj)
        if obj.get("op") == "mirror_event" and predicate(obj):
            return obj
    raise AssertionError(f"Timed out waiting for {desc}")


def check_speak_policy_arbitration() -> None:
    """Ticket 02 Slice 2: Speak Policy modes, high-priority passthrough, multi-window fail-open, sim_frontmost, tern_test gates & legacy zero regression."""
    # T2.2a: Production mode (without --allow-sim-route) MUST reject sim_frontmost on short-conn & control frames
    with tempfile.TemporaryDirectory(prefix="vn-t02-prod-sim-") as td:
        base = Path(td)
        sock = str(base / "notify.sock")
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--dry-run-all"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "T2.2a prod daemon socket did not appear"

            for raw_fm in ("so.stencil.tern", "", None):
                r = send_uds(sock, {"agent": "claude", "event": "stop", "session": "p-fm", "tern_pane": "42", "sim_frontmost": raw_fm})
                assert r.get("status") == "sim_route_disabled", f"Prod accepted sim_frontmost={raw_fm!r}: {r}"

            with ControlClient(sock) as c_bad:
                c_bad.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "bad-fm", "epoch": 1, "sim_frontmost": "so.stencil.tern"})
                line = c_bad.recv_line(timeout=1.0)
                assert line is not None and json.loads(line.decode("utf-8")).get("status") == "sim_route_disabled", line

            with ControlClient(sock) as c_ok:
                c_ok.send_json({"op": "lease_open", "protocol": 1, "client": "tern", "conn_id": "ok-fm", "epoch": 1})
                assert c_ok.recv_op("lease_ack")["status"] == "ok"
                c_ok.send_json({"op": "lease_update", "sim_frontmost": "so.stencil.tern"})
                err1 = c_ok.recv_op("error")
                assert err1["status"] == "sim_route_disabled", err1
                c_ok.send_json({"op": "emit", "event_id": "fm-emit-prod", "source": "tern_native", "agent": "claude", "event": "stop", "tern_pane": "42", "sim_frontmost": None})
                err2 = c_ok.recv_op("error")
                assert err2["status"] == "sim_route_disabled" and err2["event_id"] == "fm-emit-prod", err2
            print("[PASS] T2.2a: production rejects sim_frontmost on short-conn, lease_open, lease_update & emit")
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    # T2.2b: Test mode (--allow-sim-route WITHOUT --dry-run-all):
    # - sim_frontmost ALONE (no sim_route, explicit dry_run=False) forces dry_run_play (or blocked_preplay, NEVER played)
    # - empty/null sim_route with dry_run=False also forces effectiveDryRun = true
    # - unknown sim_foo returns bad_sim_field
    with tempfile.TemporaryDirectory(prefix="vn-t02-sim-dry-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "ok", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            host_ping = send_uds(sock, {"event": "ping"})
            expected_action = "dry_run_play" if host_ping["allowed"] else "blocked_preplay"

            # 1) sim_frontmost ALONE without sim_route and with explicit dry_run=False!
            # P2-R03: Independently verify effective_dry_run == True on BOTH enqueued & terminal logs regardless of host mic state.
            r_fm_only = send_uds(sock, {"agent": "claude", "event": "stop", "session": "dry-fm-only", "tern_pane": "42", "sim_frontmost": "com.apple.Safari", "dry_run": False})
            assert r_fm_only["status"] == "enqueued", r_fm_only
            rows_fm = wait_for_log(
                log_path,
                lambda rows: any(row.get("event_id") == r_fm_only["event_id"] and row.get("action") == "enqueued" for row in rows)
                and any(row.get("event_id") == r_fm_only["event_id"] and row.get("action") in ("dry_run_play", "blocked_preplay") for row in rows),
                desc="sim_frontmost alone logged effective_dry_run without --dry-run-all",
            )
            fm_enq = next(row for row in rows_fm if row.get("event_id") == r_fm_only["event_id"] and row.get("action") == "enqueued")
            fm_term = next(row for row in rows_fm if row.get("event_id") == r_fm_only["event_id"] and row.get("action") in ("dry_run_play", "blocked_preplay"))
            assert fm_enq.get("effective_dry_run") is True, f"P2-R03: sim_frontmost alone did not set effective_dry_run=True on enqueue: {fm_enq}"
            assert fm_term.get("effective_dry_run") is True and fm_term.get("action") != "played", f"P2-R03: sim_frontmost alone terminal log missing effective_dry_run=True: {fm_term}"
            assert not any(row.get("action") == "played" for row in rows_fm), "sim_frontmost alone triggered real audio playback!"

            # 2) Empty string / null sim_route with explicit dry_run=False still forces effective_dry_run=True!
            for idx_e, empty_val in enumerate(("", None)):
                r_emp = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"dry-empty-sim-{idx_e}", "sim_route": empty_val, "dry_run": False})
                assert r_emp["status"] == "enqueued", r_emp
                rows_emp = wait_for_log(
                    log_path,
                    lambda rows, eid=r_emp["event_id"]: any(row.get("event_id") == eid and row.get("action") == "enqueued" for row in rows)
                    and any(row.get("event_id") == eid and row.get("action") in ("dry_run_play", "blocked_preplay") for row in rows),
                    desc=f"empty sim_route={empty_val!r} forced effective_dry_run",
                )
                emp_enq = next(row for row in rows_emp if row.get("event_id") == r_emp["event_id"] and row.get("action") == "enqueued")
                emp_term = next(row for row in rows_emp if row.get("event_id") == r_emp["event_id"] and row.get("action") in ("dry_run_play", "blocked_preplay"))
                assert emp_enq.get("effective_dry_run") is True and emp_term.get("effective_dry_run") is True, (emp_enq, emp_term)
                assert not any(row.get("action") == "played" for row in rows_emp), f"Empty sim_route={empty_val!r} triggered real playback!"

            # 3) Lease-level sim_frontmost (no event sim_*, explicit dry_run=False) also forces effective_dry_run=True!
            with ControlClient(sock) as c_lfm:
                c_lfm.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "dry-lease-fm",
                    "epoch": 1,
                    "sim_frontmost": "com.apple.Safari",
                })
                assert c_lfm.recv_op("lease_ack")["status"] == "ok"
                r_lfm = send_uds(sock, {"agent": "claude", "event": "stop", "session": "dry-lease-fm-ev", "tern_pane": "42", "dry_run": False})
                assert r_lfm["status"] == "enqueued", r_lfm
                rows_lfm = wait_for_log(
                    log_path,
                    lambda rows, eid=r_lfm["event_id"]: any(row.get("event_id") == eid and row.get("action") == "enqueued" for row in rows)
                    and any(row.get("event_id") == eid and row.get("action") in ("dry_run_play", "blocked_preplay") for row in rows),
                    desc="lease-level sim_frontmost forced effective_dry_run",
                )
                lfm_enq = next(row for row in rows_lfm if row.get("event_id") == r_lfm["event_id"] and row.get("action") == "enqueued")
                lfm_term = next(row for row in rows_lfm if row.get("event_id") == r_lfm["event_id"] and row.get("action") in ("dry_run_play", "blocked_preplay"))
                assert lfm_enq.get("effective_dry_run") is True and lfm_term.get("effective_dry_run") is True, (lfm_enq, lfm_term)
                assert not any(row.get("action") == "played" for row in rows_lfm)

            # 4) Unknown sim_* field rejected with bad_sim_field
            assert send_uds(sock, {"event": "ping", "sim_foo": "x"})["status"] == "bad_sim_field"
            assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "dry-bad-sim", "sim_foo": None})["status"] == "bad_sim_field"
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    # T2.2c: Full Speak Policy matrix, high_priority_passthrough, window_count >= 2 fail-open,
    # focused_pane_action keep/set/clear, nil & UserNotificationCenter fail-open, tern_test hard gates, external zero regression
    with tempfile.TemporaryDirectory(prefix="vn-t02-policy-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        wav_low_f0 = cache_dir / "lowf0.wav"
        wav_low_f0.write_bytes(b"RIFF")
        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "s", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "p", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:error#0": {"agent": "claude", "event": "error", "voice": "default", "text": "e", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "c", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "t", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            # Low-F0 clip (< 200 Hz) MUST be rejected by daemon F0 hard gate even for tern_test!
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "bad", "wav": str(wav_low_f0), "duration_s": 1.0, "f0_med_hz": 120.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--lease-ttl-sec", "30.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            pane_big = "2220498092049"
            pane_max = "9007199254740991"  # 2^53 - 1
            mirrors: list[dict] = []

            def sync_update(c: ControlClient, payload: dict) -> None:
                c.send_json(payload)
                c.send_json({"op": "heartbeat", "ts_ms": int(time.time() * 1000)})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    raw = c.recv_line(timeout=max(0.05, deadline - time.monotonic()))
                    assert raw is not None
                    obj = json.loads(raw.decode("utf-8"))
                    if obj.get("op") == "mirror_event":
                        mirrors.append(obj)
                    elif obj.get("op") == "heartbeat_ack":
                        return
                raise AssertionError("Timed out syncing lease_update via heartbeat")

            with ControlClient(sock) as ctrl:
                # 1. muted = true: suppresses Tern-governed events (even high priority), does NOT write recentKeys,
                #    and does NOT affect external Hooks without tern_pane!
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "pol-1",
                    "epoch": 1,
                    "app_bundle_id": "so.stencil.tern",
                    "policy": {"mode": "always", "muted": True, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "set",
                    "focused_pane": pane_big,
                })
                assert ctrl.recv_op("lease_ack")["status"] == "ok"

                r_m1 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "muted-retry-s", "tern_pane": pane_big, "sim_route": "airpods_ok"})
                assert r_m1["status"] == "suppressed_muted", r_m1
                m1 = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_m1["event_id"], desc="suppressed_muted mirror", collected=mirrors)
                assert m1["verdict"] == "suppressed_muted", m1

                r_m_hi = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "muted-hi", "tern_pane": pane_big, "sim_route": "airpods_ok"})
                assert r_m_hi["status"] == "suppressed_muted", r_m_hi

                ctrl.send_json({"op": "emit", "event_id": "cmd-muted", "source": "tern_command", "agent": "tern", "event": "command_finished", "tern_pane": pane_big, "command_name": "cargo", "sim_route": "airpods_ok"})
                m_cmd = _wait_mirror(ctrl, lambda m: m.get("event_id") == "cmd-muted", desc="tern_command muted mirror", collected=mirrors)
                assert m_cmd["verdict"] == "suppressed_muted", m_cmd

                # P0-04: Short connection spoofing source="tern_test" MUST be forced to "hook" and suppressed while muted!
                r_spoof_muted = send_uds(sock, {
                    "source": "tern_test",
                    "agent": "claude",
                    "event": "stop",
                    "session": "spoof-muted-1",
                    "tern_pane": pane_big,
                    "sim_route": "airpods_ok",
                })
                assert r_spoof_muted["status"] == "suppressed_muted", (
                    f"P0-04: short-conn spoofed source=tern_test bypassed muted policy: {r_spoof_muted}"
                )

                # Control-channel emit rejects invalid source values with bad_source
                ctrl.send_json({
                    "op": "emit",
                    "event_id": "bad-src-1",
                    "source": "hook",
                    "agent": "claude",
                    "event": "stop",
                    "tern_pane": pane_big,
                    "sim_route": "airpods_ok",
                })
                err_src = ctrl.recv_op("error")
                assert err_src["status"] == "bad_source" and err_src.get("event_id") == "bad-src-1", err_src

                # External Hook WITHOUT tern_pane must still speak even while Tern is muted,
                # AND P1-08: must NEVER be mirrored to the Tern control session!
                r_ext = send_uds(sock, {
                    "agent": "claude",
                    "event": "stop",
                    "session": "ext-while-muted",
                    "text": "EXTERNAL_SECRET_SUMMARY",
                    "sim_route": "airpods_ok",
                })
                assert r_ext["status"] == "enqueued", r_ext
                wait_for_log(
                    log_path,
                    lambda rows: any(r.get("event_id") == r_ext["event_id"] and r.get("action") == "dry_run_play" for r in rows),
                    desc="external played while muted",
                )
                # Flush control channel via heartbeat and assert external Hook was NEVER mirrored!
                sync_update(ctrl, {"op": "lease_update", "focused_pane_action": "keep"})
                assert not any(m.get("event_id") == r_ext["event_id"] for m in mirrors), (
                    f"P1-08: external no-pane Hook leaked into Tern control session mirrors: {[m for m in mirrors if m.get('event_id') == r_ext['event_id']]}"
                )

                # tern_test bypasses muted=true, still obeys mic busy/unknown & F0 >= 200 Hz hard gates!
                ctrl.send_json({"op": "emit", "event_id": "test-ok-muted", "source": "tern_test", "agent": "tern", "event": "stop", "session": "t1", "sim_route": "airpods_ok"})
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "test-ok-muted" and m.get("verdict") == "enqueued", desc="tern_test enqueued", collected=mirrors)
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "test-ok-muted" and m.get("verdict") == "dry_run_play", desc="tern_test dry_run_play", collected=mirrors)

                ctrl.send_json({"op": "emit", "event_id": "test-mic-busy", "source": "tern_test", "agent": "tern", "event": "stop", "session": "t2", "sim_route": "airpods_call"})
                m_tb = _wait_mirror(ctrl, lambda m: m.get("event_id") == "test-mic-busy" and m.get("verdict") == "blocked_mic_busy", desc="tern_test blocked_mic_busy", collected=mirrors)
                assert m_tb["verdict"] == "blocked_mic_busy", m_tb

                ctrl.send_json({"op": "emit", "event_id": "test-mic-unk", "source": "tern_test", "agent": "tern", "event": "stop", "session": "t3", "sim_route": "mic_unknown"})
                m_tu = _wait_mirror(ctrl, lambda m: m.get("event_id") == "test-mic-unk" and m.get("verdict") == "blocked_mic_unknown", desc="tern_test blocked_mic_unknown", collected=mirrors)
                assert m_tu["verdict"] == "blocked_mic_unknown", m_tu

                ctrl.send_json({"op": "emit", "event_id": "test-low-f0", "source": "tern_test", "agent": "tern", "event": "error", "session": "t4", "sim_route": "airpods_ok"})
                m_f0 = _wait_mirror(ctrl, lambda m: m.get("event_id") == "test-low-f0" and m.get("verdict") == "no_safe_clip", desc="tern_test F0 gate rejected", collected=mirrors)
                assert m_f0["verdict"] == "no_safe_clip", m_f0

                # 2. Unmute -> mode=always: exact same dedupKey as r_m1 MUST NOT be dedup_dropped!
                sync_update(ctrl, {"op": "lease_update", "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True}})
                r_unm = send_uds(sock, {"agent": "claude", "event": "stop", "session": "muted-retry-s", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_unm["status"] == "enqueued", f"suppressed_muted polluted recentKeys: {r_unm}"
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_unm["event_id"] and m.get("verdict") == "dry_run_play", desc="unmuted retry played", collected=mirrors)

                # P0-04: Short connection spoofing source="tern_test" MUST still obey Layer 3 same-source dedup!
                r_sp1 = send_uds(sock, {"source": "tern_test", "agent": "claude", "event": "stop", "session": "spoof-dedup-s", "tern_pane": pane_big, "sim_route": "airpods_ok"})
                r_sp2 = send_uds(sock, {"source": "tern_test", "agent": "claude", "event": "stop", "session": "spoof-dedup-s", "tern_pane": pane_big, "sim_route": "airpods_ok"})
                assert r_sp1["status"] == "enqueued" and r_sp2["status"] == "dedup_dropped", (
                    f"P0-04: short-conn spoofed source=tern_test bypassed Layer 3 dedup: {r_sp1}, {r_sp2}"
                )

                # 3. mode=unfocused_pane with window_count=1 & focused_pane=pane_big
                sync_update(ctrl, {
                    "op": "lease_update",
                    "policy": {"mode": "unfocused_pane", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "set",
                    "focused_pane": pane_big,
                })
                # Same pane + Tern frontmost -> suppressed_focus (and must NOT pollute recentKeys!)
                r_f1 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "focus-retry-s", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_f1["status"] == "suppressed_focus", r_f1
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_f1["event_id"] and m.get("verdict") == "suppressed_focus", desc="unfocused_pane suppressed_focus", collected=mirrors)

                # Verify suppressed_focus did NOT write recentKeys: same session in background speaks immediately!
                r_f1_bg = send_uds(sock, {"agent": "claude", "event": "stop", "session": "focus-retry-s", "tern_pane": pane_big, "sim_frontmost": "com.apple.Safari", "sim_route": "airpods_ok"})
                assert r_f1_bg["status"] == "enqueued", f"suppressed_focus polluted recentKeys: {r_f1_bg}"

                # High-priority passthrough ON: permission_prompt, permission_request, error ALL pass through!
                for hp_ev in ("permission_prompt", "permission_request", "error"):
                    r_hp = send_uds(sock, {"agent": "claude", "event": hp_ev, "session": f"hp-on-{hp_ev}", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                    assert r_hp["status"] == "enqueued", f"high_priority_passthrough=True failed for {hp_ev}: {r_hp}"

                # High-priority passthrough OFF: permission_prompt & error suppressed on focused pane!
                sync_update(ctrl, {"op": "lease_update", "policy": {"high_priority_passthrough": False}})
                for hp_ev in ("permission_prompt", "error"):
                    r_hp_off = send_uds(sock, {"agent": "claude", "event": hp_ev, "session": f"hp-off-{hp_ev}", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                    assert r_hp_off["status"] == "suppressed_focus", f"high_priority_passthrough=False should suppress {hp_ev}: {r_hp_off}"

                # Different pane (2^53 - 1) speaks even when Tern is frontmost & window_count == 1
                r_other = send_uds(sock, {"agent": "claude", "event": "stop", "session": "other-pane-s", "tern_pane": pane_max, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_other["status"] == "enqueued", r_other

                # focused_pane_action = "keep" preserves pane_big
                sync_update(ctrl, {"op": "lease_update", "window_count": 1, "focused_pane_action": "keep"})
                r_keep = send_uds(sock, {"agent": "claude", "event": "stop", "session": "keep-check", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_keep["status"] == "suppressed_focus", f"focused_pane_action=keep lost focused_pane: {r_keep}"

                # focused_pane_action = "clear" clears focused_pane (without JSON null) -> pane_big now speaks!
                sync_update(ctrl, {"op": "lease_update", "focused_pane_action": "clear"})
                r_clr = send_uds(sock, {"agent": "claude", "event": "stop", "session": "clear-check", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_clr["status"] == "enqueued", f"focused_pane_action=clear did not clear focused_pane: {r_clr}"

                # Set focused_pane to 2^53 - 1 and verify multi-window window_count >= 2 honest fail-open!
                sync_update(ctrl, {"op": "lease_update", "window_count": 1, "focused_pane_action": "set", "focused_pane": pane_max})
                r_max_sup = send_uds(sock, {"agent": "claude", "event": "stop", "session": "max-pane-sup", "tern_pane": pane_max, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_max_sup["status"] == "suppressed_focus", r_max_sup

                sync_update(ctrl, {"op": "lease_update", "window_count": 2, "focused_pane_action": "keep"})
                r_multi = send_uds(sock, {"agent": "claude", "event": "stop", "session": "multi-win-fo", "tern_pane": pane_max, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_multi["status"] == "enqueued", f"window_count=2 must fail-open in unfocused_pane: {r_multi}"

                # sim_frontmost = nil and com.apple.UserNotificationCenter MUST fail-open even when window_count == 1!
                sync_update(ctrl, {"op": "lease_update", "window_count": 1, "focused_pane_action": "keep"})
                for label, fm_val in (("nil", None), ("unc", "com.apple.UserNotificationCenter")):
                    r_fo = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"fo-{label}", "tern_pane": pane_max, "sim_frontmost": fm_val, "sim_route": "airpods_ok"})
                    assert r_fo["status"] == "enqueued", f"unfocused_pane failed to fail-open for {label}: {r_fo}"

                # 4. mode=background_only: suppresses ANY pane when Tern is frontmost (even window_count=2 & unfocused pane)
                sync_update(ctrl, {
                    "op": "lease_update",
                    "policy": {"mode": "background_only", "muted": False, "high_priority_passthrough": True},
                    "window_count": 2,
                })
                r_bg_sup = send_uds(sock, {"agent": "claude", "event": "stop", "session": "bg-sup-1", "tern_pane": "100", "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_bg_sup["status"] == "suppressed_focus", r_bg_sup
                r_bg_hp = send_uds(sock, {"agent": "claude", "event": "error", "session": "bg-hp-1", "tern_pane": "100", "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
                assert r_bg_hp["status"] == "enqueued", r_bg_hp
                # Fail-open on nil / UserNotificationCenter / other app
                for label, fm_val in (("nil", None), ("unc", "com.apple.UserNotificationCenter"), ("safari", "com.apple.Safari")):
                    r_bg_ok = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"bg-ok-{label}", "tern_pane": "100", "sim_frontmost": fm_val, "sim_route": "airpods_ok"})
                    assert r_bg_ok["status"] == "enqueued", f"background_only failed for {label}: {r_bg_ok}"

                # Re-mute before closing lease to verify immediate release on disconnect
                sync_update(ctrl, {"op": "lease_update", "policy": {"muted": True}})

            # 5. After lease closes, even a Hook carrying tern_pane speaks with 100% legacy behavior!
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if send_uds(sock, {"event": "ping"})["lease_active"] is False:
                    break
                time.sleep(0.02)
            assert send_uds(sock, {"event": "ping"})["lease_active"] is False
            r_nolease = send_uds(sock, {"agent": "claude", "event": "stop", "session": "no-lease-s", "tern_pane": pane_big, "sim_frontmost": "so.stencil.tern", "sim_route": "airpods_ok"})
            assert r_nolease["status"] == "enqueued", f"After lease close, Hook must follow legacy behavior: {r_nolease}"
            wait_for_log(
                log_path,
                lambda rows: any(r.get("event_id") == r_nolease["event_id"] and r.get("action") == "dry_run_play" for r in rows),
                desc="post-lease hook played normally",
            )
            print("[PASS] T2.2b/c: Speak Policy 4 modes, high-prio passthrough, multi-win & nil/UNC fail-open, focus actions, tern_test gates & no-lease zero regression")
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def check_dual_source_fusion_and_holdback() -> None:
    """Ticket 02 Slice 3: Instance-scoped Hook-Backed Pane, 400 ms Dual-Source Holdback, semantic classes, race boundary & atomic rollback."""
    with tempfile.TemporaryDirectory(prefix="vn-t02-fusion-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "cs", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "cp", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:error#0": {"agent": "claude", "event": "error", "voice": "default", "text": "ce", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "ts", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "tn", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "te", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "tp", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        tts_sock = base / "tts.sock"

        # Controllable mock TTS server to pause workerLoop deterministically during the eviction rollback test
        tts_hold_gate = threading.Event()
        tts_worker_entered = threading.Event()
        tts_stop = threading.Event()
        tts_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        tts_srv.bind(str(tts_sock))
        os.chmod(tts_sock, 0o600)
        tts_srv.listen(8)
        tts_srv.settimeout(0.1)

        def _serve_mock_tts() -> None:
            while not tts_stop.is_set():
                try:
                    conn, _ = tts_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(1.0)
                    _ = conn.recv(4096)
                    tts_worker_entered.set()
                    tts_hold_gate.wait(timeout=3.0)
                    try:
                        conn.sendall(b'{"status":"error","error":"mock_hold_done"}\n')
                    except OSError:
                        pass

        tts_thread = threading.Thread(target=_serve_mock_tts, daemon=True)
        tts_thread.start()

        # Use default 400 ms holdback explicitly!
        proc = subprocess.Popen(
            [
                str(DAEMON_BIN),
                "--base-dir", str(base),
                "--tts-sock", str(tts_sock),
                "--allow-sim-route",
                "--dry-run-all",
                "--lease-ttl-sec", "60.0",
                "--holdback-ms", "400",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "T2.3 daemon socket did not appear"

            mirrors: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "fusion-1",
                    "epoch": 1,
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                })
                assert ctrl.recv_op("lease_ack")["status"] == "ok"

                # --- Case 1: Same pane Claude -> exit -> hookless ACP -> Claude (all well within 3 s!) ---
                pane_cycle = "2220498092049"
                r_c1 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "cyc-c1", "tern_pane": pane_cycle, "sim_route": "airpods_ok"})
                assert r_c1["status"] == "enqueued", r_c1
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_c1["event_id"] and m.get("verdict") == "dry_run_play", desc="cycle Claude 1 played", collected=mirrors)

                # Same generation native stop -> suppressed_dual_source immediately!
                ctrl.send_json({"op": "emit", "event_id": "cyc-nat-sup", "source": "tern_native", "agent": "claude", "event": "stop", "session": "cyc-n1", "tern_pane": pane_cycle, "sim_route": "airpods_ok"})
                m_ns = _wait_mirror(ctrl, lambda m: m.get("event_id") == "cyc-nat-sup", desc="cycle native suppressed", collected=mirrors)
                assert m_ns["verdict"] == "suppressed_dual_source", m_ns

                # Claude exits -> pane_lifecycle(agent_exited) clears Hook-Backed Pane & advances generation!
                ctrl.send_json({"op": "pane_lifecycle", "tern_pane": pane_cycle, "kind": "agent_exited"})
                # Hookless ACP starts in the SAME pane and finishes immediately (< 1 s since Claude 1!) -> MUST speak after 400 ms Holdback!
                t0_acp = time.perf_counter()
                ctrl.send_json({"op": "emit", "event_id": "cyc-acp-play", "source": "tern_native", "agent": "claude", "event": "stop", "session": "cyc-acp", "tern_pane": pane_cycle, "sim_route": "airpods_ok"})
                m_acp = _wait_mirror(ctrl, lambda m: m.get("event_id") == "cyc-acp-play" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="cycle hookless ACP played", collected=mirrors)
                acp_ms = (time.perf_counter() - t0_acp) * 1000.0
                assert acp_ms >= 350.0, f"Hookless ACP did not wait for 400 ms Holdback: {acp_ms:.1f}ms"
                assert m_acp["native_observed"] is True and m_acp["native_notification_class"] == "turn_finished", m_acp

                # Hookless ACP exits -> Claude runs again in the SAME pane -> Hook speaks & suppresses same-gen native!
                ctrl.send_json({"op": "pane_lifecycle", "tern_pane": pane_cycle, "kind": "agent_exited"})
                r_c2 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "cyc-c2", "tern_pane": pane_cycle, "sim_route": "airpods_ok"})
                assert r_c2["status"] == "enqueued", r_c2
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_c2["event_id"] and m.get("verdict") == "dry_run_play", desc="cycle Claude 2 played", collected=mirrors)
                ctrl.send_json({"op": "emit", "event_id": "cyc-nat-sup2", "source": "tern_native", "agent": "claude", "event": "stop", "session": "cyc-n2", "tern_pane": pane_cycle, "sim_route": "airpods_ok"})
                m_ns2 = _wait_mirror(ctrl, lambda m: m.get("event_id") == "cyc-nat-sup2", desc="cycle native 2 suppressed", collected=mirrors)
                assert m_ns2["verdict"] == "suppressed_dual_source", m_ns2

                # --- Case 1b (P1-04): Consecutive hookless native Agents in SAME pane with FIXED session="tern:<pane>" ---
                pane_native_gen = "42"
                fixed_sess = f"tern:{pane_native_gen}"
                ctrl.send_json({"op": "emit", "event_id": "p104-gen0-a", "source": "tern_native", "agent": "tern", "event": "stop", "session": fixed_sess, "tern_pane": pane_native_gen, "sim_route": "airpods_ok"})
                m_g0a = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p104-gen0-a" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-04 gen0 native played", collected=mirrors)
                assert m_g0a["verdict"] == "dry_run_play", m_g0a

                # Same generation repeat with same fixed session MUST still be dedup_dropped by Layer 3
                ctrl.send_json({"op": "emit", "event_id": "p104-gen0-dup", "source": "tern_native", "agent": "tern", "event": "stop", "session": fixed_sess, "tern_pane": pane_native_gen, "sim_route": "airpods_ok"})
                m_g0dup = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p104-gen0-dup" and m.get("verdict") == "dedup_dropped", timeout=2.0, desc="P1-04 same-gen duplicate deduped", collected=mirrors)
                assert m_g0dup["verdict"] == "dedup_dropped", m_g0dup

                # Instance A exits -> pane_lifecycle(agent_exited) increments generation -> Instance B with SAME fixed session="tern:42" within 10s MUST speak!
                ctrl.send_json({"op": "pane_lifecycle", "tern_pane": pane_native_gen, "kind": "agent_exited"})
                ctrl.send_json({"op": "emit", "event_id": "p104-gen1-b", "source": "tern_native", "agent": "tern", "event": "stop", "session": fixed_sess, "tern_pane": pane_native_gen, "sim_route": "airpods_ok"})
                m_g1b = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p104-gen1-b" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-04 gen1 new native instance played despite fixed session", collected=mirrors)
                assert m_g1b["verdict"] == "dry_run_play", m_g1b

                # --- Case 2: 800 ms consecutive same-source Hooks (Bash -> Edit) BOTH speak! ---
                pane_tools = "501"
                r_bash = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "tools-s1", "dedup_tool": "Bash", "tern_pane": pane_tools, "sim_route": "airpods_ok"})
                assert r_bash["status"] == "enqueued", r_bash
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_bash["event_id"] and m.get("verdict") == "dry_run_play", desc="Bash approval played", collected=mirrors)
                time.sleep(0.8)  # 800 ms (< 3 s cross-source window!)
                r_edit = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "tools-s1", "dedup_tool": "Edit", "tern_pane": pane_tools, "sim_route": "airpods_ok"})
                assert r_edit["status"] == "enqueued", f"Same-source Edit 800 ms after Bash was wrongly suppressed: {r_edit}"
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_edit["event_id"] and m.get("verdict") == "dry_run_play", desc="Edit approval played", collected=mirrors)
                # Distinct source native needs_input on same pane IS still suppressed
                ctrl.send_json({"op": "emit", "event_id": "tools-nat-sup", "source": "tern_native", "agent": "claude", "event": "needs_input", "session": "tools-n1", "tern_pane": pane_tools, "sim_route": "airpods_ok"})
                m_tns = _wait_mirror(ctrl, lambda m: m.get("event_id") == "tools-nat-sup", desc="tools native suppressed", collected=mirrors)
                assert m_tns["verdict"] == "suppressed_dual_source", m_tns

                # --- Case 3: stop -> error within 200 ms: error is its own semantic class and MUST speak! ---
                pane_se = "502"
                r_stop = send_uds(sock, {"agent": "claude", "event": "stop", "session": "se-1", "tern_pane": pane_se, "sim_route": "airpods_ok"})
                assert r_stop["status"] == "enqueued", r_stop
                time.sleep(0.2)
                ctrl.send_json({"op": "emit", "event_id": "se-err-nat", "source": "tern_native", "agent": "claude", "event": "error", "session": "se-2", "tern_pane": pane_se, "sim_route": "airpods_ok"})
                m_err = _wait_mirror(ctrl, lambda m: m.get("event_id") == "se-err-nat" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="stop->error 200ms played", collected=mirrors)
                assert m_err["verdict"] == "dry_run_play", m_err

                # --- Case 4: Pending error Holdback MUST NOT be cancelled by permission_prompt or stop! ---
                pane_pe = "503"
                ctrl.send_json({"op": "emit", "event_id": "pe-err-hold", "source": "tern_native", "agent": "claude", "event": "error", "session": "pe-e", "tern_pane": pane_pe, "sim_route": "airpods_ok"})
                time.sleep(0.1)
                r_pp = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "pe-pp", "tern_pane": pane_pe, "sim_route": "airpods_ok"})
                assert r_pp["status"] == "enqueued", r_pp
                m_pp = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_pp["event_id"] and m.get("verdict") == "enqueued", desc="permission_prompt enqueued alongside pending error", collected=mirrors)
                assert m_pp["native_observed"] is False, f"permission_prompt wrongly inherited native_observed from unrelated error: {m_pp}"
                r_st2 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "pe-st", "tern_pane": pane_pe, "sim_route": "airpods_ok"})
                assert r_st2["status"] == "enqueued", r_st2
                # Pending error must still fire and play after 400 ms!
                m_pe_err = _wait_mirror(ctrl, lambda m: m.get("event_id") == "pe-err-hold" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="pending error survived permission_prompt & stop", collected=mirrors)
                assert m_pe_err["verdict"] == "dry_run_play", m_pe_err

                # --- Case 5: Hook cancelling matching pending native Holdback inherits native_observed & native_notification_class ---
                pane_inh = "504"
                ctrl.send_json({"op": "emit", "event_id": "inh-nat-ni", "source": "tern_native", "agent": "claude", "event": "needs_input", "session": "inh-n", "tern_pane": pane_inh, "sim_route": "airpods_ok"})
                time.sleep(0.1)
                r_inh = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "inh-h", "tern_pane": pane_inh, "sim_route": "airpods_ok"})
                assert r_inh["status"] == "enqueued", r_inh
                m_nat_can = _wait_mirror(ctrl, lambda m: m.get("event_id") == "inh-nat-ni", desc="native needs_input cancelled by hook", collected=mirrors)
                assert m_nat_can["verdict"] == "suppressed_dual_source" and m_nat_can["reason"] == "hook_cancelled_holdback", m_nat_can
                m_hk_enq = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_inh["event_id"] and m.get("verdict") == "enqueued", desc="hook enqueued with inherited native_observed", collected=mirrors)
                m_hk_play = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_inh["event_id"] and m.get("verdict") == "dry_run_play", desc="hook played with inherited native_observed", collected=mirrors)
                assert m_hk_enq["native_observed"] is True and m_hk_enq["native_notification_class"] == "needs_attention", m_hk_enq
                assert m_hk_play["native_observed"] is True and m_hk_play["native_notification_class"] == "needs_attention", m_hk_play

                # --- Case 6: 399 / 400 / 401 ms Holdback race boundary (strictly 1 enqueued & 1 suppressed_dual_source!) ---
                for idx_b, delay_ms in enumerate((200, 399, 400, 401, 460)):
                    pane_b = str(600 + idx_b)
                    nat_id = f"race-nat-{delay_ms}"
                    ctrl.send_json({"op": "emit", "event_id": nat_id, "source": "tern_native", "agent": "tern", "event": "stop", "session": f"rb-n-{idx_b}", "tern_pane": pane_b, "sim_route": "airpods_ok"})
                    time.sleep(delay_ms / 1000.0)
                    r_hk = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"rb-h-{idx_b}", "tern_pane": pane_b, "sim_route": "airpods_ok"})
                    hk_id = r_hk["event_id"]
                    # Wait until BOTH event_ids have reached a terminal decision (dry_run_play or suppressed_dual_source)
                    m_nat = _wait_mirror(
                        ctrl,
                        lambda m, nid=nat_id: m.get("event_id") == nid and m.get("verdict") in ("dry_run_play", "suppressed_dual_source"),
                        timeout=2.0,
                        desc=f"race {delay_ms}ms native outcome",
                        collected=mirrors,
                    )
                    m_hk = _wait_mirror(
                        ctrl,
                        lambda m, hid=hk_id: m.get("event_id") == hid and m.get("verdict") in ("dry_run_play", "suppressed_dual_source"),
                        timeout=2.0,
                        desc=f"race {delay_ms}ms hook outcome",
                        collected=mirrors,
                    )
                    outcomes = sorted([m_nat["verdict"], m_hk["verdict"]])
                    assert outcomes == ["dry_run_play", "suppressed_dual_source"], (
                        f"Holdback {delay_ms}ms boundary violated single-winner invariant: native={m_nat['verdict']}, hook={m_hk['verdict']}"
                    )
                    if delay_ms == 200:
                        assert m_hk["verdict"] == "dry_run_play" and m_nat["verdict"] == "suppressed_dual_source"
                    elif delay_ms == 460:
                        assert m_nat["verdict"] == "dry_run_play" and m_hk["verdict"] == "suppressed_dual_source"

                # --- Case 7: Atomic crossSourceRecent rollback on route block (blocked_mic_busy) ---
                pane_rb = "510"
                ctrl.send_json({"op": "emit", "event_id": "rb-nat-block", "source": "tern_native", "agent": "tern", "event": "stop", "session": "rb-s1", "tern_pane": pane_rb, "sim_route": "airpods_call"})
                m_rb = _wait_mirror(ctrl, lambda m: m.get("event_id") == "rb-nat-block" and m.get("verdict") == "blocked_mic_busy", timeout=2.0, desc="native blocked_mic_busy", collected=mirrors)
                assert m_rb["verdict"] == "blocked_mic_busy", m_rb
                # Immediately send Hook stop on same pane (well within 3 s!) -> MUST NOT be suppressed_dual_source!
                r_rb_hk = send_uds(sock, {"agent": "claude", "event": "stop", "session": "rb-s2", "tern_pane": pane_rb, "sim_route": "airpods_ok"})
                assert r_rb_hk["status"] == "enqueued", f"Route-block did not roll back crossSourceRecent: {r_rb_hk}"
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_rb_hk["event_id"] and m.get("verdict") == "dry_run_play", desc="post-block hook played", collected=mirrors)

                # Reverse direction for error (exempt from hookBackedInstances): Hook error blocked -> native error speaks!
                pane_rb_err = "511"
                r_err_blk = send_uds(sock, {"agent": "claude", "event": "error", "session": "rbe-1", "tern_pane": pane_rb_err, "sim_route": "airpods_call"})
                assert r_err_blk["status"] == "enqueued", r_err_blk
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_err_blk["event_id"] and m.get("verdict") == "blocked_mic_busy", desc="hook error blocked", collected=mirrors)
                ctrl.send_json({"op": "emit", "event_id": "rbe-nat-ok", "source": "tern_native", "agent": "claude", "event": "error", "session": "rbe-2", "tern_pane": pane_rb_err, "sim_route": "airpods_ok"})
                m_rbe = _wait_mirror(ctrl, lambda m: m.get("event_id") == "rbe-nat-ok" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="post-block native error played", collected=mirrors)
                assert m_rbe["verdict"] == "dry_run_play", m_rbe

                # --- Case 8: Atomic crossSourceRecent rollback on deterministic queue eviction (overflow_dropped) ---
                pane_evict = "512"
                tts_worker_entered.clear()
                tts_hold_gate.clear()
                # Step 1: Enqueue a blocker with custom text so workerLoop pauses inside requestRuntimeTTS
                r_blk = send_uds(sock, {"agent": "claude", "event": "stop", "session": "ev-blocker", "text": "hold-worker", "sim_route": "airpods_ok"})
                assert r_blk["status"] == "enqueued", r_blk
                assert tts_worker_entered.wait(timeout=2.0), "Worker did not enter mock TTS hold!"

                # Step 2: Emit tern_native stop on pane_evict -> waits 400 ms -> enters queue slot 1 (oldest prio 1!)
                ctrl.send_json({"op": "emit", "event_id": "ev-victim-nat", "source": "tern_native", "agent": "tern", "event": "stop", "session": "ev-v", "tern_pane": pane_evict, "sim_route": "airpods_ok"})
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "ev-victim-nat" and m.get("verdict") == "enqueued", timeout=2.0, desc="eviction victim enqueued", collected=mirrors)

                # Step 3: Fill remaining 4 queue slots with newer prio-1 stops, then send a prio-3 permission_prompt to evict ev-victim-nat!
                for k in range(4):
                    rf = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"ev-fill-{k}", "sim_route": "airpods_ok"})
                    assert rf["status"] == "enqueued", rf
                r_evictor = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "ev-hi", "sim_route": "airpods_ok"})
                assert r_evictor["status"] == "enqueued", r_evictor
                m_ev = _wait_mirror(ctrl, lambda m: m.get("event_id") == "ev-victim-nat" and m.get("verdict") == "overflow_dropped", timeout=2.0, desc="eviction victim overflow_dropped", collected=mirrors)
                assert m_ev["reason"] == "queue_evicted", m_ev

                # Release worker and immediately send Hook stop on pane_evict (well within 3 s!) -> MUST NOT be suppressed_dual_source!
                tts_hold_gate.set()
                time.sleep(0.1)
                r_after_ev = send_uds(sock, {"agent": "claude", "event": "stop", "session": "ev-retry-hk", "tern_pane": pane_evict, "sim_route": "airpods_ok"})
                assert r_after_ev["status"] == "enqueued", f"Queue eviction did not roll back crossSourceRecent: {r_after_ev}"
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_after_ev["event_id"] and m.get("verdict") == "dry_run_play", timeout=3.0, desc="post-eviction hook played", collected=mirrors)

                # --- Case 9 (P0-02): Authoritative daemon execution_generation ---
                # 9a) Fresh pane receives Hook stop first (daemon gen 0), then native stop carrying execution_generation=1 -> MUST NOT double-speak!
                pane_gen0 = "520"
                r_g0_hk = send_uds(sock, {"agent": "claude", "event": "stop", "session": "p02-g0-hk", "tern_pane": pane_gen0, "sim_route": "airpods_ok"})
                assert r_g0_hk["status"] == "enqueued", r_g0_hk
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_g0_hk["event_id"] and m.get("verdict") == "dry_run_play", desc="P0-02 fresh pane hook played", collected=mirrors)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p02-g0-nat-with-gen1",
                    "source": "tern_native",
                    "agent": "claude",
                    "event": "stop",
                    "session": "p02-g0-nat",
                    "tern_pane": pane_gen0,
                    "execution_generation": 1,
                    "sim_route": "airpods_ok",
                })
                m_g0_nat = _wait_mirror(
                    ctrl,
                    lambda m: m.get("event_id") == "p02-g0-nat-with-gen1" and m.get("verdict") in ("suppressed_dual_source", "dry_run_play"),
                    timeout=2.0,
                    desc="P0-02 fresh pane native suppressed",
                    collected=mirrors,
                )
                assert m_g0_nat["verdict"] == "suppressed_dual_source", f"P0-02 double-spoke on fresh pane when native sent execution_generation=1: {m_g0_nat}"

                # 9b) Advance pane to generation 8 via pane_lifecycle, then simulate plugin reload (new lease)
                #     sending hookless ACP native stop with client-reset execution_generation=1 -> MUST play (no stale_generation silence)!
                pane_reload = "521"
                for _step in range(8):
                    ctrl.send_json({"op": "pane_lifecycle", "tern_pane": pane_reload, "kind": "agent_exited"})
                ctrl.send_json({"op": "heartbeat", "ts_ms": 8888})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

            # Open brand new lease simulating plugin hot-reload (Host resets its local generation counter to 1)
            mirrors_reload: list[dict] = []
            with ControlClient(sock) as ctrl_reload:
                ctrl_reload.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "fusion-reloaded-2",
                    "epoch": 2,
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                })
                assert ctrl_reload.recv_op("lease_ack")["status"] == "ok"
                ctrl_reload.send_json({
                    "op": "emit",
                    "event_id": "p02-reload-acp-gen1",
                    "source": "tern_native",
                    "agent": "tern",
                    "event": "stop",
                    "session": "p02-reload-acp",
                    "tern_pane": pane_reload,
                    "execution_generation": 1,
                    "sim_route": "airpods_ok",
                })
                m_rel = _wait_mirror(
                    ctrl_reload,
                    lambda m: m.get("event_id") == "p02-reload-acp-gen1" and m.get("verdict") in ("dry_run_play", "suppressed_dual_source"),
                    timeout=2.0,
                    desc="P0-02 post-reload hookless ACP played",
                    collected=mirrors_reload,
                )
                assert m_rel["verdict"] == "dry_run_play", (
                    f"P0-02: post-reload hookless ACP went silent with execution_generation=1 after daemon reached gen 8: {m_rel}"
                )

            print("[PASS] T2.3: instance-scoped Hook-Backed Pane, 800ms Bash/Edit, stop->error, pending error isolation, 399/400/401ms boundary, P0-02 authoritative generation, route-block & eviction rollback")
        finally:
            tts_hold_gate.set()
            tts_stop.set()
            tts_srv.close()
            tts_thread.join(timeout=2.0)
            proc.terminate()
            proc.wait(timeout=3)

    # P1-06 regression: tern_native hitting `no_safe_clip` automatically replays suppressed compatible Hook candidate
    # (and does NOT double-speak when tern_native resolves a valid clip).
    with tempfile.TemporaryDirectory(prefix="vn-p106-replay-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_claude = cache_dir / "claude_stop.wav"
        wav_claude.write_bytes(b"RIFF")
        wav_tern_err = cache_dir / "tern_error.wav"
        wav_tern_err.write_bytes(b"RIFF")
        # Deliberately OMIT tern:stop and goose:stop so tern_native(goose, stop) hits no_safe_clip,
        # while claude:stop IS present and valid. Include tern:error for the positive-confirmation control case.
        manifest_p106 = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "cs", "wav": str(wav_claude), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "cp", "wav": str(wav_claude), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:error#0": {"agent": "claude", "event": "error", "voice": "default", "text": "ce", "wav": str(wav_claude), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "te", "wav": str(wav_tern_err), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest_p106), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        tts_sock = base / "tts.sock"
        gate_enter = threading.Event()
        gate_go = threading.Event()
        gate_stop = threading.Event()
        t_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        t_srv.bind(str(tts_sock))
        os.chmod(tts_sock, 0o600)
        t_srv.listen(8)
        t_srv.settimeout(0.1)

        def _serve_p106_tts() -> None:
            while not gate_stop.is_set():
                try:
                    c, _ = t_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with c:
                    c.settimeout(1.0)
                    raw = c.recv(4096)
                    if b"p106-hold-worker" in raw:
                        gate_enter.set()
                        gate_go.wait(timeout=6.0)
                    try:
                        c.sendall(b'{"status":"error","error":"no_rt_tts"}\n')
                    except OSError:
                        pass

        t_thr = threading.Thread(target=_serve_p106_tts, daemon=True)
        t_thr.start()
        proc = subprocess.Popen(
            [
                str(DAEMON_BIN),
                "--base-dir", str(base),
                "--tts-sock", str(tts_sock),
                "--allow-sim-route",
                "--dry-run-all",
                "--holdback-ms", "40",
                "--lease-ttl-sec", "30.0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            mirrors_p106: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "p106-1",
                    "epoch": 1,
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                })
                assert ctrl.recv_op("lease_ack")["status"] == "ok"

                # 1) Pause workerLoop on a blocker event
                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-blk-1", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0), "Worker did not enter P1-06 TTS gate"

                # 2) Enqueue tern_native(goose, stop) on pane 750 -> after 40ms Holdback enters queue (unconfirmed!)
                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p106-nat-noclip",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "stop",
                    "session": "p106-n1",
                    "tern_pane": "750",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-noclip" and m.get("verdict") == "enqueued", timeout=2.0, desc="p106 native enqueued", collected=mirrors_p106)

                # 3) While native is queued (unconfirmed), send compatible Hook (claude, stop) on SAME pane 750 -> suppressed_dual_source & stored as candidate!
                r_hk_cand = send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-hk1", "tern_pane": "750", "sim_route": "airpods_ok"})
                assert r_hk_cand["status"] == "suppressed_dual_source", r_hk_cand

                # 4) Release workerLoop -> native hits no_safe_clip -> Hook candidate MUST automatically re-enqueue & dry_run_play!
                # Also verify P1-R09 strictly increasing event_seq: suppressed_dual_source < enqueued < dry_run_play!
                gate_go.set()
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-noclip" and m.get("verdict") == "no_safe_clip", timeout=2.0, desc="p106 native no_safe_clip", collected=mirrors_p106)
                m_replay = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_hk_cand["event_id"] and m.get("verdict") == "dry_run_play", timeout=2.0, desc="p106 hook candidate replayed", collected=mirrors_p106)
                assert m_replay["verdict"] == "dry_run_play", m_replay
                hk1_mirrors = [m for m in mirrors_p106 if m.get("event_id") == r_hk_cand["event_id"]]
                seq_by_v = {m["verdict"]: m.get("event_seq") for m in hk1_mirrors}
                assert isinstance(seq_by_v.get("suppressed_dual_source"), int) and isinstance(seq_by_v.get("enqueued"), int) and isinstance(seq_by_v.get("dry_run_play"), int), hk1_mirrors
                assert seq_by_v["suppressed_dual_source"] < seq_by_v["enqueued"] < seq_by_v["dry_run_play"], (
                    f"P1-R09: expected strictly increasing event_seq across replay transitions, got {seq_by_v}"
                )

                # 5) Control case: when tern_native DOES have a valid clip (tern:error), candidate is discarded (NO double-speak!)
                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-blk-2", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p106-nat-okclip",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "error",
                    "session": "p106-n2",
                    "tern_pane": "751",
                    "sim_route": "airpods_ok",
                })
                m_ok_enq = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-okclip" and m.get("verdict") == "enqueued", timeout=2.0, desc="p106 valid native enqueued", collected=mirrors_p106)
                r_hk_no_replay = send_uds(sock, {"agent": "claude", "event": "error", "session": "p106-hk2", "tern_pane": "751", "sim_route": "airpods_ok"})
                assert r_hk_no_replay["status"] == "suppressed_dual_source", r_hk_no_replay
                gate_go.set()
                m_ok_play = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-okclip" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="p106 valid native played", collected=mirrors_p106)
                assert m_ok_enq["event_seq"] < m_ok_play["event_seq"], (
                    f"P1-R09: enqueued.event_seq ({m_ok_enq['event_seq']}) must be < dry_run_play.event_seq ({m_ok_play['event_seq']})"
                )
                time.sleep(0.15)
                rows_p106 = read_logs(log_path)
                assert not any(r.get("event_id") == r_hk_no_replay["event_id"] and r.get("action") == "dry_run_play" for r in rows_p106), (
                    "P1-06: Hook candidate wrongly replayed even though tern_native resolved a valid clip!"
                )

                # 6) P1-R05: Multiple sequential permission Hooks (Bash + Edit) under same CrossSourceKey while
                # native attention is unconfirmed, held past 3s cross-source window (3.15s < 60s ttlSec) ->
                # BOTH Bash and Edit MUST replay and play without overwriting each other or expiring at 3s!
                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-blk-3", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p106-nat-perm-noclip",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "permission_prompt",
                    "session": "p106-np",
                    "tern_pane": "752",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-perm-noclip" and m.get("verdict") == "enqueued", timeout=2.0, desc="p106 native perm enqueued", collected=mirrors_p106)

                r_bash = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "dedup_tool": "Bash", "session": "p106-perm-s", "tern_pane": "752", "sim_route": "airpods_ok"})
                r_edit = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "dedup_tool": "Edit", "session": "p106-perm-s", "tern_pane": "752", "sim_route": "airpods_ok"})
                assert r_bash["status"] == "suppressed_dual_source" and r_edit["status"] == "suppressed_dual_source", (r_bash, r_edit)

                # Hold past the 3.0s cross-source window to prove saved candidates follow 60s ttlSec, NOT 3s!
                time.sleep(3.15)
                gate_go.set()
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-perm-noclip" and m.get("verdict") == "no_safe_clip", timeout=2.0, desc="p106 native perm no_safe_clip", collected=mirrors_p106)
                m_bash_play = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_bash["event_id"] and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-R05 Bash candidate replayed", collected=mirrors_p106)
                m_edit_play = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_edit["event_id"] and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-R05 Edit candidate replayed", collected=mirrors_p106)
                assert m_bash_play["dedup_tool"] == "Bash" and m_edit_play["dedup_tool"] == "Edit", (m_bash_play, m_edit_play)

                # 7) P1-R06a: Hook arrives while muted=True -> MUST be rejected immediately as suppressed_muted (NOT saved);
                # unmuting before native hits no_safe_clip MUST NOT resurrect the old muted-period Hook!
                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-blk-4", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p106-nat-mute-noclip",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "stop",
                    "session": "p106-nm",
                    "tern_pane": "753",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-mute-noclip" and m.get("verdict") == "enqueued", timeout=2.0, desc="p106 native mute-case enqueued", collected=mirrors_p106)

                # Mute now, send Hook -> must return suppressed_muted and NOT be saved as candidate
                ctrl.send_json({"op": "lease_update", "policy": {"mode": "always", "muted": True, "high_priority_passthrough": True}})
                ctrl.send_json({"op": "heartbeat", "ts_ms": 1})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

                r_muted_hk = send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-muted-hk", "tern_pane": "753", "sim_route": "airpods_ok"})
                assert r_muted_hk["status"] == "suppressed_muted", f"P1-R06a: muted arrival should return suppressed_muted, got {r_muted_hk}"

                # Unmute before native settles -> native hits no_safe_clip, muted Hook must NEVER resurrect!
                ctrl.send_json({"op": "lease_update", "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True}})
                ctrl.send_json({"op": "heartbeat", "ts_ms": 2})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

                gate_go.set()
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-mute-noclip" and m.get("verdict") == "no_safe_clip", timeout=2.0, desc="p106 native mute-case no_safe_clip", collected=mirrors_p106)
                time.sleep(0.15)
                rows_r06a = read_logs(log_path)
                assert not any(r.get("event_id") == r_muted_hk["event_id"] and r.get("action") in ("enqueued", "dry_run_play") for r in rows_r06a), (
                    "P1-R06a: Hook from muted period was wrongly resurrected after unmute!"
                )

                # 8) P1-R06b: Hook arrives while Tern is in background (passes arrival policy, stored as candidate),
                # then user switches Tern to foreground on focused_pane under unfocused_pane before replay ->
                # replay MUST re-read current frontmost/policy and suppress as suppressed_focus!
                ctrl.send_json({
                    "op": "lease_update",
                    "policy": {"mode": "unfocused_pane", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "set",
                    "focused_pane": "754",
                    "sim_frontmost": "com.apple.Safari",
                })
                ctrl.send_json({"op": "heartbeat", "ts_ms": 3})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-blk-5", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p106-nat-fg-noclip",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "stop",
                    "session": "p106-nfg",
                    "tern_pane": "754",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-fg-noclip" and m.get("verdict") == "enqueued", timeout=2.0, desc="p106 native fg-case enqueued", collected=mirrors_p106)

                # Hook arrives while Tern is in background (no event-level sim_frontmost -> inherits lease/live frontmost)
                r_fg_hk = send_uds(sock, {"agent": "claude", "event": "stop", "session": "p106-fg-hk", "tern_pane": "754", "sim_route": "airpods_ok"})
                assert r_fg_hk["status"] == "suppressed_dual_source", r_fg_hk

                # Switch Tern to foreground BEFORE releasing workerLoop!
                ctrl.send_json({"op": "lease_update", "sim_frontmost": "so.stencil.tern"})
                ctrl.send_json({"op": "heartbeat", "ts_ms": 4})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

                gate_go.set()
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "p106-nat-fg-noclip" and m.get("verdict") == "no_safe_clip", timeout=2.0, desc="p106 native fg-case no_safe_clip", collected=mirrors_p106)
                m_fg_sup = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_fg_hk["event_id"] and m.get("verdict") == "suppressed_focus", timeout=2.0, desc="P1-R06b candidate suppressed by foreground policy at replay", collected=mirrors_p106)
                assert m_fg_sup["reason"] == "unfocused_pane_focused", m_fg_sup
                time.sleep(0.12)
                rows_r06b = read_logs(log_path)
                assert not any(r.get("event_id") == r_fg_hk["event_id"] and r.get("action") == "dry_run_play" for r in rows_r06b), (
                    "P1-R06b: Candidate played despite Tern becoming frontmost on focused_pane before replay!"
                )

                # 9) P1-R09 (R3): Global monotonic nextMirrorEventSeq MUST NEVER reset even after >1024 unrelated events!
                ctrl.send_json({
                    "op": "lease_update",
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "clear",
                })
                ctrl.send_json({"op": "heartbeat", "ts_ms": 5})
                assert ctrl.recv_op("heartbeat_ack")["status"] == "ok"

                gate_enter.clear()
                gate_go.clear()
                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "p109-blk", "text": "p106-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert gate_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "p109-active-ev",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "error",
                    "session": "p109-active",
                    "tern_pane": "755",
                    "sim_route": "airpods_ok",
                })
                m_r09_enq = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p109-active-ev" and m.get("verdict") == "enqueued", timeout=2.0, desc="P1-R09 active enqueued", collected=mirrors_p106)
                seq1 = m_r09_enq["event_seq"]
                assert isinstance(seq1, int) and seq1 >= 1, m_r09_enq

                # Fill remaining 4 queue slots with prio-3 permission_prompts, then flood 1105 external prio-1 stops (overflow_dropped)
                for p3_i in range(4):
                    assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "dedup_tool": f"T{p3_i}", "session": f"p109-p3-{p3_i}", "sim_route": "airpods_ok"})["status"] == "enqueued"
                for ext_i in range(1105):
                    r_fl = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"p109-ext-{ext_i}", "sim_route": "airpods_ok"})
                    assert r_fl["status"] == "overflow_dropped", (ext_i, r_fl)

                gate_go.set()
                m_r09_play = _wait_mirror(ctrl, lambda m: m.get("event_id") == "p109-active-ev" and m.get("verdict") == "dry_run_play", timeout=3.0, desc="P1-R09 active played after >1100 external events", collected=mirrors_p106)
                seq2 = m_r09_play["event_seq"]
                assert isinstance(seq2, int) and seq2 > seq1, f"P1-R09: event_seq regressed/reset after 1105 external events: seq1={seq1}, seq2={seq2}"

            print("[PASS] P1-06 / P1-R05 / P1-R06 / P1-R09: multi-candidate Layer-3 replay (Bash+Edit >3s TTL), arrival mute check, live foreground replay re-arbitration & global monotonic event_seq (>1100 events)")
        finally:
            gate_go.set()
            gate_stop.set()
            try:
                t_srv.close()
            except Exception:
                pass
            t_thr.join(timeout=2.0)
            proc.terminate()
            proc.wait(timeout=3)

    # P1-R05 (R3): Replay dedup timing MUST be separated from 60s TTL:
    # Two candidates sharing the generic permission key (Bash + tool-less permission_prompt) held > dedupWindow (1.25s > 1.0s)
    # and replayed in the same batch MUST still dedup the second candidate against the first at replay time (ZERO double-speak)!
    with tempfile.TemporaryDirectory(prefix="vn-p1r05-replay-dedup-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_pp = cache_dir / "claude_pp.wav"
        wav_pp.write_bytes(b"RIFF")
        (cache_dir / "manifest.json").write_text(json.dumps({
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "pp", "wav": str(wav_pp), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "st", "wav": str(wav_pp), "duration_s": 1.0, "f0_med_hz": 350.0},
        }), encoding="utf-8")

        sock = str(base / "notify.sock")
        tts_sock = base / "tts.sock"
        log_path = base / "logs" / "daemon.jsonl"
        r05_enter = threading.Event()
        r05_go = threading.Event()
        r05_stop = threading.Event()
        r05_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        r05_srv.bind(str(tts_sock))
        os.chmod(tts_sock, 0o600)
        r05_srv.listen(8)
        r05_srv.settimeout(0.2)

        def _r05_tts_loop() -> None:
            while not r05_stop.is_set():
                try:
                    c, _ = r05_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with c:
                    c.settimeout(2.0)
                    raw = b""
                    while b"\n" not in raw:
                        ch = c.recv(4096)
                        if not ch:
                            break
                        raw += ch
                    req = json.loads(raw.decode("utf-8")) if raw else {}
                    if req.get("text") == "r05-hold-worker":
                        r05_enter.set()
                        r05_go.wait(timeout=5.0)
                        c.sendall((json.dumps({"status": "ok", "wav": str(wav_pp), "f0_med_hz": 350.0, "voice": "mock", "cache_hit": True, "synth_ms": 1.0}) + "\n").encode("utf-8"))
                    else:
                        c.sendall((json.dumps({"status": "error", "error": "no_model"}) + "\n").encode("utf-8"))

        r05_thread = threading.Thread(target=_r05_tts_loop, daemon=True)
        r05_thread.start()
        proc = subprocess.Popen(
            [
                str(DAEMON_BIN),
                "--base-dir", str(base),
                "--tts-sock", str(tts_sock),
                "--allow-sim-route",
                "--dry-run-all",
                "--holdback-ms", "40",
                "--dedup-window-sec", "1.0",
                "--lease-ttl-sec", "30.0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            mirrors_r05: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "r05-dedup-1",
                    "epoch": 1,
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                })
                assert ctrl.recv_op("lease_ack")["status"] == "ok"

                assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "r05-blk", "text": "r05-hold-worker", "sim_route": "airpods_ok"})["status"] == "enqueued"
                assert r05_enter.wait(timeout=2.0)

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "r05-nat-pp",
                    "source": "tern_native",
                    "agent": "goose",
                    "event": "permission_prompt",
                    "session": "r05-n",
                    "tern_pane": "760",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "r05-nat-pp" and m.get("verdict") == "enqueued", timeout=2.0, desc="P1-R05 native enqueued", collected=mirrors_r05)

                # Same session: Bash permission_prompt + tool-less follow-up permission_prompt (shares genericKey)
                r_c1 = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "dedup_tool": "Bash", "session": "r05-shared-sess", "tern_pane": "760", "sim_route": "airpods_ok"})
                r_c2 = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "session": "r05-shared-sess", "tern_pane": "760", "sim_route": "airpods_ok"})
                assert r_c1["status"] == "suppressed_dual_source" and r_c2["status"] == "suppressed_dual_source", (r_c1, r_c2)

                # Wait > dedup-window-sec (1.25s > 1.0s) before releasing worker so arrival timestamps are > dedup window old!
                time.sleep(1.25)
                r05_go.set()

                _wait_mirror(ctrl, lambda m: m.get("event_id") == "r05-nat-pp" and m.get("verdict") == "no_safe_clip", timeout=2.0, desc="P1-R05 native no_safe_clip", collected=mirrors_r05)
                _wait_mirror(ctrl, lambda m: m.get("event_id") == r_c1["event_id"] and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-R05 candidate 1 replayed", collected=mirrors_r05)
                m_c2_dedup = _wait_mirror(ctrl, lambda m: m.get("event_id") == r_c2["event_id"] and m.get("verdict") == "dedup_dropped", timeout=2.0, desc="P1-R05 candidate 2 dedup_dropped on replay", collected=mirrors_r05)
                assert m_c2_dedup["verdict"] == "dedup_dropped", m_c2_dedup
                time.sleep(0.1)
                rows_r05 = read_logs(log_path)
                assert not any(r.get("event_id") == r_c2["event_id"] and r.get("action") == "dry_run_play" for r in rows_r05), (
                    "P1-R05: second generic-key candidate bypassed replay dedup window!"
                )
            print("[PASS] P1-R05 (R3): replay dedup timing separated from 60s TTL (generic permission follow-up deduped after >window wait)")
        finally:
            r05_go.set()
            r05_stop.set()
            try:
                r05_srv.close()
            except Exception:
                pass
            r05_thread.join(timeout=2.0)
            proc.terminate()
            proc.wait(timeout=3)


def check_neutral_fallback_and_readiness() -> None:
    """Ticket 03: Tern-scoped semantic-whitelist neutral fallback, 6-pool readiness, external zero regression & F0 gate."""
    required_tern_pools = [
        "tern:command_failed",
        "tern:command_finished",
        "tern:error",
        "tern:needs_input",
        "tern:permission_prompt",
        "tern:stop",
    ]

    # T3.1: Full 6-pool readiness, Tern-governed unknown ACP Agent fallback, own-pool precedence, and external zero regression
    with tempfile.TemporaryDirectory(prefix="vn-t03-full-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wavs: dict[str, Path] = {}
        for name in (
            "claude_stop",
            "tern_command_failed",
            "tern_command_finished",
            "tern_error",
            "tern_needs_input",
            "tern_permission_prompt",
            "tern_stop",
        ):
            p = cache_dir / f"{name}.wav"
            p.write_bytes(b"RIFF")
            wavs[name] = p

        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "cs", "wav": str(wavs["claude_stop"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_failed#0": {"agent": "tern", "event": "command_failed", "voice": "default", "text": "cf", "wav": str(wavs["tern_command_failed"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "cd", "wav": str(wavs["tern_command_finished"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "er", "wav": str(wavs["tern_error"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "ni", "wav": str(wavs["tern_needs_input"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "pp", "wav": str(wavs["tern_permission_prompt"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "st", "wav": str(wavs["tern_stop"]), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--holdback-ms", "50", "--lease-ttl-sec", "30.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            ping = send_uds(sock, {"agent": "claude", "event": "ping"})
            assert ping["tern_pools_ready"] is True, ping
            assert sorted(ping["tern_pools_available"]) == required_tern_pools, ping

            mirrors: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "t03-full-1",
                    "epoch": 1,
                    "app_bundle_id": "so.stencil.tern",
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "clear",
                })
                ack = ctrl.recv_op("lease_ack")
                assert ack["tern_pools_ready"] is True and sorted(ack["tern_pools_available"]) == required_tern_pools, ack

                # Unknown ACP Agent (goose) via Tern-governed Hook (active lease + tern_pane) hits exact tern:<event>
                for ev, expected_wav_key in (
                    ("stop", "tern_stop"),
                    ("needs_input", "tern_needs_input"),
                    ("permission_prompt", "tern_permission_prompt"),
                    ("permission_request", "tern_permission_prompt"),
                    ("error", "tern_error"),
                ):
                    r = send_uds(sock, {"agent": "goose", "event": ev, "session": f"goose-hk-{ev}", "tern_pane": "701", "sim_route": "airpods_ok"})
                    assert r["status"] == "enqueued", (ev, r)
                    m = _wait_mirror(ctrl, lambda x, eid=r["event_id"]: x.get("event_id") == eid and x.get("verdict") == "dry_run_play", desc=f"goose hook {ev}", collected=mirrors)
                    assert m["verdict"] == "dry_run_play", m
                    rows = wait_for_log(log_path, lambda rs, eid=r["event_id"]: any(x.get("event_id") == eid and x.get("action") == "dry_run_play" for x in rs), desc=f"log goose hook {ev}")
                    play_row = next(x for x in rows if x.get("event_id") == r["event_id"] and x.get("action") == "dry_run_play")
                    assert play_row["wav"] == str(wavs[expected_wav_key]), f"Expected {expected_wav_key} for goose:{ev}, got {play_row}"

                # Unknown ACP Agent via tern_native & tern_test, and tern_command exact pools
                for eid, src, ag, ev, pane, expected_wav_key in (
                    ("t3-nat-stop", "tern_native", "goose", "stop", "702", "tern_stop"),
                    ("t3-nat-ni", "tern_native", "goose", "needs_input", "702", "tern_needs_input"),
                    ("t3-nat-err", "tern_native", "goose", "error", "702", "tern_error"),
                    ("t3-cmd-ok", "tern_command", "tern", "command_finished", "703", "tern_command_finished"),
                    ("t3-cmd-fail", "tern_command", "tern", "command_failed", "703", "tern_command_failed"),
                    ("t3-test-goose", "tern_test", "goose", "stop", None, "tern_stop"),
                ):
                    frame: dict = {"op": "emit", "event_id": eid, "source": src, "agent": ag, "event": ev, "session": eid, "sim_route": "airpods_ok"}
                    if pane is not None:
                        frame["tern_pane"] = pane
                    ctrl.send_json(frame)
                    _wait_mirror(ctrl, lambda x, e=eid: x.get("event_id") == e and x.get("verdict") == "dry_run_play", timeout=2.0, desc=f"emit {eid}", collected=mirrors)
                    rows = wait_for_log(log_path, lambda rs, e=eid: any(x.get("event_id") == e and x.get("action") == "dry_run_play" for x in rs), desc=f"log {eid}")
                    play_row = next(x for x in rows if x.get("event_id") == eid and x.get("action") == "dry_run_play")
                    assert play_row["wav"] == str(wavs[expected_wav_key]), f"{eid}: expected {expected_wav_key}, got {play_row}"

                # Non-whitelisted events (notification, auth_success) on unknown agent do NOT cross-fallback to tern:stop
                for non_wl_ev in ("notification", "auth_success"):
                    r_nwl = send_uds(sock, {"agent": "goose", "event": non_wl_ev, "session": f"goose-nwl-{non_wl_ev}", "tern_pane": "704", "sim_route": "airpods_ok"})
                    assert r_nwl["status"] == "enqueued", r_nwl
                    m_nwl = _wait_mirror(ctrl, lambda x, eid=r_nwl["event_id"]: x.get("event_id") == eid and x.get("verdict") == "no_safe_clip", desc=f"non-whitelist {non_wl_ev}", collected=mirrors)
                    assert m_nwl["verdict"] == "no_safe_clip", m_nwl

                # Known agent (claude) still uses its own pool, never tern:stop
                r_cl = send_uds(sock, {"agent": "claude", "event": "stop", "session": "cl-own-1", "tern_pane": "705", "sim_route": "airpods_ok"})
                assert r_cl["status"] == "enqueued", r_cl
                _wait_mirror(ctrl, lambda x, eid=r_cl["event_id"]: x.get("event_id") == eid and x.get("verdict") == "dry_run_play", desc="claude own pool", collected=mirrors)
                cl_rows = wait_for_log(log_path, lambda rs, eid=r_cl["event_id"]: any(x.get("event_id") == eid and x.get("action") == "dry_run_play" for x in rs), desc="log claude own pool")
                assert next(x for x in cl_rows if x.get("event_id") == r_cl["event_id"] and x.get("action") == "dry_run_play")["wav"] == str(wavs["claude_stop"])

                # External unknown agent AND P1-07 reserved agent="tern" WITHOUT tern_pane (while lease IS active & all 6 tern:* pools ready!) MUST return no_safe_clip
                for ext_ag, ext_ev in (
                    ("goose", "stop"),
                    ("goose", "error"),
                    ("goose", "needs_input"),
                    ("goose", "permission_prompt"),
                    ("tern", "stop"),
                    ("tern", "error"),
                    ("tern", "command_finished"),
                    ("tern", "command_failed"),
                    ("tern", "needs_input"),
                    ("tern", "permission_prompt"),
                ):
                    r_ext = send_uds(sock, {"agent": ext_ag, "event": ext_ev, "session": f"ext-nopane-{ext_ag}-{ext_ev}", "sim_route": "airpods_ok"})
                    assert r_ext["status"] == "enqueued", r_ext
                    wait_for_log(log_path, lambda rs, eid=r_ext["event_id"]: any(x.get("event_id") == eid and x.get("action") == "no_safe_clip" for x in rs), desc=f"external no-pane {ext_ag}:{ext_ev} no_safe_clip")

                # External short-conn spoofing source="tern_test" + agent="tern" without tern_pane MUST also return no_safe_clip!
                r_ext_spoof = send_uds(sock, {"source": "tern_test", "agent": "tern", "event": "stop", "session": "ext-spoof-tern", "sim_route": "airpods_ok"})
                assert r_ext_spoof["status"] == "enqueued", r_ext_spoof
                wait_for_log(log_path, lambda rs, eid=r_ext_spoof["event_id"]: any(x.get("event_id") == eid and x.get("action") == "no_safe_clip" for x in rs), desc="external spoofed tern_test+tern no_safe_clip")

            # Close lease: without active lease, even a stale tern_pane on unknown agent OR agent="tern" MUST return no_safe_clip
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if send_uds(sock, {"agent": "claude", "event": "ping"})["lease_active"] is False:
                    break
                time.sleep(0.03)
            assert send_uds(sock, {"agent": "claude", "event": "ping"})["lease_active"] is False

            for ag_nl in ("goose", "tern"):
                for label, extra in (("stale-pane", {"tern_pane": "701"}), ("no-pane", {})):
                    r_nl = send_uds(sock, {"agent": ag_nl, "event": "stop", "session": f"nolease-{ag_nl}-{label}", "sim_route": "airpods_ok", **extra})
                    assert r_nl["status"] == "enqueued", r_nl
                    wait_for_log(log_path, lambda rs, eid=r_nl["event_id"]: any(x.get("event_id") == eid and x.get("action") == "no_safe_clip" for x in rs), desc=f"no-lease {ag_nl} {label} no_safe_clip")

            print("[PASS] T3.1: 6-pool readiness, Tern-governed unknown ACP fallback, own-pool precedence & external zero regression")
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    # T3.2: Partial pools & strict semantic-compatibility whitelist (command_failed NEVER speaks tern:stop or tern:notification!)
    with tempfile.TemporaryDirectory(prefix="vn-t03-partial-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wavs: dict[str, Path] = {}
        for name in ("tern_command_finished", "tern_stop", "tern_needs_input", "tern_permission_prompt", "tern_error", "tern_notification"):
            p = cache_dir / f"{name}.wav"
            p.write_bytes(b"RIFF")
            wavs[name] = p

        # Start with 4/6 required pools (missing tern:command_failed & tern:error) + stray tern:notification
        manifest_4 = {
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "cd", "wav": str(wavs["tern_command_finished"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "st", "wav": str(wavs["tern_stop"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "ni", "wav": str(wavs["tern_needs_input"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "pp", "wav": str(wavs["tern_permission_prompt"]), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:notification#0": {"agent": "tern", "event": "notification", "voice": "default", "text": "nt", "wav": str(wavs["tern_notification"]), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest_4), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--holdback-ms", "50", "--lease-ttl-sec", "30.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            expected_4 = ["tern:command_finished", "tern:needs_input", "tern:permission_prompt", "tern:stop"]
            ping4 = send_uds(sock, {"agent": "claude", "event": "ping"})
            assert ping4["tern_pools_ready"] is False, ping4
            assert sorted(ping4["tern_pools_available"]) == expected_4, ping4

            mirrors: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "t03-partial-1",
                    "epoch": 1,
                    "app_bundle_id": "so.stencil.tern",
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "clear",
                })
                ack4 = ctrl.recv_op("lease_ack")
                assert ack4["tern_pools_ready"] is False and sorted(ack4["tern_pools_available"]) == expected_4, ack4

                # Missing tern:command_failed & tern:error -> MUST return no_safe_clip, NEVER tern:stop or tern:notification!
                for eid, src, ag, ev in (
                    ("p4-tern-cf", "tern_command", "tern", "command_failed"),
                    ("p4-goose-cf", "tern_native", "goose", "command_failed"),
                    ("p4-tern-err", "tern_native", "tern", "error"),
                    ("p4-goose-err", "tern_native", "goose", "error"),
                ):
                    ctrl.send_json({"op": "emit", "event_id": eid, "source": src, "agent": ag, "event": ev, "session": eid, "tern_pane": "801", "sim_route": "airpods_ok"})
                    m = _wait_mirror(ctrl, lambda x, e=eid: x.get("event_id") == e and x.get("verdict") in ("no_safe_clip", "dry_run_play"), timeout=2.0, desc=f"partial {eid}", collected=mirrors)
                    assert m["verdict"] == "no_safe_clip", f"{eid} must return no_safe_clip instead of speaking incompatible clip: {m}"

                # Hot-reload manifest: add tern:error (5/6 pools) -> command_failed falls back to tern:error
                # P1-R02: ping_route performs an async refresh and returns the fresh snapshot with req_id + route_seq.
                manifest_5 = dict(manifest_4)
                manifest_5["tern:error#0"] = {"agent": "tern", "event": "error", "voice": "default", "text": "er", "wav": str(wavs["tern_error"]), "duration_s": 1.0, "f0_med_hz": 350.0}
                time.sleep(0.05)
                (cache_dir / "manifest.json").write_text(json.dumps(manifest_5), encoding="utf-8")
                ctrl.send_json({"op": "ping_route", "req_id": "t32-reload-5"})
                rs5 = ctrl.recv_op("route_state")
                assert rs5.get("req_id") == "t32-reload-5" and rs5.get("route_seq", 0) >= 1, rs5
                assert rs5["tern_pools_ready"] is False, rs5
                assert sorted(rs5["tern_pools_available"]) == [p for p in required_tern_pools if p != "tern:command_failed"], rs5
                # Subsequent heartbeat_ack also reflects the updated cached snapshot immediately
                ctrl.send_json({"op": "heartbeat", "ts_ms": int(time.time() * 1000)})
                hb5 = ctrl.recv_op("heartbeat_ack")
                assert hb5["tern_pools_ready"] is False and hb5.get("route_seq", 0) >= rs5["route_seq"], hb5
                assert sorted(hb5["tern_pools_available"]) == [p for p in required_tern_pools if p != "tern:command_failed"], hb5

                for eid, src, ag in (("p5-tern-cf", "tern_command", "tern"), ("p5-goose-cf", "tern_native", "goose")):
                    ctrl.send_json({"op": "emit", "event_id": eid, "source": src, "agent": ag, "event": "command_failed", "session": eid, "tern_pane": "802", "sim_route": "airpods_ok"})
                    _wait_mirror(ctrl, lambda x, e=eid: x.get("event_id") == e and x.get("verdict") == "dry_run_play", timeout=2.0, desc=f"{eid} -> tern:error", collected=mirrors)
                    rows = wait_for_log(log_path, lambda rs, e=eid: any(x.get("event_id") == e and x.get("action") == "dry_run_play" for x in rs), desc=f"log {eid}")
                    assert next(x for x in rows if x.get("event_id") == eid and x.get("action") == "dry_run_play")["wav"] == str(wavs["tern_error"])

                # Hot-reload manifest: drop tern:command_finished & tern:needs_input -> verify semantic whitelist fallbacks
                manifest_fb = {
                    "tern:stop#0": manifest_5["tern:stop#0"],
                    "tern:permission_prompt#0": manifest_5["tern:permission_prompt#0"],
                    "tern:error#0": manifest_5["tern:error#0"],
                }
                time.sleep(0.05)
                (cache_dir / "manifest.json").write_text(json.dumps(manifest_fb), encoding="utf-8")
                for eid, src, ag, ev, expected_wav_key in (
                    ("pfb-cmd-fin", "tern_command", "tern", "command_finished", "tern_stop"),
                    ("pfb-ni", "tern_native", "goose", "needs_input", "tern_permission_prompt"),
                    ("pfb-preq", "tern_native", "goose", "permission_request", "tern_permission_prompt"),
                ):
                    ctrl.send_json({"op": "emit", "event_id": eid, "source": src, "agent": ag, "event": ev, "session": eid, "tern_pane": "803", "sim_route": "airpods_ok"})
                    _wait_mirror(ctrl, lambda x, e=eid: x.get("event_id") == e and x.get("verdict") == "dry_run_play", timeout=2.0, desc=f"fallback {eid}", collected=mirrors)
                    rows = wait_for_log(log_path, lambda rs, e=eid: any(x.get("event_id") == e and x.get("action") == "dry_run_play" for x in rs), desc=f"log {eid}")
                    assert next(x for x in rows if x.get("event_id") == eid and x.get("action") == "dry_run_play")["wav"] == str(wavs[expected_wav_key])

            print("[PASS] T3.2: partial-pool readiness & strict semantic whitelist (command_failed -> tern:error only, never tern:stop)")
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    # T3.3: Low-F0 (< 200 Hz) tern:* clips are blocked by the F0 hard gate for readiness AND playback
    with tempfile.TemporaryDirectory(prefix="vn-t03-lowf0-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_ok = cache_dir / "ok.wav"
        wav_ok.write_bytes(b"RIFF")
        wav_low = cache_dir / "low.wav"
        wav_low.write_bytes(b"RIFF")

        manifest_low = {
            "tern:command_finished#0": {"agent": "tern", "event": "command_finished", "voice": "default", "text": "cd", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:needs_input#0": {"agent": "tern", "event": "needs_input", "voice": "default", "text": "ni", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:permission_prompt#0": {"agent": "tern", "event": "permission_prompt", "voice": "default", "text": "pp", "wav": str(wav_ok), "duration_s": 1.0, "f0_med_hz": 350.0},
            # Low-F0 clips (< 200 Hz) must be rejected at manifest load & never played via tern:* fallback
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "low_st", "wav": str(wav_low), "duration_s": 1.0, "f0_med_hz": 150.0},
            "tern:command_failed#0": {"agent": "tern", "event": "command_failed", "voice": "default", "text": "low_cf", "wav": str(wav_low), "duration_s": 1.0, "f0_med_hz": 140.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest_low), encoding="utf-8")

        sock = str(base / "notify.sock")
        log_path = base / "logs" / "daemon.jsonl"
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--no-tts", "--allow-sim-route", "--dry-run-all", "--holdback-ms", "50", "--lease-ttl-sec", "30.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            ping_low = send_uds(sock, {"agent": "claude", "event": "ping"})
            assert ping_low["tern_pools_ready"] is False, ping_low
            assert sorted(ping_low["tern_pools_available"]) == ["tern:command_finished", "tern:needs_input", "tern:permission_prompt"], ping_low

            mirrors: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "t03-lowf0-1",
                    "epoch": 1,
                    "app_bundle_id": "so.stencil.tern",
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                    "focused_pane_action": "clear",
                })
                ack_low = ctrl.recv_op("lease_ack")
                assert ack_low["tern_pools_ready"] is False, ack_low
                assert "tern:stop" not in ack_low["tern_pools_available"] and "tern:command_failed" not in ack_low["tern_pools_available"]

                # Hook with tern_pane + tern_native + tern_command + tern_test hitting low-F0 tern:* pools all yield no_safe_clip
                r_hk = send_uds(sock, {"agent": "goose", "event": "stop", "session": "low-hk", "tern_pane": "901", "sim_route": "airpods_ok"})
                assert r_hk["status"] == "enqueued", r_hk
                m_hk = _wait_mirror(ctrl, lambda x, eid=r_hk["event_id"]: x.get("event_id") == eid and x.get("verdict") in ("no_safe_clip", "dry_run_play"), desc="low-F0 hook stop", collected=mirrors)
                assert m_hk["verdict"] == "no_safe_clip", m_hk

                for eid, src, ag, ev in (
                    ("low-nat-stop", "tern_native", "goose", "stop"),
                    ("low-cmd-fail", "tern_command", "tern", "command_failed"),
                    ("low-test-stop", "tern_test", "tern", "stop"),
                ):
                    ctrl.send_json({"op": "emit", "event_id": eid, "source": src, "agent": ag, "event": ev, "session": eid, "tern_pane": "902", "sim_route": "airpods_ok"})
                    m = _wait_mirror(ctrl, lambda x, e=eid: x.get("event_id") == e and x.get("verdict") in ("no_safe_clip", "dry_run_play"), timeout=2.0, desc=f"low-F0 {eid}", collected=mirrors)
                    assert m["verdict"] == "no_safe_clip", m

            assert not any(r.get("action") == "dry_run_play" for r in read_logs(log_path)), "Low-F0 tern:* clip must never play!"
            print("[PASS] T3.3: low-F0 (< 200 Hz) tern:* clips blocked by hard gate for readiness & fallback playback")
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    # T3.4 (P1-R07 + P1-R08): With runtime TTS ENABLED (no --no-tts) + MockTTSServer:
    # - P1-R07: external unleased/no-pane agent=" tern " / "\tTERN\n" MUST normalize to "tern", return no_safe_clip, ZERO TTS calls!
    # - P1-R08: tern static command_failed missing tern:command_failed:
    #   (1) with tern:error present -> hits static tern:error (ZERO TTS calls)
    #   (2) with BOTH tern:command_failed & tern:error missing (tern:stop present) -> no_safe_clip (ZERO TTS calls, NEVER tern:stop)
    #   (3) with explicit dynamic `text` on ternGoverned agent="tern" -> runtime TTS still works!
    with tempfile.TemporaryDirectory(prefix="vn-t03-tts-gates-") as td:
        base = Path(td)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        wav_tern_err = cache_dir / "tern_error.wav"
        wav_tern_stop = cache_dir / "tern_stop.wav"
        wav_rt = cache_dir / "rt_ok.wav"
        for w in (wav_tern_err, wav_tern_stop, wav_rt):
            w.write_bytes(b"RIFF")

        manifest_with_err = {
            "tern:error#0": {"agent": "tern", "event": "error", "voice": "default", "text": "er", "wav": str(wav_tern_err), "duration_s": 1.0, "f0_med_hz": 350.0},
            "tern:stop#0": {"agent": "tern", "event": "stop", "voice": "default", "text": "st", "wav": str(wav_tern_stop), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest_with_err), encoding="utf-8")

        sock = str(base / "notify.sock")
        tts_sock = base / "tts.sock"
        log_path = base / "logs" / "daemon.jsonl"
        mock_tts = MockTTSServer(tts_sock, wav_rt)
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--tts-timeout", "0.5", "--allow-sim-route", "--dry-run-all", "--lease-ttl-sec", "30.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(60):
                if os.path.exists(sock):
                    break
                time.sleep(0.05)
            assert os.path.exists(sock)

            # P1-R07 + P1-01: No active lease -> padded/mixed-case/33-char truncated & U+001C..U+001F/U+0085/U+3000 "tern" MUST normalize to "tern", return no_safe_clip, ZERO TTS calls!
            # Also assert Python _normalize_identifier matches Swift on U+200B (neither strips ZWSP) and U+001C..U+001F (both strip).
            from tts_worker import TTSWorker
            dummy_w = object.__new__(TTSWorker)
            assert dummy_w._normalize_identifier("tern\u200b", 32, "agy") == "tern\u200b"
            assert dummy_w._normalize_identifier("tern\u001c", 32, "agy") == "tern"
            assert dummy_w._normalize_identifier("tern\u0085", 32, "agy") == "tern"
            assert dummy_w._normalize_identifier("tern\u3000", 32, "agy") == "tern"
            assert dummy_w._normalize_identifier("te\u001crn", 32, "agy") is None
            trunc_escape = "tern" + (" " * 28) + "x"
            assert len(trunc_escape) == 33
            for raw_ag in (" tern ", "\tTERN\n", "  TeRn  ", trunc_escape, "tern\u001c", "tern\u001d", "tern\u001e", "tern\u001f", "tern\u0085", "tern\u3000"):
                r_pad = send_uds(sock, {"agent": raw_ag, "event": "stop", "session": f"r07-nl-{repr(raw_ag)}", "sim_route": "airpods_ok"})
                assert r_pad["status"] == "enqueued", r_pad
                rows_r07 = wait_for_log(
                    log_path,
                    lambda rs, eid=r_pad["event_id"]: any(x.get("event_id") == eid and x.get("action") == "no_safe_clip" for x in rs),
                    desc=f"P1-R07/P1-01 unleased {raw_ag!r} blocked",
                )
                r07_row = next(x for x in rows_r07 if x.get("event_id") == r_pad["event_id"] and x.get("action") == "no_safe_clip")
                assert r07_row.get("agent") == "tern", f"P1-R07/P1-01 expected normalized agent=='tern', got {r07_row}"
            assert len(mock_tts.requests) == 0, f"P1-R07/P1-01: padded/control/truncated 'tern' bypassed namespace gate and called TTS: {mock_tts.requests}"

            mirrors_r08: list[dict] = []
            with ControlClient(sock) as ctrl:
                ctrl.send_json({
                    "op": "lease_open",
                    "protocol": 1,
                    "client": "tern",
                    "conn_id": "t34-tts-1",
                    "epoch": 1,
                    "policy": {"mode": "always", "muted": False, "high_priority_passthrough": True},
                    "window_count": 1,
                })
                assert ctrl.recv_op("lease_ack")["status"] == "ok"

                # P1-R07 + P1-01 with active lease but NO tern_pane -> external padded, 33-char truncated, and U+001C..U+001F "tern" still blocked (even with text!)
                for raw_ext_ag, sid in ((" tern ", "r07-ext-txt"), (trunc_escape, "r07-ext-trunc-txt"), ("tern\u001c", "r01-ext-fs"), ("tern\u001f", "r01-ext-us")):
                    r_pad_ext = send_uds(sock, {"agent": raw_ext_ag, "event": "stop", "text": "spoof", "session": sid, "sim_route": "airpods_ok"})
                    assert r_pad_ext["status"] == "enqueued", r_pad_ext
                    rows_r07e = wait_for_log(
                        log_path,
                        lambda rs, eid=r_pad_ext["event_id"]: any(x.get("event_id") == eid and x.get("action") == "no_safe_clip" for x in rs),
                        desc=f"P1-R07/P1-01 external {raw_ext_ag!r} with text blocked",
                    )
                    r07e_row = next(x for x in rows_r07e if x.get("event_id") == r_pad_ext["event_id"] and x.get("action") == "no_safe_clip")
                    assert r07e_row.get("agent") == "tern", r07e_row
                assert len(mock_tts.requests) == 0, f"P1-R07/P1-01: external padded/control/truncated 'tern' with text called TTS: {mock_tts.requests}"

                # P1-R08 (1): Missing tern:command_failed, tern:error present -> MUST use static tern:error with ZERO TTS calls!
                ctrl.send_json({
                    "op": "emit",
                    "event_id": "r08-cf-err",
                    "source": "tern_command",
                    "agent": "tern",
                    "event": "command_failed",
                    "session": "r08-1",
                    "tern_pane": "910",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "r08-cf-err" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-R08 cf -> tern:error", collected=mirrors_r08)
                rows_r08_1 = wait_for_log(log_path, lambda rs: any(x.get("event_id") == "r08-cf-err" and x.get("action") == "dry_run_play" for x in rs), desc="log r08-cf-err")
                play_r08_1 = next(x for x in rows_r08_1 if x.get("event_id") == "r08-cf-err" and x.get("action") == "dry_run_play")
                assert play_r08_1["wav"] == str(wav_tern_err) and play_r08_1["source"] == "cache", play_r08_1
                assert len(mock_tts.requests) == 0, f"P1-R08(1): static tern:command_failed invoked runtime TTS instead of tern:error fallback: {mock_tts.requests}"

                # P1-R08 (2): Hot-reload manifest removing tern:error (leaving only tern:stop) ->
                # command_failed MUST return no_safe_clip with ZERO TTS calls and NEVER speak tern:stop!
                manifest_no_fail = {
                    "tern:stop#0": manifest_with_err["tern:stop#0"],
                }
                time.sleep(0.05)
                (cache_dir / "manifest.json").write_text(json.dumps(manifest_no_fail), encoding="utf-8")
                ctrl.send_json({"op": "ping_route", "req_id": "r08-reload"})
                assert ctrl.recv_op("route_state")["req_id"] == "r08-reload"

                ctrl.send_json({
                    "op": "emit",
                    "event_id": "r08-cf-none",
                    "source": "tern_command",
                    "agent": "tern",
                    "event": "command_failed",
                    "session": "r08-2",
                    "tern_pane": "910",
                    "sim_route": "airpods_ok",
                })
                m_none = _wait_mirror(ctrl, lambda m: m.get("event_id") == "r08-cf-none" and m.get("verdict") in ("no_safe_clip", "dry_run_play"), timeout=2.0, desc="P1-R08 cf no_safe_clip", collected=mirrors_r08)
                assert m_none["verdict"] == "no_safe_clip", f"P1-R08(2): expected no_safe_clip when both fail pools missing, got {m_none}"
                assert len(mock_tts.requests) == 0, f"P1-R08(2): missing fail pools bypassed contract via runtime TTS: {mock_tts.requests}"

                # P1-R08 (3): Explicit dynamic `text` on ternGoverned agent="tern" STILL uses runtime TTS!
                ctrl.send_json({
                    "op": "emit",
                    "event_id": "r08-dyn-txt",
                    "source": "tern_test",
                    "agent": "tern",
                    "event": "command_failed",
                    "text": "custom dynamic alert",
                    "session": "r08-3",
                    "sim_route": "airpods_ok",
                })
                _wait_mirror(ctrl, lambda m: m.get("event_id") == "r08-dyn-txt" and m.get("verdict") == "dry_run_play", timeout=2.0, desc="P1-R08 dynamic text runtime TTS", collected=mirrors_r08)
                assert len(mock_tts.requests) == 1 and mock_tts.requests[0].get("agent") == "tern", mock_tts.requests

            print("[PASS] T3.4 (P1-R07 + P1-R08): padded ' tern ' blocked under TTS, static tern fallback chain precedes runtime TTS & preserves no_safe_clip fail-pool contract")
        finally:
            mock_tts.close()
            proc.terminate()
            proc.wait(timeout=3)


def main() -> None:
    os.environ.pop("VOICE_NOTIFY_SUMMARY", None)  # set when run inside a session that has the summary mod
    # 0. Static + unit checks
    check_worker_and_generator_unit()
    check_claude_voice_summary()
    subprocess.check_call(["python3", "-m", "py_compile", str(WORKER_PY), str(GEN_CACHE_PY), str(CHECK_SOCKS_PY), str(RENDER_PLIST_PY)])

    # MEDIUM-05: Execute production Swift evaluateRouteSnapshots() directly across 14 device/mic snapshots
    subprocess.check_call([str(DAEMON_BIN), "--self-test-route"])
    # P1-05 & P1-14: Execute Swift handlePlayInterruptedRoute() self-test (dedup rollback + route_state push + no text leak)
    subprocess.check_call([str(DAEMON_BIN), "--self-test-interrupt"])
    # P1-R01, P1-R02, P1-R03: Deterministic Swift concurrency self-test (A->B->C supersedure, non-blocking coalesced heartbeat, monotonic route_seq)
    subprocess.check_call([str(DAEMON_BIN), "--self-test-concurrency"])

    # Check --check-route schema includes fail-closed mic_state and require_headphones toggle
    route_out = json.loads(subprocess.check_output([str(DAEMON_BIN), "--check-route"]).decode("utf-8"))
    assert "mic_state" in route_out["input"] and "allowed" in route_out and route_out["require_headphones"] is False, route_out
    route_hp_out = json.loads(subprocess.check_output([str(DAEMON_BIN), "--check-route", "--require-headphones"]).decode("utf-8"))
    assert "mic_state" in route_hp_out["input"] and "allowed" in route_hp_out and route_hp_out["require_headphones"] is True, route_hp_out

    # 1. Real TTSWorker IPC tests
    check_real_tts_worker_ipc()

    # 2. Production daemon security tests
    check_prod_daemon_security_and_locks()

    # 2b. Lost socket (e.g. external volume dropped and remounted) triggers a non-zero exit
    check_lost_socket_exits_nonzero()

    # 2d. Ticket 01: daemon control channel, safe FD handover & Voice Bridge
    check_control_channel_and_bridge()

    # 2e. Ticket 02: Hook & TS extension tern_pane tagging, Speak Policy arbitration & dual-source fusion
    check_hook_tern_pane_tagging()
    check_speak_policy_arbitration()
    check_dual_source_fusion_and_holdback()

    # 2f. Ticket 03: Agent-neutral Tern fallback, strict semantic whitelist, 6-pool readiness & F0 gate
    check_neutral_fallback_and_readiness()

    # 2c. Default route policy (no --require-headphones): speakers/HDMI/virtual outputs allowed when mic is idle,
    #     while mic busy/unknown still fail closed before TTS and post-synth.
    with tempfile.TemporaryDirectory(prefix="vn-default-route-") as tmp_def:
        def_base = Path(tmp_def)
        def_cache = def_base / "cache"
        def_cache.mkdir()
        def_wav = def_cache / "def_v0.wav"
        def_wav.write_bytes(b"RIFF")
        def_rt_wav = def_cache / "def_rt.wav"
        def_rt_wav.write_bytes(b"RIFF")
        def_manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "v0", "wav": str(def_wav), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(def_wav), "duration_s": 1.0, "f0_med_hz": 340.0},
        }
        (def_cache / "manifest.json").write_text(json.dumps(def_manifest), encoding="utf-8")

        def_sock = str(def_base / "notify.sock")
        def_log = def_base / "logs" / "daemon.jsonl"
        def_mock_tts = MockTTSServer(def_base / "tts.sock", def_rt_wav)
        def_proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(def_base), "--tts-timeout", "0.35", "--allow-sim-route"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                if os.path.exists(def_sock) and os.stat(def_sock).st_mode & 0o777 == 0o600:
                    break
                time.sleep(0.05)
            assert os.path.exists(def_sock), "Default-route daemon socket did not appear"
            def_ping = send_uds(def_sock, {"agent": "claude", "event": "ping"})
            assert def_ping["require_headphones"] is False and def_ping["allow_sim_route"] is True, def_ping

            for sim in ("speakers", "hdmi", "virt"):
                r = send_uds(def_sock, {"agent": "claude", "event": "stop", "session": f"def-ok-{sim}", "sim_route": sim, "dry_run": True})
                assert r["status"] == "enqueued", r
            wait_for_log(
                def_log,
                lambda rs: sum(1 for r in rs if r.get("action") == "dry_run_play" and str(r.get("session", "")).startswith("def-ok-")) == 3,
                desc="default mode allows speakers/hdmi/virt",
            )

            reqs_before_def = len(def_mock_tts.requests)
            for sim in ("airpods_call", "mic_unknown"):
                r = send_uds(def_sock, {"agent": "claude", "event": "stop", "project": "p", "session": f"def-blk-{sim}", "sim_route": sim, "dry_run": True})
                assert r["status"] == "enqueued", r
            wait_for_log(
                def_log,
                lambda rs: sum(1 for r in rs if r.get("action") == "blocked_preplay" and str(r.get("session", "")).startswith("def-blk-")) == 2,
                desc="default mode still blocks busy/unknown mic",
            )
            assert len(def_mock_tts.requests) == reqs_before_def, "Mic-blocked route must not invoke runtime TTS!"

            # Post-synth: switching to speakers still plays in default mode, while mic becoming busy blocks.
            assert send_uds(def_sock, {"agent": "claude", "event": "permission_prompt", "tool": "Bash", "session": "def-post-spk", "sim_route": "airpods_ok", "sim_route_post": "speakers", "dry_run": True})["status"] == "enqueued"
            assert send_uds(def_sock, {"agent": "claude", "event": "permission_prompt", "tool": "Edit", "session": "def-post-mic", "sim_route": "speakers", "sim_route_post": "airpods_call", "dry_run": True})["status"] == "enqueued"
            wait_for_log(
                def_log,
                lambda rs: any(r.get("session") == "def-post-spk" and r.get("action") == "dry_run_play" for r in rs)
                and any(r.get("session") == "def-post-mic" and r.get("action") == "blocked_post_synth" for r in rs),
                desc="default mode post-synth speaker allow & mic block",
            )
            print("[PASS] default route mode: speakers/HDMI/virt allowed when mic idle, busy/unknown mic still fail-closed")
        finally:
            def_mock_tts.close()
            def_proc.terminate()
            def_proc.wait(timeout=3)

    # 3. Full end-to-end test suite with --allow-sim-route --require-headphones
    with tempfile.TemporaryDirectory(prefix="vn-test-") as tmp:
        base = Path(tmp)
        cache_dir = base / "cache"
        cache_dir.mkdir()
        fake_wav_0 = cache_dir / "fake_v0.wav"
        fake_wav_1 = cache_dir / "fake_v1.wav"
        fake_wav_2 = cache_dir / "fake_v2.wav"
        for fw in (fake_wav_0, fake_wav_1, fake_wav_2):
            fw.write_bytes(b"RIFF")
        rt_wav = cache_dir / "rt_ok.wav"
        rt_wav.write_bytes(b"RIFF")

        manifest = {
            "claude:stop#0": {"agent": "claude", "event": "stop", "voice": "default", "text": "v0", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:stop#1": {"agent": "claude", "event": "stop", "voice": "default", "text": "v1", "wav": str(fake_wav_1), "duration_s": 1.0, "f0_med_hz": 355.0},
            "claude:stop#2": {"agent": "claude", "event": "stop", "voice": "default", "text": "v2", "wav": str(fake_wav_2), "duration_s": 1.0, "f0_med_hz": 360.0},
            "claude:permission_prompt#0": {"agent": "claude", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 340.0},
            "claude:needs_input#0": {"agent": "claude", "event": "needs_input", "voice": "default", "text": "input", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 345.0},
            "claude:error#0": {"agent": "claude", "event": "error", "voice": "default", "text": "err", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "claude:bad_low#0": {"agent": "claude", "event": "bad_low", "voice": "bad", "text": "no", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 120.0},
            "agy:stop#0": {"agent": "agy", "event": "stop", "voice": "default", "text": "ok", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 370.0},
            "agy:needs_input#0": {"agent": "agy", "event": "needs_input", "voice": "default", "text": "input", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 365.0},
            "agy:error#0": {"agent": "agy", "event": "error", "voice": "default", "text": "err", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 375.0},
            "codex:stop#0": {"agent": "codex", "event": "stop", "voice": "default", "text": "ok", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "codex:permission_prompt#0": {"agent": "codex", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "codex:needs_input#0": {"agent": "codex", "event": "needs_input", "voice": "default", "text": "ask", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "pi:stop#0": {"agent": "pi", "event": "stop", "voice": "default", "text": "ok", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "pi:permission_prompt#0": {"agent": "pi", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "pi:needs_input#0": {"agent": "pi", "event": "needs_input", "voice": "default", "text": "ask", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "pi:error#0": {"agent": "pi", "event": "error", "voice": "default", "text": "err", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "omp:stop#0": {"agent": "omp", "event": "stop", "voice": "default", "text": "ok", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "omp:permission_prompt#0": {"agent": "omp", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "omp:needs_input#0": {"agent": "omp", "event": "needs_input", "voice": "default", "text": "ask", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
            "omp:error#0": {"agent": "omp", "event": "error", "voice": "default", "text": "err", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 350.0},
        }
        (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        sock = str(base / "notify.sock")
        tts_sock = base / "tts.sock"
        log_path = base / "logs" / "daemon.jsonl"
        mock_tts = MockTTSServer(tts_sock, rt_wav)
        proc = subprocess.Popen(
            [str(DAEMON_BIN), "--base-dir", str(base), "--tts-timeout", "0.35", "--allow-sim-route", "--require-headphones"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                if os.path.exists(sock) and os.stat(sock).st_mode & 0o777 == 0o600:  # bind, then chmod
                    break
                time.sleep(0.05)
            assert os.path.exists(sock), "Daemon socket did not appear"
            mode = os.stat(sock).st_mode & 0o777
            assert mode == 0o600, f"Expected 0600 socket, got {oct(mode)}"

            # 3.1 Manifest double F0 gate rejected low-F0 clip (20 valid / 21 total, 18 pools)
            ping = send_uds(sock, {"agent": "claude", "event": "ping"})
            assert ping["clips"] == 20 and ping["pools"] == 18 and ping["tts_sock_present"] is True and ping["allow_sim_route"] is True and ping["require_headphones"] is True

            # 3.2 sim_route with dry_run=False STILL forces dry_run_play (never real audio)
            r_h1 = send_uds(sock, {"agent": "claude", "event": "stop", "session": "h1-force-dry", "sim_route": "airpods_ok", "dry_run": False})
            assert r_h1["status"] == "enqueued"
            rows = wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "h1-force-dry" and r.get("action") == "dry_run_play" for r in rs),
                desc="h1-force-dry dry_run_play",
            )
            assert not any(r.get("session") == "h1-force-dry" and r.get("action") == "played" for r in rows)

            # 3.3 Swift daemon framing: fragmented multi-byte UTF-8 JSONL, incomplete_frame, frame_too_large
            frag_payload = (json.dumps({"agent": "claude", "event": "stop", "session": "m1-frag", "text": "日本語テスト。", "sim_route": "airpods_ok", "dry_run": True}, ensure_ascii=False) + "\n").encode("utf-8")
            frag_resp = json.loads(send_uds_raw(sock, frag_payload, chunk_size=5, delay=0.005).decode("utf-8"))
            assert frag_resp["status"] == "enqueued", frag_resp
            wait_for_log(log_path, lambda rs: any(r.get("session") == "m1-frag" and r.get("action") == "dry_run_play" for r in rs), desc="m1-frag play")

            inc_resp = json.loads(send_uds_raw(sock, b'{"agent":"claude","event":"ping"}').decode("utf-8"))
            assert inc_resp["status"] == "incomplete_frame", inc_resp
            big_resp = json.loads(send_uds_raw(sock, b'{"agent":"claude","event":"ping","pad":"' + (b"a" * 20_000) + b'"}\n').decode("utf-8"))
            assert big_resp["status"] == "frame_too_large", big_resp

            # 3.4 All 5 blocked routes (including mic_unknown) blocked before playback & before TTS!
            reqs_before = len(mock_tts.requests)
            for sim in ("speakers", "hdmi", "virt", "airpods_call", "mic_unknown"):
                r = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"blk-{sim}", "sim_route": sim, "dry_run": True})
                assert r["status"] == "enqueued", f"Expected fast enqueue, got {r}"

            rows = wait_for_log(
                log_path,
                lambda rs: sum(1 for r in rs if r.get("action") == "blocked_preplay" and str(r.get("session", "")).startswith("blk-")) == 5,
                desc="5 blocked_preplay routes",
            )
            assert any(r.get("session") == "blk-mic_unknown" and "blocked_mic_unknown" in str(r.get("reason")) for r in rows)
            assert len(mock_tts.requests) == reqs_before, "Blocked route must not invoke runtime TTS!"

            # 3.4b Route-blocked event rolls back dedup keys so a retry once headphones reconnect plays
            r_blk_perm = send_uds(
                sock,
                {"agent": "claude", "event": "permission_prompt", "dedup_tool": "Bash", "session": "route-rb-1", "sim_route": "airpods_call", "dry_run": True},
            )
            assert r_blk_perm["status"] == "enqueued", r_blk_perm
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "route-rb-1" and r.get("action") == "blocked_preplay" for r in rs),
                desc="route-rb-1 blocked_preplay",
            )
            r_retry_ok = send_uds(
                sock,
                {"agent": "claude", "event": "permission_prompt", "session": "route-rb-1", "sim_route": "airpods_ok", "dry_run": True},
            )
            assert r_retry_ok["status"] == "enqueued", f"Route-blocked event poisoned dedup: {r_retry_ok}"
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "route-rb-1" and r.get("action") == "dry_run_play" for r in rs),
                desc="route-rb-1 retry played after route rollback",
            )

            # 3.5 Static multi-variant fast-path: strictly assert 4 plays, 0 TTS calls, 0 consecutive repeats
            for idx in range(4):
                r = send_uds(sock, {"agent": "claude", "event": "stop", "session": f"rot-{idx}", "sim_route": "airpods_ok", "dry_run": True})
                assert r["status"] == "enqueued"
            rows = wait_for_log(
                log_path,
                lambda rs: sum(1 for r in rs if r.get("action") == "dry_run_play" and str(r.get("session", "")).startswith("rot-")) == 4,
                desc="4 static pool rotations",
            )
            pool_plays = [r for r in rows if r.get("action") == "dry_run_play" and str(r.get("session", "")).startswith("rot-")]
            assert len(pool_plays) == 4, f"Expected exactly 4 pool plays, got {len(pool_plays)}"
            assert all(r.get("source") == "cache_pool" for r in pool_plays)
            assert len(mock_tts.requests) == reqs_before, "Static fast-path must NOT wake runtime TTS!"
            for a, b in zip(pool_plays, pool_plays[1:]):
                assert a["wav"] != b["wav"], f"Consecutive variant repeated: {a['wav']}"

            # 3.5b Non-interpolated project/tool on needs_input stays on static cache_pool (0 GPU wakeups)
            reqs_before_nogpu = len(mock_tts.requests)
            assert send_uds(
                sock,
                {
                    "agent": "claude",
                    "event": "needs_input",
                    "project": "ignored-proj",
                    "tool": "AskUserQuestion",
                    "session": "ctx-no-gpu",
                    "sim_route": "airpods_ok",
                    "dry_run": True,
                },
            )["status"] == "enqueued"
            nogpu_rows = wait_for_log(
                log_path,
                lambda rs: any(
                    r.get("session") == "ctx-no-gpu"
                    and r.get("action") == "dry_run_play"
                    and r.get("source") == "cache_pool"
                    for r in rs
                ),
                desc="ctx-no-gpu static cache_pool play",
            )
            assert any(r.get("session") == "ctx-no-gpu" and r.get("source") == "cache_pool" for r in nogpu_rows)
            assert len(mock_tts.requests) == reqs_before_nogpu, "Unused project/tool on needs_input must NOT wake runtime TTS!"

            # 3.6 Dedup isolation + distinct tools in same session do NOT mask each other
            assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "iso1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": "Bash", "session": "iso1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": "Bash", "session": "iso1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "dedup_dropped"
            assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": "Edit", "session": "iso1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"

            # 3.6b PermissionRequest (with tool) followed by a tool-less Notification is one alert
            perm = {"agent": "claude", "event": "permission_prompt", "sim_route": "airpods_ok", "dry_run": True}
            assert send_uds(sock, {**perm, "session": "ctx1", "project": "demo", "tool": "Bash"})["status"] == "enqueued"
            assert send_uds(sock, {**perm, "session": "ctx1", "project": "demo"})["status"] == "dedup_dropped"
            assert send_uds(sock, {**perm, "session": "ctx1", "project": "demo", "tool": "Edit"})["status"] == "enqueued"
            assert send_uds(sock, {**perm, "session": "ctx2", "project": "demo"})["status"] == "enqueued"
            wait_for_log(
                log_path,
                lambda rs: sum(1 for r in rs if r.get("action") == "dry_run_play" and r.get("session") in ("ctx1", "ctx2")) == 3,
                desc="context permission dedup",
            )

            # 3.7 Post-synthesis route race guard
            assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": "Bash", "session": "race1", "sim_route": "airpods_ok", "sim_route_post": "speakers", "dry_run": True})["status"] == "enqueued"
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "race1" and r.get("action") == "blocked_post_synth" and r.get("source") == "runtime" for r in rs),
                desc="post-synth route block",
            )

            # 3.8 Dynamic text cache miss
            assert send_uds(sock, {"agent": "claude", "event": "stop", "session": "dyn1", "text": "動的テストです。", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "dyn1" and r.get("action") == "dry_run_play" and r.get("source") == "runtime" and r.get("cache_hit") is False for r in rs),
                desc="dynamic cache miss",
            )

            # 3.9 Runtime low-F0 rejected by daemon gate -> fallback to cache
            mock_tts.mode = "low_f0"
            assert send_uds(sock, {"agent": "claude", "event": "stop", "project": "demo", "session": "low1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            wait_for_log(
                log_path,
                lambda rs: any(r.get("action") == "tts_rejected_gate" for r in rs)
                and any(r.get("session") == "low1" and r.get("action") == "dry_run_play" and r.get("source") == "cache" for r in rs),
                desc="low-F0 rejection & fallback",
            )

            # Warm up hook binary once
            missing_sock = str(base / "nonexistent.sock")
            subprocess.check_output([str(HOOK_BIN), "--agent", "agy", "--sock", missing_sock, "--emit-empty-json"], input=b"{}")

            # Verify VOICE_NOTIFY_BASE_DIR env resolution on hook binary (without --sock)
            env_with_base = dict(os.environ)
            env_with_base["VOICE_NOTIFY_BASE_DIR"] = str(base)
            env_with_base.pop("VOICE_NOTIFY_SOCK", None)
            subprocess.check_output(
                [str(HOOK_BIN), "--agent", "claude", "--event", "stop", "--sim-route", "airpods_ok", "--dry-run"],
                input=json.dumps({"session_id": "env-base-1"}).encode("utf-8"),
                env=env_with_base,
            )
            wait_for_log(log_path, lambda rs: any(r.get("session") == "env-base-1" and r.get("action") == "dry_run_play" for r in rs), desc="VOICE_NOTIFY_BASE_DIR hook delivery")

            # 3.10 Slow TTS worker times out without blocking hook (<100 ms)
            mock_tts.mode = "slow"
            t0 = time.perf_counter()
            out_slow = subprocess.check_output(
                [str(HOOK_BIN), "--agent", "agy", "--event", "stop", "--project", "slowproj", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", "--emit-empty-json"],
                input=json.dumps({"conversationId": "slow-c1", "rootConversationId": "slow-c1", "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}).encode("utf-8"),
            )
            slow_hook_ms = (time.perf_counter() - t0) * 1000.0
            assert out_slow.decode("utf-8").strip() == "{}"
            assert slow_hook_ms < 100.0, f"Hook blocked by slow TTS worker: {slow_hook_ms:.1f}ms"
            wait_for_log(log_path, lambda rs: any(r.get("action") == "tts_timeout_or_bad_response" for r in rs), timeout=3.0, desc="slow TTS timeout")

            # 3.11 Hook with unclosed stdin pipe must NOT hang (exits quickly with {})
            default_agy_before = sum(
                1
                for r in read_logs(log_path)
                if r.get("agent") == "agy" and r.get("session") == "default" and r.get("action") == "dry_run_play"
            )
            r_fd, w_fd = os.pipe()
            try:
                t0_pipe = time.perf_counter()
                hook_p = subprocess.Popen(
                    [str(HOOK_BIN), "--agent", "agy", "--event", "stop", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", "--emit-empty-json"],
                    stdin=r_fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                os.close(r_fd)
                r_fd = -1
                out_pipe, _ = hook_p.communicate(timeout=1.0)
                pipe_ms = (time.perf_counter() - t0_pipe) * 1000.0
                assert hook_p.returncode == 0 and out_pipe.decode("utf-8").strip() == "{}"
                assert pipe_ms < 250.0, f"Hook stalled on open stdin pipe: {pipe_ms:.1f}ms"
            finally:
                if r_fd >= 0:
                    os.close(r_fd)
                os.close(w_fd)
            wait_for_log(
                log_path,
                lambda rs: sum(
                    1
                    for r in rs
                    if r.get("agent") == "agy" and r.get("session") == "default" and r.get("action") == "dry_run_play"
                )
                >= default_agy_before + 1,
                timeout=3.0,
                desc="3.11 open-stdin agy stop drained",
            )

            # 3.12 Hook event mapping + combined ERROR+fullyIdle=false test
            mock_tts.mode = "ok"
            for payload_in in (
                {"conversationId": "sub-1", "rootConversationId": "root-1", "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
                {"conversationId": "cancel-1", "rootConversationId": "cancel-1", "hookEventName": "Stop", "terminationReason": "USER_CANCELED", "fullyIdle": True},
                {"conversationId": "bg-1", "rootConversationId": "bg-1", "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": False},
            ):
                subprocess.check_output(
                    [str(HOOK_BIN), "--agent", "agy", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", "--emit-empty-json"],
                    input=json.dumps(payload_in).encode("utf-8"),
                )
            # Claude Stop with in-flight background work is a pause, not a completion (with and without --event stop).
            bg_task = {"id": "b1", "type": "shell", "status": "running", "description": "tests", "command": "make test"}
            for sid, extra_flags in (("cl-bg-mapped", []), ("cl-bg-override", ["--event", "stop"])):
                subprocess.check_output(
                    [str(HOOK_BIN), "--agent", "claude", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *extra_flags],
                    input=json.dumps({"session_id": sid, "hook_event_name": "Stop", "background_tasks": [bg_task]}).encode("utf-8"),
                )
            # Non-alert lifecycle hooks (PostToolUse, SubagentStop, PostInvocation) are suppressed without --event.
            for agent_arg, extra_flags, payload_in in (
                ("claude", [], {"hook_event_name": "PostToolUse", "session_id": "sup-post"}),
                ("codex", [], {"hook_event_name": "SubagentStop", "thread_id": "sup-cx-sub"}),
                ("agy", ["--emit-empty-json"], {"hookEventName": "PostInvocation", "conversationId": "sup-agy-post", "rootConversationId": "sup-agy-post"}),
            ):
                subprocess.check_output(
                    [str(HOOK_BIN), "--agent", agent_arg, "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *extra_flags],
                    input=json.dumps(payload_in).encode("utf-8"),
                )
            hook_mapping_cases = [
                ("agy", ["--emit-empty-json"], {"conversationId": "ask-1", "rootConversationId": "ask-1", "hookEventName": "PreToolUse", "toolCall": {"name": "ask_question"}}, ("ask-1", "agy", "needs_input")),
                ("agy", ["--emit-empty-json"], {"conversationId": "err-idle", "rootConversationId": "err-idle", "hookEventName": "Stop", "terminationReason": "ERROR", "fullyIdle": True}, ("err-idle", "agy", "error")),
                ("agy", ["--emit-empty-json"], {"conversationId": "err-bg-l4", "rootConversationId": "err-bg-l4", "hookEventName": "Stop", "terminationReason": "ERROR", "fullyIdle": False}, ("err-bg-l4", "agy", "error")),
                ("claude", [], {"session_id": "cl-idle", "hook_event_name": "Notification", "notification_type": "idle_prompt"}, ("cl-idle", "claude", "needs_input")),
                ("claude", [], {"session_id": "cl-fail", "hook_event_name": "StopFailure"}, ("cl-fail", "claude", "error")),
                ("claude", ["--event", "stop"], {"session_id": "cl-done", "hook_event_name": "Stop", "background_tasks": []}, ("cl-done", "claude", "stop")),
                ("claude", ["--event", "error"], {"session_id": "cl-fail-bg", "hook_event_name": "StopFailure", "background_tasks": [bg_task]}, ("cl-fail-bg", "claude", "error")),
                ("claude", [], {"session_id": "cl-ask", "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}, ("cl-ask", "claude", "needs_input")),
                ("claude", [], {"session_id": "cl-plan", "hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode"}, ("cl-plan", "claude", "needs_input")),
                ("codex", [], {"thread_id": "cx-stop", "hook_event_name": "Stop"}, ("cx-stop", "codex", "stop")),
                ("codex", [], {"thread_id": "cx-perm", "hook_event_name": "PermissionRequest"}, ("cx-perm", "codex", "permission_prompt")),
                ("codex", [], {"thread_id": "cx-ask", "hook_event_name": "PreToolUse", "tool_name": "request_user_input"}, ("cx-ask", "codex", "needs_input")),
            ]
            # Batch in groups of 4 (< maxQueueSize of 5) and drain each batch to prevent priority eviction flakes.
            rows = []
            for batch_idx in range(0, len(hook_mapping_cases), 4):
                batch = hook_mapping_cases[batch_idx : batch_idx + 4]
                for agent_arg, extra_flags, payload_in, _expected in batch:
                    subprocess.check_output(
                        [str(HOOK_BIN), "--agent", agent_arg, "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *extra_flags],
                        input=json.dumps(payload_in).encode("utf-8"),
                    )
                expected_batch = [expected for _, _, _, expected in batch]
                rows = wait_for_log(
                    log_path,
                    lambda rs, exp=expected_batch: all(
                        any(
                            r.get("session") == sid
                            and r.get("agent") == ag
                            and r.get("ev") == ev
                            and r.get("action") == "dry_run_play"
                            for r in rs
                        )
                        for sid, ag, ev in exp
                    ),
                    timeout=3.0,
                    desc=f"hook event mapping batch {batch_idx // 4 + 1} ({', '.join(sid for sid, _, _ in expected_batch)})",
                )
            for suppressed_sid in ("sub-1", "cancel-1", "bg-1", "cl-bg-mapped", "cl-bg-override", "sup-post", "sup-cx-sub", "sup-agy-post"):
                assert not any(r.get("session") == suppressed_sid for r in rows), f"Suppressed event leaked: {suppressed_sid}"

            # 3.12a0 Claude fires PreToolUse + PermissionRequest for one question, then a tool-less Notification ~6 s later.
            ask_pre = ({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}, "needs_input")
            ask_perm = ({"hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion"}, "permission_prompt")
            plan_pre = ({"hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode"}, "needs_input")
            plan_perm = ({"hook_event_name": "PermissionRequest", "tool_name": "ExitPlanMode"}, "permission_prompt")
            ask_note = ({"hook_event_name": "Notification", "notification_type": "permission_prompt"}, None)
            bash_perm = ({"hook_event_name": "PermissionRequest", "tool_name": "Bash"}, "permission_prompt")
            edit_perm = ({"hook_event_name": "PermissionRequest", "tool_name": "Edit"}, "permission_prompt")
            for sid, steps, explicit, expected in (
                ("q-flags", (ask_pre, ask_perm, ask_note), True, ["needs_input"]),
                ("q-mapped", (ask_pre, ask_perm, ask_note), False, ["needs_input"]),
                ("q-reversed", (ask_perm, ask_pre, ask_note), True, ["needs_input"]),
                ("q-after-perm", (bash_perm, ask_pre, ask_perm), True, ["permission_prompt", "needs_input"]),
                ("q-plan-then-bash", (plan_pre, plan_perm, bash_perm, ask_note), True, ["needs_input", "permission_prompt"]),
                ("q-bash-edit-default", (bash_perm, edit_perm, bash_perm, ask_note), True, ["permission_prompt", "permission_prompt"]),
            ):
                for step_payload, step_event in steps:
                    subprocess.run(
                        [str(HOOK_BIN), "--agent", "claude", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *(["--event", step_event] if explicit and step_event else [])],
                        input=json.dumps({"session_id": sid, **step_payload}).encode(), check=True,
                    )
                q_rows = wait_for_log(
                    log_path,
                    lambda rs, s=sid, n=len(steps): sum(r.get("session") == s and r.get("action") in ("dry_run_play", "dedup_dropped") for r in rs) == n,
                    desc=f"question alerts settle ({sid})",
                )
                q_played = sorted(r["ev"] for r in q_rows if r.get("session") == sid and r.get("action") == "dry_run_play")
                assert q_played == sorted(expected), f"{sid}: expected {expected}, played {q_played}"

            # Asymmetric --include-context on PermissionRequest(AskUserQuestion) vs plain PreToolUse: 1 alert, 0 TTS calls
            tts_reqs_before_asym = len(mock_tts.requests)
            for step_payload, extra_flags in (
                (ask_pre[0], ["--event", "needs_input"]),
                (ask_perm[0], ["--event", "permission_prompt", "--include-context"]),
            ):
                subprocess.run(
                    [str(HOOK_BIN), "--agent", "claude", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *extra_flags],
                    input=json.dumps({"session_id": "q-asym-ctx", **step_payload}).encode(), check=True,
                )
            asym_rows = wait_for_log(
                log_path,
                lambda rs: sum(r.get("session") == "q-asym-ctx" and r.get("action") in ("dry_run_play", "dedup_dropped") for r in rs) == 2,
                desc="asymmetric --include-context question dedup",
            )
            asym_played = [r["ev"] for r in asym_rows if r.get("session") == "q-asym-ctx" and r.get("action") == "dry_run_play"]
            assert asym_played == ["needs_input"], f"q-asym-ctx: expected ['needs_input'], played {asym_played}"
            assert len(mock_tts.requests) == tts_reqs_before_asym, "Asymmetric --include-context AskUserQuestion must NOT wake runtime TTS!"

            # 3.12a VOICE_NOTIFY_SUMMARY=1 mutes only what the summary mod announces itself.
            summary_env = {**os.environ, "VOICE_NOTIFY_SUMMARY": "1"}
            for sid, payload, flags in (
                ("sum-stop", {"hook_event_name": "Stop"}, ["--event", "stop"]),
                ("sum-perm", {"hook_event_name": "PermissionRequest", "tool_name": "Bash"}, ["--event", "permission_prompt"]),
                ("sum-ask", {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}, ["--event", "needs_input"]),
                ("sum-note", {"hook_event_name": "Notification", "notification_type": "permission_prompt"}, []),
                ("sum-fail", {"hook_event_name": "StopFailure"}, ["--event", "error"]),
                ("sum-idle", {"hook_event_name": "Notification", "notification_type": "idle_prompt"}, []),
            ):
                subprocess.run(
                    [str(HOOK_BIN), "--agent", "claude", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", *flags],
                    input=json.dumps({"session_id": sid, **payload}).encode(), env=summary_env, check=True,
                )
            summary_rows = wait_for_log(
                log_path,
                lambda rs: all(any(r.get("session") == sid and r.get("action") == "dry_run_play" for r in rs) for sid in ("sum-fail", "sum-idle")),
                desc="events the summary mod does not cover still alert",
            )
            for muted in ("sum-stop", "sum-perm", "sum-ask", "sum-note"):
                assert not any(r.get("session") == muted for r in summary_rows), f"Muted event leaked: {muted}"

            # 3.12b End-to-end Pi & OMP TypeScript extensions executed with bun (if bun is installed)
            bun_bin = shutil.which("bun")
            if not bun_bin:
                if os.environ.get("STRICT_TESTS") == "1":
                    raise AssertionError("STRICT_TESTS=1: bun is required for Pi/OMP extension tests")
                print("[SKIP] Pi & OMP TypeScript extensions (needs bun)")
            else:
                child_transcript = base / "child_pi.jsonl"
                child_transcript.write_text(json.dumps({"parentSession": "root-s"}) + "\n", encoding="utf-8")
                ext_driver = f"""
import piExt from {json.dumps(str(REPO / "integrations" / "pi-voice-notify.ts"))};
import ompExt from {json.dumps(str(REPO / "integrations" / "omp-voice-notify.ts"))};

function makeBus() {{
  const map = new Map();
  return {{
    on(name, fn) {{
      if (!map.has(name)) map.set(name, []);
      map.get(name).push(fn);
    }},
    async emit(name, ev, ctx) {{
      for (const fn of (map.get(name) || [])) await fn(ev, ctx);
    }},
  }};
}}

const piBus = makeBus();
piExt(piBus);
const tuiCtx = (sid, tfile = "") => ({{ mode: "tui", hasUI: true, sessionManager: {{ getSessionId: () => sid, getSessionFile: () => tfile }} }});
const headlessCtx = (sid) => ({{ mode: "json", hasUI: false, sessionManager: {{ getSessionId: () => sid }} }});

// Suppressed Pi subagent / child sessions
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant" }}] }}, headlessCtx("pi-headless"));
await piBus.emit("agent_settled", {{}}, headlessCtx("pi-headless"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant" }}] }}, tuiCtx("pi-child", {json.dumps(str(child_transcript))}));
await piBus.emit("agent_settled", {{}}, tuiCtx("pi-child", {json.dumps(str(child_transcript))}));

// Active Pi events (batched <= 4 with flush + drain pause to stay below maxQueueSize=5):
// Batch 1 (3 active): stop, error, post-abort stop
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "end_turn" }}] }}, tuiCtx("pi-ok"));
await piBus.emit("agent_settled", {{}}, tuiCtx("pi-ok"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "error", errorMessage: "rate_limit" }}] }}, tuiCtx("pi-err"));
await piBus.emit("agent_settled", {{}}, tuiCtx("pi-err"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "aborted" }}] }}, tuiCtx("pi-abort-msg"));
await piBus.emit("agent_settled", {{}}, tuiCtx("pi-abort-msg"));
await piBus.emit("agent_end", {{ messages: [] }}, tuiCtx("pi-abort-flag"));
await piBus.emit("agent_settled", {{ aborted: true }}, tuiCtx("pi-abort-flag"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "stop" }}] }}, tuiCtx("pi-after-abort"));
await piBus.emit("agent_settled", {{ aborted: false }}, tuiCtx("pi-after-abort"));
await piBus.emit("session_shutdown", {{}}, tuiCtx("drain"));
await new Promise((r) => setTimeout(r, 120));

// Batch 2 (3 active): ask_user, ui_prompt_start(confirm), plan_mode_complete
await piBus.emit("tool_execution_start", {{ toolName: "ask_user", toolCallId: "q1" }}, tuiCtx("pi-ask"));
await piBus.emit("tool_execution_end", {{ toolName: "ask_user", toolCallId: "q1" }}, tuiCtx("pi-ask"));
await piBus.emit("ui_prompt_start", {{ kind: "confirm", title: "Allow?" }}, tuiCtx("pi-perm"));
await piBus.emit("tool_execution_end", {{ toolName: "plan_mode_complete", isError: false, result: {{ details: {{ plan: "Step 1" }} }} }}, tuiCtx("pi-plan"));
await piBus.emit("session_shutdown", {{}}, tuiCtx("pi-ok"));
await new Promise((r) => setTimeout(r, 120));

// Batch 2b (2 active): plan_mode_complete consumes pendingPlan once on its own ui_prompt_start, then next confirm alerts
await piBus.emit("tool_execution_end", {{ toolName: "plan_mode_complete", isError: false, result: {{ details: {{ plan: "Step 1" }} }} }}, tuiCtx("pi-plan-then-perm"));
await piBus.emit("ui_prompt_start", {{ kind: "select", title: "Approve plan?" }}, tuiCtx("pi-plan-then-perm"));
await piBus.emit("ui_prompt_start", {{ kind: "confirm", title: "Allow bash?" }}, tuiCtx("pi-plan-then-perm"));
await piBus.emit("session_shutdown", {{}}, tuiCtx("drain"));
await new Promise((r) => setTimeout(r, 120));

// Batch 2c (3 active): ask_user without toolCallId cleans up pendingQuestions + interleaved headless abort doesn't clobber main TUI
await piBus.emit("tool_execution_start", {{ toolName: "ask_user" }}, tuiCtx("pi-nocallid"));
await piBus.emit("tool_execution_end", {{ toolName: "ask_user" }}, tuiCtx("pi-nocallid"));
await piBus.emit("ui_prompt_start", {{ kind: "confirm", title: "Allow edit?" }}, tuiCtx("pi-nocallid"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "end_turn" }}] }}, tuiCtx("pi-interleaved"));
await piBus.emit("agent_end", {{ messages: [{{ role: "assistant", stopReason: "aborted" }}] }}, headlessCtx("pi-headless-interleaved"));
await piBus.emit("agent_settled", {{}}, tuiCtx("pi-interleaved"));
await piBus.emit("session_shutdown", {{}}, tuiCtx("drain"));
await new Promise((r) => setTimeout(r, 120));

const ompBus = makeBus();
ompExt(ompBus);
const ompMain = (sid) => ({{ agent: {{ kind: "main" }}, sessionManager: {{ getSessionId: () => sid }} }});
const ompSub = (sid) => ({{ agent: {{ kind: "sub" }}, sessionManager: {{ getSessionId: () => sid }} }});
const ompHeadless = (sid) => ({{ agent: {{ kind: "main" }}, mode: "json", hasUI: false, sessionManager: {{ getSessionId: () => sid }} }});

// Suppressed OMP subagent and headless sessions
await ompBus.emit("session_stop", {{ last_assistant_message: {{}} }}, ompSub("omp-sub"));
await ompBus.emit("tool_approval_requested", {{ toolName: "bash" }}, ompSub("omp-sub"));
await ompBus.emit("session_stop", {{ last_assistant_message: {{ stopReason: "end_turn" }} }}, ompHeadless("omp-headless"));
await ompBus.emit("tool_approval_requested", {{ toolName: "bash" }}, ompHeadless("omp-headless"));

// Active OMP events (batched <= 4 with flush + drain pause):
// Batch 3 (3 active): stop, error, approval
await ompBus.emit("session_stop", {{ last_assistant_message: {{ stopReason: "end_turn" }} }}, ompMain("omp-ok"));
await ompBus.emit("session_stop", {{ last_assistant_message: {{ stopReason: "error", errorMessage: "boom" }} }}, ompMain("omp-err"));
await ompBus.emit("tool_approval_requested", {{ toolName: "bash" }}, ompMain("omp-perm"));
await ompBus.emit("session_shutdown", {{}}, ompMain("drain"));
await new Promise((r) => setTimeout(r, 120));

// Batch 4 (2 active): ask, propose plan
await ompBus.emit("tool_execution_start", {{ toolName: "ask" }}, ompMain("omp-ask"));
await ompBus.emit("tool_execution_end", {{ toolName: "write", isError: false, result: {{ details: {{ xdev: {{ tool: "propose" }} }} }} }}, ompMain("omp-plan"));
await ompBus.emit("session_shutdown", {{}}, ompMain("omp-ok"));
"""
                ext_env = dict(os.environ)
                ext_env["VOICE_NOTIFY_SOCK"] = sock
                ext_env["VOICE_NOTIFY_DRY_RUN"] = "1"
                ext_env["VOICE_NOTIFY_SIM_ROUTE"] = "airpods_ok"
                subprocess.check_call([bun_bin, "-e", ext_driver], env=ext_env)
                ext_rows = wait_for_log(
                    log_path,
                    lambda rs: all(
                        any(r.get("session") == sid and r.get("agent") == ag and r.get("ev") == ev and r.get("action") == "dry_run_play" for r in rs)
                        for sid, ag, ev in (
                            ("pi-ok", "pi", "stop"),
                            ("pi-err", "pi", "error"),
                            ("pi-after-abort", "pi", "stop"),
                            ("pi-ask", "pi", "needs_input"),
                            ("pi-perm", "pi", "permission_prompt"),
                            ("pi-plan", "pi", "needs_input"),
                            ("pi-plan-then-perm", "pi", "needs_input"),
                            ("pi-plan-then-perm", "pi", "permission_prompt"),
                            ("pi-nocallid", "pi", "needs_input"),
                            ("pi-nocallid", "pi", "permission_prompt"),
                            ("pi-interleaved", "pi", "stop"),
                            ("omp-ok", "omp", "stop"),
                            ("omp-err", "omp", "error"),
                            ("omp-perm", "omp", "permission_prompt"),
                            ("omp-ask", "omp", "needs_input"),
                            ("omp-plan", "omp", "needs_input"),
                        )
                    ),
                    timeout=4.0,
                    desc="Pi & OMP TypeScript extensions end-to-end delivery",
                )
                assert sorted(
                    r["ev"] for r in ext_rows if r.get("session") == "pi-plan-then-perm" and r.get("action") == "dry_run_play"
                ) == ["needs_input", "permission_prompt"]
                for suppressed_ext_sid in (
                    "pi-headless",
                    "pi-child",
                    "pi-abort-msg",
                    "pi-abort-flag",
                    "pi-headless-interleaved",
                    "omp-sub",
                    "omp-headless",
                ):
                    assert not any(r.get("session") == suppressed_ext_sid for r in ext_rows), f"Suppressed extension session leaked: {suppressed_ext_sid}"

            # 3.13 10 concurrent hooks via ThreadPoolExecutor
            def call_hook(idx: int) -> float:
                t0_h = time.perf_counter()
                out = subprocess.check_output(
                    [str(HOOK_BIN), "--agent", "agy", "--event", "stop", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", "--emit-empty-json"],
                    input=json.dumps({"conversationId": f"conc-{idx}", "rootConversationId": f"conc-{idx}", "hookEventName": "Stop", "fullyIdle": True}).encode("utf-8"),
                )
                ms = (time.perf_counter() - t0_h) * 1000.0
                assert out.decode("utf-8").strip() == "{}", f"Bad agy output: {out!r}"
                return ms

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
                lats = [f.result() for f in [ex.submit(call_hook, i) for i in range(10)]]
            assert len(lats) == 10 and max(lats) < 150.0, f"Concurrent hook latency exceeded budget: {lats}"
            # Wait for all 10 concurrent hooks to settle (either dry_run_play or overflow_dropped since maxQueueSize == 5)
            conc_rows = wait_for_log(
                log_path,
                lambda rs: sum(
                    1
                    for r in rs
                    if r.get("action") in ("dry_run_play", "overflow_dropped")
                    and str(r.get("session", "")).startswith("conc-")
                )
                == 10,
                timeout=4.0,
                desc="10 concurrent hooks settled",
            )
            conc_played = sum(
                1 for r in conc_rows if r.get("action") == "dry_run_play" and str(r.get("session", "")).startswith("conc-")
            )
            assert conc_played >= 5, f"Expected at least maxQueueSize(5) plays from 10 concurrent hooks, got {conc_played}"

            # 3.14 Deterministic full-queue priority overflow + dedup rollback on eviction & reject
            mock_tts.mode = "gated"
            mock_tts.gate_entered.clear()
            mock_tts.gate_release.clear()

            assert send_uds(sock, {"agent": "claude", "event": "stop", "project": "holder", "session": "ovf-hold", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            assert mock_tts.gate_entered.wait(timeout=2.0), "Worker did not enter gated mock_tts"

            for idx in range(5):
                r = send_uds(sock, {"agent": "claude", "event": "stop", "project": f"p{idx}", "session": f"ovf-s{idx}", "sim_route": "airpods_ok", "dry_run": True})
                assert r["status"] == "enqueued", r

            r_perm = send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": "Bash", "session": "ovf-perm", "sim_route": "airpods_ok", "dry_run": True})
            assert r_perm["status"] == "enqueued", r_perm
            wait_for_log(
                log_path,
                lambda rs: any(r.get("action") == "overflow_dropped" and r.get("session") == "ovf-s0" for r in rs),
                desc="ovf-s0 evicted by ovf-perm",
            )

            mock_tts.mode = "ok"
            mock_tts.gate_release.set()
            wait_for_log(
                log_path,
                lambda rs: any(r.get("action") == "dry_run_play" and r.get("session") == "ovf-perm" and r.get("prio") == 3 for r in rs),
                timeout=4.0,
                desc="ovf-perm survived and played",
            )
            assert not any(r.get("action") == "dry_run_play" and r.get("session") == "ovf-s0" for r in read_logs(log_path))

            r_retry_evicted = send_uds(sock, {"agent": "claude", "event": "stop", "project": "p0", "session": "ovf-s0", "sim_route": "airpods_ok", "dry_run": True})
            assert r_retry_evicted["status"] == "enqueued", f"Evicted event was dedup-swallowed: {r_retry_evicted}"
            wait_for_log(log_path, lambda rs: any(r.get("action") == "dry_run_play" and r.get("session") == "ovf-s0" for r in rs), desc="retried ovf-s0 played")

            mock_tts.mode = "gated"
            mock_tts.gate_entered.clear()
            mock_tts.gate_release.clear()
            assert send_uds(sock, {"agent": "claude", "event": "stop", "project": "holder2", "session": "ovf-hold2", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            assert mock_tts.gate_entered.wait(timeout=2.0)
            for idx in range(5):
                assert send_uds(sock, {"agent": "claude", "event": "permission_prompt", "tool": f"T{idx}", "session": f"ovf-hi{idx}", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            r_rej = send_uds(sock, {"agent": "claude", "event": "stop", "project": "lowp", "session": "ovf-low-rej", "sim_route": "airpods_ok", "dry_run": True})
            assert r_rej["status"] == "overflow_dropped", r_rej
            mock_tts.mode = "ok"
            mock_tts.gate_release.set()
            wait_for_log(log_path, lambda rs: any(r.get("action") == "dry_run_play" and r.get("session") == "ovf-hi4" for r in rs), desc="high-prio queue drained")
            r_retry_rej = send_uds(sock, {"agent": "claude", "event": "stop", "project": "lowp", "session": "ovf-low-rej", "sim_route": "airpods_ok", "dry_run": True})
            assert r_retry_rej["status"] == "enqueued", f"Rejected event poisoned dedup: {r_retry_rej}"

            # 3.15 Crashed / missing tts.sock gracefully falls back to cache
            mock_tts.close()
            assert send_uds(sock, {"agent": "claude", "event": "stop", "project": "offline", "session": "notts-1", "sim_route": "airpods_ok", "dry_run": True})["status"] == "enqueued"
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "notts-1" and r.get("action") == "dry_run_play" and r.get("source") == "cache" for r in rs),
                desc="offline tts fallback",
            )

            # 3.16 SIGPIPE resilience
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_cli:
                raw_cli.connect(sock)
                raw_cli.sendall(b'{"agent":"claude","event":"ping"}\n')
            time.sleep(0.05)
            assert send_uds(sock, {"agent": "claude", "event": "ping"})["status"] == "ok", "Daemon died after early client close!"

            # 3.17 Dynamic manifest reload when mtime changes (still enforcing F0 >= 200 Hz)
            manifest["agy:permission_prompt#0"] = {"agent": "agy", "event": "permission_prompt", "voice": "default", "text": "perm", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 360.0}
            manifest["agy:bad_reload#0"] = {"agent": "agy", "event": "bad_reload", "voice": "bad", "text": "no", "wav": str(fake_wav_0), "duration_s": 1.0, "f0_med_hz": 140.0}
            time.sleep(0.05)
            (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            ping_reloaded = send_uds(sock, {"agent": "claude", "event": "ping"})
            assert ping_reloaded["clips"] == 21 and ping_reloaded["pools"] == 19, f"Expected hot-reload to 21 clips / 19 pools, got {ping_reloaded}"

            # 3.18 Explicit --event override preserved for non-Stop agy PreToolUse
            subprocess.check_output(
                [str(HOOK_BIN), "--agent", "agy", "--event", "permission_prompt", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run", "--emit-empty-json"],
                input=json.dumps({"conversationId": "ov-1", "rootConversationId": "ov-1", "hookEventName": "PreToolUse", "toolCall": {"name": "run_command"}}).encode("utf-8"),
            )
            wait_for_log(
                log_path,
                lambda rs: any(r.get("session") == "ov-1" and r.get("agent") == "agy" and r.get("ev") == "permission_prompt" and r.get("action") == "dry_run_play" for r in rs),
                desc="agy --event override",
            )

            # 3.18b Hook payload above 256 KB (no --event) is still parsed and delivered
            subprocess.check_output(
                [str(HOOK_BIN), "--agent", "claude", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run"],
                input=json.dumps({"hook_event_name": "Stop", "session_id": "big-1", "pad": "x" * 600_000}).encode("utf-8"),
            )
            wait_for_log(log_path, lambda rs: any(r.get("session") == "big-1" and r.get("action") == "dry_run_play" for r in rs), desc="large hook payload")
            assert (os.stat(log_path).st_mode & 0o777) == 0o600, "daemon.jsonl must be 0600"

            # 3.18c Truncated >1 MB stdin fails closed even with --event stop; whitespace-only stdin still honors --event
            trunc_payload = json.dumps(
                {"hook_event_name": "Stop", "session_id": "trunc-bg", "background_tasks": [{"id": "1"}], "pad": "x" * 1_200_000}
            ).encode("utf-8")
            assert len(trunc_payload) > 1_100_000
            subprocess.run(
                [str(HOOK_BIN), "--agent", "claude", "--event", "stop", "--sock", sock, "--sim-route", "airpods_ok", "--dry-run"],
                input=trunc_payload,
                check=True,
            )
            subprocess.run(
                [str(HOOK_BIN), "--agent", "claude", "--event", "error", "--sim-route", "airpods_ok", "--dry-run"],
                input=b"\n",
                env=env_with_base,
                check=True,
            )
            ws_rows = wait_for_log(
                log_path,
                lambda rs: any(
                    r.get("agent") == "claude" and r.get("ev") == "error" and r.get("session") == "default" and r.get("action") == "dry_run_play"
                    for r in rs
                ),
                desc="whitespace-only stdin honors explicit --event",
            )
            assert not any(r.get("session") == "trunc-bg" for r in ws_rows), "Truncated >1 MB stdin leaked trunc-bg!"
            assert not any(
                r.get("agent") == "claude" and r.get("ev") == "stop" and r.get("session") == "default"
                for r in ws_rows
            ), "Truncated >1 MB stdin fell open to session='default'!"

            # 3.19 Missing notify.sock fail-safe for agy
            t0_m = time.perf_counter()
            out_miss = subprocess.check_output(
                [str(HOOK_BIN), "--agent", "agy", "--event", "stop", "--sock", missing_sock, "--emit-empty-json"],
                input=b"{}",
            )
            miss_ms = (time.perf_counter() - t0_m) * 1000.0
            assert out_miss.decode("utf-8").strip() == "{}"

            all_rows = read_logs(log_path)
            dry_plays = [r for r in all_rows if r.get("action") == "dry_run_play"]
            assert all(r["f0"] >= 200.0 for r in dry_plays)

            print("[PASS] unit & static: zero jieba/pypinyin, voices.json loader, safe eviction, codec key, orphan reconcile, atomic generations, idle unload")
            print("[PASS] real tts_worker IPC: 0600 socket, JSONL framing, flock, strict schema validation")
            print("[PASS] production daemon: sim_route disabled + forced dry_run, flock & non-socket guard")
            print(f"[PASS] daemon socket={oct(mode)}, safe clips={ping['clips']}/10 across {ping['pools']} pools, mic_state={route_out['input']['mic_state']}")
            print("[PASS] 5 blocked routes (incl. mic_unknown) skipped before TTS & playback")
            print("[PASS] static multi-variant fast-path: 4/4 pool plays, 0 consecutive repeats, 0 TTS calls")
            print("[PASS] fragmented UTF-8 JSONL, open-stdin pipe resilience, VOICE_NOTIFY_BASE_DIR, ERROR+fullyIdle=false verified")
            print("[PASS] deterministic priority overflow & dedup rollback (evicted & rejected retries succeeded)")
            print(f"[PASS] 10 concurrent agy hooks (ThreadPoolExecutor): avg={sum(lats)/len(lats):.1f}ms, max={max(lats):.1f}ms, stdout='{{}}'")
            print(f"[PASS] slow-worker hook={slow_hook_ms:.1f}ms, missing-socket hook={miss_ms:.1f}ms, dry_run_play={len(dry_plays)}, all F0 >= 200 Hz")
        finally:
            mock_tts.close()
            proc.terminate()
            proc.wait(timeout=3)


if __name__ == "__main__":
    main()
