use std::env;
use std::io::{Read, Write};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};
use windows::core::{HSTRING, PCWSTR};
use windows::Win32::Foundation::{CloseHandle, GetLastError, ERROR_PIPE_BUSY, INVALID_HANDLE_VALUE};
use windows::Win32::Networking::WinSock::{
    closesocket, connect, recv, send, setsockopt, socket, WSACleanup, WSAStartup, AF_UNIX,
    INVALID_SOCKET, SEND_RECV_FLAGS, SOCKADDR, SOCK_STREAM, SOL_SOCKET, SO_RCVTIMEO, SO_SNDTIMEO,
    WSADATA,
};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, GetFileType, ReadFile, WriteFile, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_NONE,
    FILE_TYPE_CHAR, FILE_TYPE_DISK, FILE_TYPE_PIPE, OPEN_EXISTING,
};
use windows::Win32::System::Console::{GetStdHandle, STD_INPUT_HANDLE};
use windows::Win32::System::Pipes::{PeekNamedPipe, WaitNamedPipeW};
use windows::Win32::System::Threading::ExitProcess;

const GENERIC_RW: u32 = 0x8000_0000 | 0x4000_0000;

#[repr(C)]
struct SockAddrUn {
    sun_family: u16,
    sun_path: [u8; 108],
}

fn read_stdin_peek(deadline: Instant, max_bytes: usize) -> Vec<u8> {
    unsafe {
        let Ok(h) = GetStdHandle(STD_INPUT_HANDLE) else {
            return Vec::new();
        };
        if h.is_invalid() {
            return Vec::new();
        }
        let ftype = GetFileType(h);
        if ftype == FILE_TYPE_CHAR {
            return Vec::new();
        }
        if ftype == FILE_TYPE_DISK {
            let mut out = Vec::new();
            let mut buf = [0u8; 4096];
            while out.len() < max_bytes && Instant::now() < deadline {
                let mut n = 0u32;
                let to_read = buf.len().min(max_bytes - out.len());
                if ReadFile(h, Some(&mut buf[..to_read]), Some(&mut n), None).is_err() || n == 0 {
                    break;
                }
                out.extend_from_slice(&buf[..n as usize]);
            }
            return out;
        }
        if ftype != FILE_TYPE_PIPE {
            return Vec::new();
        }

        let mut out = Vec::new();
        let mut buf = [0u8; 4096];
        while out.len() < max_bytes && Instant::now() < deadline {
            let mut avail = 0u32;
            if PeekNamedPipe(h, None, 0, None, Some(&mut avail), None).is_err() {
                // Broken pipe (EOF) or error -> stop immediately
                break;
            }
            if avail == 0 {
                let rem = deadline.saturating_duration_since(Instant::now());
                if rem.is_zero() {
                    break;
                }
                thread::sleep(rem.min(Duration::from_millis(1)));
                continue;
            }
            let to_read = (avail as usize).min(buf.len()).min(max_bytes - out.len());
            let mut n = 0u32;
            if ReadFile(h, Some(&mut buf[..to_read]), Some(&mut n), None).is_err() || n == 0 {
                break;
            }
            out.extend_from_slice(&buf[..n as usize]);
        }
        out
    }
}

fn read_stdin_thread(deadline: Instant, max_bytes: usize) -> Vec<u8> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut out = Vec::new();
        let mut stdin = std::io::stdin().lock();
        let mut buf = [0u8; 4096];
        while out.len() < max_bytes {
            match stdin.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => out.extend_from_slice(&buf[..n]),
            }
        }
        let _ = tx.send(out);
    });
    let rem = deadline.saturating_duration_since(Instant::now());
    rx.recv_timeout(rem).unwrap_or_default()
}

fn send_via_pipe(pipe_name: &str, payload: &[u8], deadline: Instant) -> bool {
    unsafe {
        let w = HSTRING::from(pipe_name);
        let h = loop {
            let res = CreateFileW(
                PCWSTR(w.as_ptr()),
                GENERIC_RW,
                FILE_SHARE_NONE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            );
            match res {
                Ok(h) if h != INVALID_HANDLE_VALUE => break h,
                _ => {
                    if GetLastError() == ERROR_PIPE_BUSY {
                        let rem_ms = deadline.saturating_duration_since(Instant::now()).as_millis() as u32;
                        if rem_ms == 0 {
                            return false;
                        }
                        let _ = WaitNamedPipeW(PCWSTR(w.as_ptr()), rem_ms.min(20));
                        continue;
                    }
                    return false;
                }
            }
        };
        let mut written = 0u32;
        let ok_w = WriteFile(h, Some(payload), Some(&mut written), None).is_ok()
            && written as usize == payload.len();
        if ok_w {
            let mut buf = [0u8; 256];
            let mut r = 0u32;
            let _ = ReadFile(h, Some(&mut buf), Some(&mut r), None);
        }
        let _ = CloseHandle(h);
        ok_w
    }
}

