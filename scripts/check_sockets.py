#!/usr/bin/env python3
"""Health-check notify.sock and tts.sock (socket type, owner UID, 0600 permissions, and JSONL ping)."""
from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path

from tts_worker import default_base_dir


def ping_socket(path: Path, payload: dict, timeout_sec: float = 1.0) -> dict:
    deadline = time.monotonic() + max(0.05, timeout_sec)

    def _remaining() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("ping deadline exceeded")
        return max(0.01, rem)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(_remaining())
        cli.connect(str(path))
        cli.settimeout(_remaining())
        cli.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 8192:
            cli.settimeout(_remaining())
            chunk = cli.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in buf:
                break
        if b"\n" not in buf:
            raise ValueError("incomplete_jsonl_frame")
        line = bytes(buf).split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8"))


def check_one(name: str, path: Path, payload: dict, wait_sec: float) -> bool:
    deadline = time.monotonic() + wait_sec
    expected_uid = os.getuid()
    last_err = "missing"
    while True:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            st = None
            last_err = str(exc)

        if st is not None:
            mode = st.st_mode & 0o777
            if not stat.S_ISSOCK(st.st_mode):
                last_err = f"not_a_socket(mode={oct(st.st_mode)})"
            elif st.st_uid != expected_uid:
                last_err = f"wrong_owner(uid={st.st_uid}, expected={expected_uid})"
            elif mode != 0o600:
                last_err = f"unsafe_permissions(mode={oct(mode)}, expected=0o600)"
            else:
                resp: dict | None = None
                try:
                    ping_timeout = min(1.0, max(0.2, deadline - time.monotonic())) if wait_sec > 0 else 1.0
                    resp = ping_socket(path, payload, timeout_sec=ping_timeout)
                except Exception as exc:
                    last_err = str(exc)

                if resp is not None:
                    if resp.get("status") == "ok":
                        print(f"[OK] {name} ({oct(mode)}): {json.dumps(resp, ensure_ascii=False)}")
                        if resp.get("synth_ready") is False:
                            raw_probs = resp.get("synth_problems")
                            probs = [str(x) for x in raw_probs] if isinstance(raw_probs, list) and raw_probs else ["unknown"]
                            # Static clips still play without runtime TTS, so warn instead of failing.
                            print(f"[WARN] {name}: runtime synthesis unavailable: {', '.join(probs)}", file=sys.stderr)
                        return True
                    last_err = f"bad_status:{resp}"

        if time.monotonic() >= deadline:
            print(f"[FAIL] {name} ({path}): {last_err}", file=sys.stderr)
            return False
        time.sleep(0.15)


def main() -> None:
    p = argparse.ArgumentParser(description="Verify socket ownership/0600 permissions and ping voice-notifyd & tts_worker")
    p.add_argument("--base-dir", type=Path, default=None)
    p.add_argument("--wait", type=float, default=0.0, help="Seconds to wait for sockets to become ready")
    p.add_argument("--no-tts", action="store_true", help="Skip tts.sock (runtime TTS disabled)")
    args = p.parse_args()

    base_dir = args.base_dir or default_base_dir()
    ok_notify = check_one("notify", base_dir / "notify.sock", {"agent": "claude", "event": "ping"}, args.wait)
    if args.no_tts:
        tts_path = base_dir / "tts.sock"
        if os.path.lexists(tts_path):
            print(f"[WARN] tts: --no-tts is active but stale path exists on disk: {tts_path}", file=sys.stderr)
        ok_tts = True
    else:
        ok_tts = check_one("tts", base_dir / "tts.sock", {"op": "ping"}, args.wait)
    sys.exit(0 if (ok_notify and ok_tts) else 1)


if __name__ == "__main__":
    main()
