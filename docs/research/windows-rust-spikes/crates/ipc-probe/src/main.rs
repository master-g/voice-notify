use std::env;
use std::io::Write;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use windows::core::{HSTRING, PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, ERROR_BROKEN_PIPE, ERROR_PIPE_CONNECTED, HANDLE, HLOCAL,
    INVALID_HANDLE_VALUE,
};
use windows::Win32::Networking::WinSock::{
    accept, bind, closesocket, listen, recv, send, setsockopt, socket, WSACleanup, WSAStartup,
    AF_UNIX, INVALID_SOCKET, SOCKADDR, SOCK_STREAM, SOL_SOCKET, SO_RCVTIMEO, SO_SNDTIMEO, WSADATA,
};
use windows::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW,
    SetNamedSecurityInfoW, SDDL_REVISION_1, SE_FILE_OBJECT,
};
use windows::Win32::Security::{
    GetSecurityDescriptorDacl, GetTokenInformation, TokenUser, ACL, DACL_SECURITY_INFORMATION,
    PSECURITY_DESCRIPTOR, PROTECTED_DACL_SECURITY_INFORMATION, SECURITY_ATTRIBUTES, TOKEN_QUERY,
    TOKEN_USER,
};
use windows::Win32::Storage::FileSystem::{
    FlushFileBuffers, GetFileAttributesExW, ReadFile, WriteFile, FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_FLAG_FIRST_PIPE_INSTANCE, GetFileExInfoStandard, PIPE_ACCESS_DUPLEX,
    WIN32_FILE_ATTRIBUTE_DATA,
};
use windows::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
    PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};

const MAX_REQ_BYTES: usize = 16_384;

#[repr(C)]
struct SockAddrUn {
    sun_family: u16,
    sun_path: [u8; 108],
}

fn current_user_sid_string() -> Result<String, String> {
    unsafe {
        let mut token = HANDLE::default();
        OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token)
            .map_err(|e| format!("OpenProcessToken: {e}"))?;
        let mut len = 0u32;
        let _ = GetTokenInformation(token, TokenUser, None, 0, &mut len);
        let mut buf = vec![0u8; len as usize];
        GetTokenInformation(
            token,
            TokenUser,
            Some(buf.as_mut_ptr() as *mut _),
            len,
            &mut len,
        )
        .map_err(|e| {
            let _ = CloseHandle(token);
            format!("GetTokenInformation: {e}")
        })?;
        let user = &*(buf.as_ptr() as *const TOKEN_USER);
        let mut sid_pwstr = PWSTR::null();
        ConvertSidToStringSidW(user.User.Sid, &mut sid_pwstr).map_err(|e| {
            let _ = CloseHandle(token);
            format!("ConvertSidToStringSidW: {e}")
        })?;
        let sid = sid_pwstr.to_string().unwrap_or_default();
        let _ = LocalFree(Some(HLOCAL(sid_pwstr.0 as *mut _)));
        let _ = CloseHandle(token);
        Ok(sid)
    }
}

fn make_owner_only_sd(sid: &str) -> Result<PSECURITY_DESCRIPTOR, String> {
    unsafe {
        let sddl = HSTRING::from(format!("D:P(A;;GA;;;{sid})"));
        let mut sd = PSECURITY_DESCRIPTOR::default();
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            PCWSTR(sddl.as_ptr()),
            SDDL_REVISION_1,
            &mut sd,
            None,
        )
        .map_err(|e| format!("ConvertStringSecurityDescriptorToSecurityDescriptorW: {e}"))?;
        Ok(sd)
    }
}