fn send_via_afunix(sock_path: &str, payload: &[u8], deadline: Instant) -> Option<String> {
    unsafe {
        let mut wsa = WSADATA::default();
        if WSAStartup(0x0202, &mut wsa) != 0 {
            return None;
        }
        let Ok(cli) = socket(AF_UNIX as i32, SOCK_STREAM, 0) else {
            WSACleanup();
            return None;
        };
        if cli == INVALID_SOCKET {
            WSACleanup();
            return None;
        }
        let rem_ms = deadline.saturating_duration_since(Instant::now()).as_millis().max(1) as i32;
        let tv = rem_ms.to_ne_bytes();
        let _ = setsockopt(cli, SOL_SOCKET, SO_RCVTIMEO, Some(&tv));
        let _ = setsockopt(cli, SOL_SOCKET, SO_SNDTIMEO, Some(&tv));

        let mut addr = SockAddrUn {
            sun_family: AF_UNIX,
            sun_path: [0u8; 108],
        };
        let b = sock_path.as_bytes();
        if b.len() >= addr.sun_path.len() {
            let _ = closesocket(cli);
            WSACleanup();
            return None;
        }
        addr.sun_path[..b.len()].copy_from_slice(b);
        let resp = if connect(
            cli,
            &addr as *const SockAddrUn as *const SOCKADDR,
            core::mem::size_of::<SockAddrUn>() as i32,
        ) == 0
        {
            let sent = send(cli, payload, SEND_RECV_FLAGS(0));
            if sent == payload.len() as i32 {
                let mut rbuf = [0u8; 512];
                let n = recv(cli, &mut rbuf, SEND_RECV_FLAGS(0));
                if n > 0 {
                    Some(String::from_utf8_lossy(&rbuf[..n as usize]).trim().to_string())
                } else {
                    Some(String::new())
                }
            } else {
                None
            }
        } else {
            None
        };
        let _ = closesocket(cli);
        WSACleanup();
        resp
    }
}

fn main() {
    let t0 = Instant::now();
    let total_deadline = t0 + Duration::from_millis(80);

    let args: Vec<String> = env::args().collect();
    let mut transport = "pipe".to_string();
    let mut target = String::new();
    let mut stdin_mode = "peek".to_string();
    let mut emit_empty_json = false;
    let mut force_exit_process = false;
    let mut ping_only = false;
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--transport" if i + 1 < args.len() => {
                transport = args[i + 1].clone();
                i += 1;
            }
            "--target" if i + 1 < args.len() => {
                target = args[i + 1].clone();
                i += 1;
            }
            "--stdin-mode" if i + 1 < args.len() => {
                stdin_mode = args[i + 1].clone();
                i += 1;
            }
            "--emit-empty-json" => emit_empty_json = true,
            "--exit-process" => force_exit_process = true,
            "--ping" => ping_only = true,
            _ => {}
        }
        i += 1;
    }

    if ping_only {
        if let Some(reply) = send_via_afunix(&target, b"{\"event\":\"ping\"}\n", t0 + Duration::from_secs(2)) {
            println!("{reply}");
            return;
        }
        std::process::exit(1);
    }

    let stdin_deadline = (t0 + Duration::from_millis(40)).min(total_deadline);
    let raw = match stdin_mode.as_str() {
        "thread" => read_stdin_thread(stdin_deadline, 1_048_576),
        _ => read_stdin_peek(stdin_deadline, 1_048_576),
    };
    let stdin_us = t0.elapsed().as_micros();

    let session = serde_json::from_slice::<serde_json::Value>(&raw)
        .ok()
        .and_then(|v| {
            v.get("session_id")
                .or_else(|| v.get("conversationId"))
                .and_then(|s| s.as_str())
                .map(str::to_string)
        })
        .unwrap_or_else(|| "default".to_string());

    let line = format!("{{\"agent\":\"agy\",\"event\":\"stop\",\"session\":\"{session}\"}}\n");
    let ipc_t0 = Instant::now();
    let sent = if !target.is_empty() && Instant::now() < total_deadline {
        match transport.as_str() {
            "afunix" => send_via_afunix(&target, line.as_bytes(), total_deadline).is_some(),
            _ => send_via_pipe(&target, line.as_bytes(), total_deadline),
        }
    } else {
        false
    };
    let ipc_us = ipc_t0.elapsed().as_micros();

    if emit_empty_json {
        println!("{{}}");
        let _ = std::io::stdout().flush();
    }
    let total_us = t0.elapsed().as_micros();
    eprintln!("timing stdin_us={stdin_us} ipc_us={ipc_us} total_us={total_us} sent={sent}");
    let _ = std::io::stderr().flush();

    if force_exit_process {
        unsafe { ExitProcess(0) };
    }
}
