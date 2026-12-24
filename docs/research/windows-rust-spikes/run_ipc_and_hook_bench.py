"""Run Spike 3 (IPC interop & security) and Spike 4 (Hook 80ms latency & stdin bench)."""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN_DIR = ROOT / "target" / "release"
IPC_BIN = BIN_DIR / "ipc-probe.exe"
HOOK_BIN = BIN_DIR / "hook-spike.exe"

TIMING_RE = re.compile(r"stdin_us=(\d+) ipc_us=(\d+) total_us=(\d+) sent=(true|false)")


def wait_ready(proc: subprocess.Popen, timeout: float = 5.0) -> str:
    line_box: list[str] = []

    def reader() -> None:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        line_box.append(line.decode("utf-8", errors="replace").strip())

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if not line_box or not line_box[0].startswith("READY "):
        err = ""
        if proc.stderr is not None and proc.poll() is not None:
            err = proc.stderr.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Server failed to become ready: line={line_box!r} err={err!r}")
    return line_box[0]


def py_send_pipe(pipe_name: str, raw: bytes) -> bytes:
    with open(pipe_name, "r+b", buffering=0) as f:
        f.write(raw)
        buf = bytearray()
        while True:
            chunk = f.read(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        return bytes(buf)


def py_send_afunix(sock_path: str, raw: bytes, chunk_size: int | None = None, delay: float = 0.0) -> bytes:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Python socket.AF_UNIX is NOT available on this Windows build")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(2.0)
        cli.connect(sock_path)
        if chunk_size is None:
            cli.sendall(raw)
        else:
            for i in range(0, len(raw), chunk_size):
                cli.sendall(raw[i : i + chunk_size])
                if delay > 0:
                    time.sleep(delay)
        if not raw.endswith(b"\n"):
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


def node_probe(target: str, is_afunix: bool) -> dict:
    script = f"""
const fs = require('node:fs');
const net = require('node:net');
const target = {json.dumps(target)};
const isAfUnix = {json.dumps(is_afunix)};
const res = {{ getuid_type: typeof process.getuid }};
if (isAfUnix) {{
  try {{
    const st = fs.lstatSync(target);
    res.lstat_ok = true;
    res.isSocket = st.isSocket();
    res.isFile = st.isFile();
    res.isSymbolicLink = st.isSymbolicLink();
    res.mode_oct = (st.mode & 0o777).toString(8);
  }} catch (e) {{
    res.lstat_ok = false;
    res.lstat_err = String(e);
  }}
}}
const sock = net.createConnection({{ path: target }});
const timer = setTimeout(() => {{
  res.connect_ok = false;
  res.err = 'timeout';
  sock.destroy();
  console.log(JSON.stringify(res));
  process.exit(0);
}}, 1000);
sock.once('error', (e) => {{
  clearTimeout(timer);
  res.connect_ok = false;
  res.err = String(e);
  console.log(JSON.stringify(res));
}});
sock.once('connect', () => {{
  res.connect_ok = true;
  sock.write(JSON.stringify({{ agent: 'pi', event: 'stop', session: 'node-test' }}) + '\\n');
}});
let buf = '';
sock.on('data', (chunk) => {{
  buf += chunk.toString('utf8');
  if (buf.includes('\\n')) {{
    clearTimeout(timer);
    res.reply = buf.trim();
    sock.destroy();
    console.log(JSON.stringify(res));
  }}
}});
"""
    out = subprocess.check_output(["node", "-e", script], timeout=5.0).decode("utf-8").strip()
    return json.loads(out)


def node_ping(target: str) -> dict:
    script = f"""
const net = require('node:net');
const sock = net.createConnection({{ path: {json.dumps(target)} }});
let buf = '';
sock.once('connect', () => sock.write(JSON.stringify({{ event: 'ping' }}) + '\\n'));
sock.on('data', (c) => {{
  buf += c.toString('utf8');
  if (buf.includes('\\n')) {{
    sock.destroy();
    console.log(buf.trim());
  }}
}});
"""
    out = subprocess.check_output(["node", "-e", script], timeout=5.0).decode("utf-8").strip()
    return json.loads(out)


def stats_ms(vals: list[float]) -> dict:
    s = sorted(vals)
    n = len(s)
    return {
        "n": n,
        "min_ms": round(s[0], 2),
        "p50_ms": round(s[n // 2], 2),
        "p95_ms": round(s[min(n - 1, int(n * 0.95))], 2),
        "max_ms": round(s[-1], 2),
        "mean_ms": round(statistics.mean(s), 2),
    }


def run_ipc_tests(td: Path) -> dict:
    pid = os.getpid()
    pipe_name = rf"\\.\pipe\vn-spike-{pid}"
    sock_path = str(td / "vn-spike.sock")

    report: dict = {"pipe_name": pipe_name, "sock_path": sock_path}

    # 1. AF_UNIX regular-file refusal check
    Path(sock_path).write_text("NOT_A_SOCKET", encoding="utf-8")
    refuse = subprocess.run(
        [str(IPC_BIN), "--mode", "afunix", "--target", sock_path],
        capture_output=True,
        text=True,
        timeout=3.0,
    )
    report["afunix_refuses_regular_file"] = {
        "exit_code": refuse.returncode,
        "file_preserved": Path(sock_path).read_text("utf-8") == "NOT_A_SOCKET",
        "stderr": refuse.stderr.strip(),
    }
    Path(sock_path).unlink()

    # 2. Start both servers
    pipe_srv = subprocess.Popen(
        [str(IPC_BIN), "--mode", "pipe", "--target", pipe_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    afunix_srv = subprocess.Popen(
        [str(IPC_BIN), "--mode", "afunix", "--target", sock_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        report["pipe_ready"] = wait_ready(pipe_srv)
        report["afunix_ready"] = wait_ready(afunix_srv)

        # 3. Single-instance lock via FILE_FLAG_FIRST_PIPE_INSTANCE
        dup_pipe = subprocess.run(
            [str(IPC_BIN), "--mode", "pipe", "--target", pipe_name],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        report["pipe_first_instance_blocks_duplicate"] = {
            "exit_code": dup_pipe.returncode,
            "stderr": dup_pipe.stderr.strip(),
        }

        # 4. ACL inspection
        icacls_sock = subprocess.run(["icacls", sock_path], capture_output=True, text=True, timeout=3.0)
        report["afunix_icacls"] = icacls_sock.stdout.strip()
        ps_pipe_acl = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-Acl -Path '{pipe_name}').Sddl",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        report["pipe_sddl_check"] = {
            "rc": ps_pipe_acl.returncode,
            "stdout": ps_pipe_acl.stdout.strip(),
            "stderr": ps_pipe_acl.stderr.strip(),
        }

        # 5. Python interop (Named Pipe + AF_UNIX)
        try:
            py_pipe_resp = py_send_pipe(pipe_name, b'{"event":"ping"}\n').decode("utf-8").strip()
            py_pipe_oversize = py_send_pipe(pipe_name, b'{"event":"ping","p":"' + b"x" * 20000 + b'"}\n').decode("utf-8").strip()
            report["python_pipe"] = {"ok": True, "ping": py_pipe_resp, "oversize": py_pipe_oversize}
        except Exception as exc:
            report["python_pipe"] = {"ok": False, "error": str(exc)}

        try:
            py_unix_has_attr = hasattr(socket, "AF_UNIX")
            py_unix_ping = py_send_afunix(sock_path, b'{"event":"ping"}\n').decode("utf-8").strip()
            py_unix_frag = py_send_afunix(sock_path, b'{"agent":"claude","event":"stop","session":"frag"}\n', chunk_size=5, delay=0.002).decode("utf-8").strip()
            py_unix_inc = py_send_afunix(sock_path, b'{"event":"ping"}').decode("utf-8").strip()
            py_unix_big = py_send_afunix(sock_path, b'{"event":"ping","p":"' + b"x" * 20000 + b'"}\n').decode("utf-8").strip()
            report["python_afunix"] = {
                "has_AF_UNIX": py_unix_has_attr,
                "ok": True,
                "ping": py_unix_ping,
                "frag": py_unix_frag,
                "incomplete": py_unix_inc,
                "oversize": py_unix_big,
            }
        except Exception as exc:
            report["python_afunix"] = {"has_AF_UNIX": hasattr(socket, "AF_UNIX"), "ok": False, "error": str(exc)}

        # 6. Node.js interop (Named Pipe + AF_UNIX + lstatSync().isSocket()!)
        report["node_pipe"] = node_probe(pipe_name, is_afunix=False)
        report["node_afunix"] = node_probe(sock_path, is_afunix=True)

    finally:
        # 7. Hard kill recovery test
        pipe_srv.kill()
        pipe_srv.wait(timeout=3.0)
        afunix_srv.kill()
        afunix_srv.wait(timeout=3.0)

    time.sleep(0.05)
    report["after_hard_kill"] = {
        "afunix_stale_file_remains": Path(sock_path).exists(),
    }

    # Restart both after hard kill to verify recovery
    pipe_srv2 = subprocess.Popen([str(IPC_BIN), "--mode", "pipe", "--target", pipe_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    afunix_srv2 = subprocess.Popen([str(IPC_BIN), "--mode", "afunix", "--target", sock_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        r_p = wait_ready(pipe_srv2)
        r_u = wait_ready(afunix_srv2)
        report["after_hard_kill"]["pipe_rebind_ok"] = r_p.startswith("READY")
        report["after_hard_kill"]["afunix_rebind_ok"] = r_u.startswith("READY")
    finally:
        pipe_srv2.kill()
        pipe_srv2.wait(timeout=3.0)
        afunix_srv2.kill()
        afunix_srv2.wait(timeout=3.0)

    return report


def run_hook_once(transport: str, target: str, stdin_mode: str, payload: bytes, extra_args: list[str] = []) -> dict:
    t0 = time.perf_counter()
    p = subprocess.run(
        [
            str(HOOK_BIN),
            "--transport",
            transport,
            "--target",
            target,
            "--stdin-mode",
            stdin_mode,
            "--emit-empty-json",
            *extra_args,
        ],
        input=payload,
        capture_output=True,
        timeout=2.0,
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    stderr = p.stderr.decode("utf-8", errors="replace").strip()
    m = TIMING_RE.search(stderr)
    return {
        "rc": p.returncode,
        "stdout": p.stdout.decode("utf-8", errors="replace").strip(),
        "wall_ms": wall_ms,
        "stdin_ms": int(m.group(1)) / 1000.0 if m else -1.0,
        "ipc_ms": int(m.group(2)) / 1000.0 if m else -1.0,
        "in_proc_ms": int(m.group(3)) / 1000.0 if m else -1.0,
        "sent": (m.group(4) == "true") if m else False,
    }


def run_hook_hanging_stdin(transport: str, target: str, stdin_mode: str, extra_args: list[str] = []) -> dict:
    r_fd, w_fd = os.pipe()
    try:
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [
                str(HOOK_BIN),
                "--transport",
                transport,
                "--target",
                target,
                "--stdin-mode",
                stdin_mode,
                "--emit-empty-json",
                *extra_args,
            ],
            stdin=r_fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        os.close(r_fd)
        r_fd = -1
        try:
            out, err = proc.communicate(timeout=0.5)
            wall_ms = (time.perf_counter() - t0) * 1000.0
            stderr = err.decode("utf-8", errors="replace").strip()
            m = TIMING_RE.search(stderr)
            return {
                "timed_out": False,
                "rc": proc.returncode,
                "stdout": out.decode("utf-8", errors="replace").strip(),
                "wall_ms": wall_ms,
                "in_proc_ms": int(m.group(3)) / 1000.0 if m else -1.0,
                "sent": (m.group(4) == "true") if m else False,
            }
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return {"timed_out": True, "wall_ms": 500.0}
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        os.close(w_fd)


def run_hook_benchmarks(td: Path) -> dict:
    pid = os.getpid()
    pipe_name = rf"\\.\pipe\vn-bench-{pid}"
    sock_path = str(td / "vn-bench.sock")
    payload = json.dumps({"conversationId": "bench-s1", "rootConversationId": "bench-s1", "hookEventName": "Stop", "fullyIdle": True}).encode("utf-8")

    pipe_srv = subprocess.Popen([str(IPC_BIN), "--mode", "pipe", "--target", pipe_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    afunix_srv = subprocess.Popen([str(IPC_BIN), "--mode", "afunix", "--target", sock_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_ready(pipe_srv)
        wait_ready(afunix_srv)

        # First ever run (cold)
        cold = run_hook_once("pipe", pipe_name, "peek", payload)

        # 20 interleaved warm runs across (pipe+peek, pipe+thread, afunix+peek)
        rounds = 20
        pipe_peek_runs, pipe_thread_runs, afunix_peek_runs = [], [], []
        for _ in range(rounds):
            pipe_peek_runs.append(run_hook_once("pipe", pipe_name, "peek", payload))
            pipe_thread_runs.append(run_hook_once("pipe", pipe_name, "thread", payload))
            afunix_peek_runs.append(run_hook_once("afunix", sock_path, "peek", payload))

        # Check server counts (Did it even happen?)
        pipe_count_after_warm = json.loads(py_send_pipe(pipe_name, b'{"event":"ping"}\n'))["count"]
        afunix_ping_out = subprocess.check_output([str(HOOK_BIN), "--transport", "afunix", "--target", sock_path, "--ping"], timeout=3.0).decode("utf-8").strip()
        afunix_count_after_warm = json.loads(afunix_ping_out)["count"]

        # Unclosed hanging stdin pipe test: 10 interleaved runs of peek vs thread vs thread+ExitProcess
        hang_rounds = 10
        hang_peek, hang_thread_normal, hang_thread_exitproc = [], [], []
        for _ in range(hang_rounds):
            hang_peek.append(run_hook_hanging_stdin("pipe", pipe_name, "peek"))
            hang_thread_normal.append(run_hook_hanging_stdin("pipe", pipe_name, "thread"))
            hang_thread_exitproc.append(run_hook_hanging_stdin("pipe", pipe_name, "thread", ["--exit-process"]))

        # 10 concurrent hooks
        count_before_conc = json.loads(py_send_pipe(pipe_name, b'{"event":"ping"}\n'))["count"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            futs = [ex.submit(run_hook_once, "pipe", pipe_name, "peek", payload) for _ in range(10)]
            conc_runs = [f.result() for f in futs]
        count_after_conc = json.loads(py_send_pipe(pipe_name, b'{"event":"ping"}\n'))["count"]

        def summarize(runs: list[dict]) -> dict:
            ok_runs = [r for r in runs if r["rc"] == 0 and r["stdout"] == "{}" and r["sent"]]
            spawn_overhead = [r["wall_ms"] - r["in_proc_ms"] for r in ok_runs if r["in_proc_ms"] >= 0]
            return {
                "total": len(runs),
                "ok_count": len(ok_runs),
                "wall": stats_ms([r["wall_ms"] for r in runs]),
                "in_proc": stats_ms([r["in_proc_ms"] for r in ok_runs]) if ok_runs else {},
                "stdin": stats_ms([r["stdin_ms"] for r in ok_runs]) if ok_runs else {},
                "ipc": stats_ms([r["ipc_ms"] for r in ok_runs]) if ok_runs else {},
                "spawn_plus_teardown": stats_ms(spawn_overhead) if spawn_overhead else {},
            }

        def summarize_hang(runs: list[dict]) -> dict:
            timeouts = sum(1 for r in runs if r.get("timed_out"))
            ok = [r for r in runs if not r.get("timed_out") and r.get("rc") == 0 and r.get("stdout") == "{}"]
            return {
                "total": len(runs),
                "timeouts": timeouts,
                "ok_count": len(ok),
                "sent_count": sum(1 for r in ok if r.get("sent")),
                "wall": stats_ms([r["wall_ms"] for r in ok]) if ok else {},
            }

        return {
            "binary_sizes_kb": {
                "hook_spike_exe": round(HOOK_BIN.stat().st_size / 1024, 1),
                "ipc_probe_exe": round(IPC_BIN.stat().st_size / 1024, 1),
            },
            "cold_first_run": cold,
            "warm_20_interleaved": {
                "pipe_peek": summarize(pipe_peek_runs),
                "pipe_thread": summarize(pipe_thread_runs),
                "afunix_peek": summarize(afunix_peek_runs),
                "server_counts": {
                    "pipe_received": pipe_count_after_warm,
                    "pipe_expected": 1 + rounds * 2,
                    "afunix_received": afunix_count_after_warm,
                    "afunix_expected": rounds,
                },
            },
            "hanging_stdin_10_interleaved": {
                "peek": summarize_hang(hang_peek),
                "thread_normal_return": summarize_hang(hang_thread_normal),
                "thread_exit_process": summarize_hang(hang_thread_exitproc),
            },
            "concurrent_10_hooks_pipe_peek": {
                "summary": summarize(conc_runs),
                "server_delta": count_after_conc - count_before_conc,
                "expected_delta": 10,
            },
        }
    finally:
        pipe_srv.kill()
        pipe_srv.wait(timeout=3.0)
        afunix_srv.kill()
        afunix_srv.wait(timeout=3.0)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="vn-win-spike-") as td:
        td_path = Path(td)
        out = {
            "spike_3_ipc": run_ipc_tests(td_path),
            "spike_4_hook": run_hook_benchmarks(td_path),
        }
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
