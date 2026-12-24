#!/usr/bin/env python3
"""Health-check notify.sock and tts.sock (permissions + JSONL ping)."""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

from tts_worker import default_base_dir


def ping_socket(path: Path, payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(1.0)
        cli.connect(str(path))
        cli.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 8192:
            chunk = cli.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        return json.loads(buf.decode("utf-8"))


def check_one(name: str, path: Path, payload: dict, wait_sec: float) -> bool:
    deadline = time.monotonic() + wait_sec
    last_err = "missing"
    while True:
        if path.exists():
            try:
                mode = os.stat(path).st_mode & 0o777
                resp = ping_socket(path, payload)
                if resp.get("status") == "ok":
                    print(f"[OK] {name} ({oct(mode)}): {json.dumps(resp, ensure_ascii=False)}")
                    return True
                last_err = f"bad_status:{resp}"
            except Exception as exc:
                last_err = str(exc)
        if time.monotonic() >= deadline:
            print(f"[FAIL] {name} ({path}): {last_err}", file=sys.stderr)
            return False
        time.sleep(0.15)


def main() -> None:
    p = argparse.ArgumentParser(description="Ping voice-notifyd and tts_worker UDS sockets")
    p.add_argument("--base-dir", type=Path, default=None)
    p.add_argument("--wait", type=float, default=0.0, help="Seconds to wait for sockets to become ready")
    args = p.parse_args()

    base_dir = args.base_dir or default_base_dir()
    ok_notify = check_one("notify", base_dir / "notify.sock", {"agent": "claude", "event": "ping"}, args.wait)
    ok_tts = check_one("tts", base_dir / "tts.sock", {"op": "ping"}, args.wait)
    sys.exit(0 if (ok_notify and ok_tts) else 1)


if __name__ == "__main__":
    main()