fn handle_line(raw: &str, counter: &AtomicU64) -> String {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw.trim()) else {
        return "{\"status\":\"bad_json\"}\n".to_string();
    };
    let ev = val
        .get("event")
        .or_else(|| val.get("op"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if ev == "ping" {
        let n = counter.load(Ordering::Relaxed);
        return format!("{{\"status\":\"ok\",\"count\":{n}}}\n");
    }
    let n = counter.fetch_add(1, Ordering::Relaxed) + 1;
    format!("{{\"status\":\"enqueued\",\"count\":{n}}}\n")
}

fn create_pipe_instance(name: &HSTRING, sd: PSECURITY_DESCRIPTOR, first: bool) -> Result<HANDLE, String> {
    unsafe {
        let mut sa = SECURITY_ATTRIBUTES {
            nLength: core::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: false.into(),
        };
        let open_mode = if first {
            PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE
        } else {
            PIPE_ACCESS_DUPLEX
        };
        let h = CreateNamedPipeW(
            PCWSTR(name.as_ptr()),
            open_mode,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            255,
            16_384,
            16_384,
            0,
            Some(&mut sa as *mut _ as *const _),
        );
        if h == INVALID_HANDLE_VALUE {
            return Err(format!("CreateNamedPipeW failed: {:?}", GetLastError()));
        }
        Ok(h)
    }
}

fn serve_pipe_client(handle_raw: usize, counter: Arc<AtomicU64>) {
    let h = HANDLE(handle_raw as *mut _);
    unsafe {
        let mut data = Vec::with_capacity(512);
        let mut chunk = [0u8; 4096];
        let mut resp = None;
        loop {
            let mut read_n = 0u32;
            let ok = ReadFile(h, Some(&mut chunk), Some(&mut read_n), None).is_ok();
            if !ok {
                let err = GetLastError();
                if err == ERROR_BROKEN_PIPE {
                    resp = Some("{\"status\":\"incomplete_frame\"}\n".to_string());
                } else {
                    resp = Some("{\"status\":\"io_error\"}\n".to_string());
                }
                break;
            }
            if read_n == 0 {
                resp = Some("{\"status\":\"incomplete_frame\"}\n".to_string());
                break;
            }
            let slice = &chunk[..read_n as usize];
            if let Some(pos) = slice.iter().position(|&b| b == b'\n') {
                data.extend_from_slice(&slice[..pos]);
                if data.len() > MAX_REQ_BYTES {
                    resp = Some("{\"status\":\"frame_too_large\"}\n".to_string());
                } else if let Ok(s) = std::str::from_utf8(&data) {
                    resp = Some(handle_line(s, &counter));
                } else {
                    resp = Some("{\"status\":\"bad_frame\"}\n".to_string());
                }
                break;
            }
            data.extend_from_slice(slice);
            if data.len() > MAX_REQ_BYTES {
                resp = Some("{\"status\":\"frame_too_large\"}\n".to_string());
                break;
            }
        }
        if let Some(r) = resp {
            let mut written = 0u32;
            let _ = WriteFile(h, Some(r.as_bytes()), Some(&mut written), None);
            let _ = FlushFileBuffers(h);
        }
        let _ = DisconnectNamedPipe(h);
        let _ = CloseHandle(h);
    }
}

fn run_pipe_server(pipe_name: &str) -> Result<(), String> {
    let sid = current_user_sid_string()?;
    let sd = make_owner_only_sd(&sid)?;
    let wname = HSTRING::from(pipe_name);
    let counter = Arc::new(AtomicU64::new(0));

    // Acquire first pipe instance with FILE_FLAG_FIRST_PIPE_INSTANCE -> enforces single-instance lock!
    let mut current = create_pipe_instance(&wname, sd, true)?;
    println!("READY pipe {pipe_name} sid={sid}");
    let _ = std::io::stdout().flush();

    loop {
        let connected = unsafe {
            match ConnectNamedPipe(current, None) {
                Ok(()) => true,
                Err(_) => GetLastError() == ERROR_PIPE_CONNECTED,
            }
        };
        if !connected {
            unsafe {
                let _ = CloseHandle(current);
            }
            current = create_pipe_instance(&wname, sd, false)?;
            continue;
        }
        // Immediately create next listening instance to minimize accept gap under concurrent clients
        let next = create_pipe_instance(&wname, sd, false)?;
        let h_raw = current.0 as usize;
        let c = counter.clone();
        thread::spawn(move || serve_pipe_client(h_raw, c));
        current = next;
    }
}

fn is_af_unix_reparse(path: &str) -> Result<bool, String> {
    unsafe {
        let w = HSTRING::from(path);
        let mut data = WIN32_FILE_ATTRIBUTE_DATA::default();
        if GetFileAttributesExW(PCWSTR(w.as_ptr()), GetFileExInfoStandard, &mut data as *mut _ as *mut _).is_err() {
            return Ok(false);
        }
        Ok((data.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT.0) != 0)
    }
}

fn apply_owner_only_file_dacl(path: &str, sd: PSECURITY_DESCRIPTOR) -> Result<(), String> {
    unsafe {
        let mut present = windows::core::BOOL(0);
        let mut dacl: *mut ACL = core::ptr::null_mut();
        let mut defaulted = windows::core::BOOL(0);
        GetSecurityDescriptorDacl(sd, &mut present, &mut dacl, &mut defaulted)
            .map_err(|e| format!("GetSecurityDescriptorDacl: {e}"))?;
        let mut wpath: Vec<u16> = path.encode_utf16().chain(Some(0)).collect();
        let rc = SetNamedSecurityInfoW(
            PCWSTR(wpath.as_mut_ptr()),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            Some(dacl),
            None,
        );
        if rc != windows::Win32::Foundation::ERROR_SUCCESS {
            return Err(format!("SetNamedSecurityInfoW: {rc:?}"));
        }
        Ok(())
    }
}

fn run_afunix_server(sock_path: &str) -> Result<(), String> {
    let sid = current_user_sid_string()?;
    let sd = make_owner_only_sd(&sid)?;

    if Path::new(sock_path).exists() {
        if !is_af_unix_reparse(sock_path)? {
            return Err(format!("Refusing to unlink non-socket regular file: {sock_path}"));
        }
        let _ = std::fs::remove_file(sock_path);
    }

    unsafe {
        let mut wsa = WSADATA::default();
        if WSAStartup(0x0202, &mut wsa) != 0 {
            return Err("WSAStartup failed".to_string());
        }
        let srv = socket(AF_UNIX as i32, SOCK_STREAM, 0)
            .map_err(|e| format!("socket(AF_UNIX): {e}"))?;
        if srv == INVALID_SOCKET {
            return Err("INVALID_SOCKET".to_string());
        }
        let mut addr = SockAddrUn {
            sun_family: AF_UNIX,
            sun_path: [0u8; 108],
        };
        let bytes = sock_path.as_bytes();
        if bytes.len() >= addr.sun_path.len() {
            let _ = closesocket(srv);
            return Err("AF_UNIX path too long".to_string());
        }
        addr.sun_path[..bytes.len()].copy_from_slice(bytes);
        let rc = bind(
            srv,
            &addr as *const SockAddrUn as *const SOCKADDR,
            core::mem::size_of::<SockAddrUn>() as i32,
        );
        if rc != 0 {
            let _ = closesocket(srv);
            return Err(format!("bind(AF_UNIX) failed: {rc}"));
        }
        apply_owner_only_file_dacl(sock_path, sd)?;
        if listen(srv, 32) != 0 {
            let _ = closesocket(srv);
            return Err("listen failed".to_string());
        }

        let counter = Arc::new(AtomicU64::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        println!("READY afunix {sock_path} sid={sid}");
        let _ = std::io::stdout().flush();

        while !stop.load(Ordering::Relaxed) {
            let cli = match accept(srv, None, None) {
                Ok(s) if s != INVALID_SOCKET => s,
                _ => continue,
            };
            let c = counter.clone();
            thread::spawn(move || {
                let tv: i32 = 500;
                let tv_bytes = tv.to_ne_bytes();
                let _ = setsockopt(cli, SOL_SOCKET, SO_RCVTIMEO, Some(&tv_bytes));
                let _ = setsockopt(cli, SOL_SOCKET, SO_SNDTIMEO, Some(&tv_bytes));

                let mut data = Vec::with_capacity(512);
                let mut chunk = [0u8; 4096];
                let resp;
                loop {
                    let n = recv(cli, &mut chunk, windows::Win32::Networking::WinSock::SEND_RECV_FLAGS(0));
                    if n <= 0 {
                        resp = "{\"status\":\"incomplete_frame\"}\n".to_string();
                        break;
                    }
                    let slice = &chunk[..n as usize];
                    if let Some(pos) = slice.iter().position(|&b| b == b'\n') {
                        data.extend_from_slice(&slice[..pos]);
                        if data.len() > MAX_REQ_BYTES {
                            resp = "{\"status\":\"frame_too_large\"}\n".to_string();
                        } else if let Ok(s) = std::str::from_utf8(&data) {
                            resp = handle_line(s, &c);
                        } else {
                            resp = "{\"status\":\"bad_frame\"}\n".to_string();
                        }
                        break;
                    }
                    data.extend_from_slice(slice);
                    if data.len() > MAX_REQ_BYTES {
                        resp = "{\"status\":\"frame_too_large\"}\n".to_string();
                        break;
                    }
                }
                let _ = send(cli, resp.as_bytes(), windows::Win32::Networking::WinSock::SEND_RECV_FLAGS(0));
                let _ = closesocket(cli);
            });
        }
        let _ = closesocket(srv);
        WSACleanup();
    }
    Ok(())
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let mut mode = String::new();
    let mut target = String::new();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--mode" if i + 1 < args.len() => {
                mode = args[i + 1].clone();
                i += 1;
            }
            "--target" if i + 1 < args.len() => {
                target = args[i + 1].clone();
                i += 1;
            }
            _ => {}
        }
        i += 1;
    }

    let res = match mode.as_str() {
        "pipe" => run_pipe_server(&target),
        "afunix" => run_afunix_server(&target),
        _ => Err("Usage: ipc-probe --mode pipe|afunix --target <addr>".to_string()),
    };
    if let Err(e) = res {
        eprintln!("ipc-probe error: {e}");
        std::process::exit(1);
    }
}
