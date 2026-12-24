use serde::Serialize;
use std::ffi::OsString;
use std::os::windows::ffi::OsStringExt;
use std::time::Instant;
use windows::core::{Interface, HSTRING, PCWSTR};
use windows::Win32::Devices::FunctionDiscovery::{
    PKEY_DeviceInterface_FriendlyName, PKEY_Device_FriendlyName,
};
use windows::Win32::Devices::Properties::{
    DEVPKEY_Device_EnumeratorName, DEVPKEY_Device_InstanceId,
};
use windows::Win32::Foundation::{ERROR_SUCCESS, PROPERTYKEY};
use windows::Win32::Media::Audio::{
    eCapture, eCommunications, eConsole, eRender, AudioSessionStateActive,
    AudioSessionStateExpired, AudioSessionStateInactive, EndpointFormFactor,
    IAudioSessionControl2, IAudioSessionManager2, IConnector, IDeviceTopology,
    IMMDevice, IMMDeviceEnumerator, IPart, MMDeviceEnumerator,
    PKEY_AudioEndpoint_FormFactor, DEVICE_STATE, DEVICE_STATE_ACTIVE, DEVICE_STATE_DISABLED,
    DEVICE_STATE_UNPLUGGED,
};
use windows::Win32::Media::KernelStreaming::{IKsJackDescription, KSJACK_DESCRIPTION};
use windows::Win32::System::Com::StructuredStorage::PropVariantToStringAlloc;
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
    COINIT_MULTITHREADED, STGM_READ,
};
use windows::Win32::System::Registry::{
    RegCloseKey, RegEnumKeyExW, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER,
    KEY_READ, REG_QWORD, REG_VALUE_TYPE,
};

#[derive(Serialize, Debug)]
struct JackInfo {
    connection_type: u32,
    geo_location: u32,
    gen_location: u32,
    port_connection: u32,
    is_connected: bool,
}

#[derive(Serialize, Debug)]
struct EndpointSnapshot {
    id: String,
    flow: String,
    is_default_console: bool,
    is_default_comms: bool,
    friendly_name: String,
    interface_name: String,
    form_factor_raw: Option<u32>,
    form_factor_name: String,
    enumerator_name: String,
    instance_id: String,
    jacks: Vec<JackInfo>,
    jacks_error: Option<String>,
}

#[derive(Serialize, Debug)]
struct ActiveCaptureSession {
    endpoint_id: String,
    endpoint_name: String,
    is_default_console: bool,
    is_default_comms: bool,
    pid: u32,
    display_name: String,
    session_id: String,
    is_system_sounds: bool,
    state: String,
}

#[derive(Serialize, Debug)]
struct RegMicEntry {
    path: String,
    start: u64,
    stop: u64,
    active: bool,
}

#[derive(Serialize, Debug)]
struct LatencyStats {
    runs: usize,
    min_us: u64,
    p50_us: u64,
    p95_us: u64,
    max_us: u64,
}

fn prop_string(store: &windows::Win32::UI::Shell::PropertiesSystem::IPropertyStore, key: &PROPERTYKEY) -> String {
    unsafe {
        let Ok(pv) = store.GetValue(key) else {
            return String::new();
        };
        let Ok(pw) = PropVariantToStringAlloc(&pv) else {
            return String::new();
        };
        let s = pw.to_string().unwrap_or_default();
        CoTaskMemFree(Some(pw.0 as _));
        s
    }
}

fn prop_u32(store: &windows::Win32::UI::Shell::PropertiesSystem::IPropertyStore, key: &PROPERTYKEY) -> Option<u32> {
    unsafe {
        let pv = store.GetValue(key).ok()?;
        let raw_str = PropVariantToStringAlloc(&pv).ok()?;
        let s = raw_str.to_string().unwrap_or_default();
        CoTaskMemFree(Some(raw_str.0 as _));
        s.parse::<u32>().ok()
    }
}

fn form_factor_label(raw: Option<u32>) -> String {
    match raw.map(|v| EndpointFormFactor(v as i32)) {
        Some(v) => format!("{v:?}"),
        None => "Missing".to_string(),
    }
}

fn devpkey_to_pkey(k: windows::Win32::Foundation::DEVPROPKEY) -> PROPERTYKEY {
    PROPERTYKEY {
        fmtid: k.fmtid,
        pid: k.pid,
    }
}

fn device_id(dev: &IMMDevice) -> String {
    unsafe {
        let Ok(pw) = dev.GetId() else {
            return String::new();
        };
        let s = pw.to_string().unwrap_or_default();
        CoTaskMemFree(Some(pw.0 as _));
        s
    }
}

fn read_jacks(dev: &IMMDevice) -> Result<Vec<JackInfo>, String> {
    unsafe {
        let topo: IDeviceTopology = dev
            .Activate(CLSCTX_ALL, None)
            .map_err(|e| format!("Activate IDeviceTopology: {e}"))?;
        let count = topo
            .GetConnectorCount()
            .map_err(|e| format!("GetConnectorCount: {e}"))?;
        let mut out = Vec::new();
        for i in 0..count {
            let conn: IConnector = match topo.GetConnector(i) {
                Ok(c) => c,
                Err(_) => continue,
            };
            let connected: IConnector = match conn.GetConnectedTo() {
                Ok(c) => c,
                Err(_) => continue,
            };
            let part: IPart = match connected.cast() {
                Ok(p) => p,
                Err(_) => continue,
            };
            let mut raw_ptr: *mut core::ffi::c_void = core::ptr::null_mut();
            if part
                .Activate(CLSCTX_ALL.0, &IKsJackDescription::IID, Some(&mut raw_ptr))
                .is_ok()
                && !raw_ptr.is_null()
            {
                let jack_desc = IKsJackDescription::from_raw(raw_ptr);
                if let Ok(jc) = jack_desc.GetJackCount() {
                    for j in 0..jc {
                        let mut d = KSJACK_DESCRIPTION::default();
                        if jack_desc.GetJackDescription(j, &mut d).is_ok() {
                            out.push(JackInfo {
                                connection_type: d.ConnectionType.0 as u32,
                                geo_location: d.GeoLocation.0 as u32,
                                gen_location: d.GenLocation.0 as u32,
                                port_connection: d.PortConnection.0 as u32,
                                is_connected: d.IsConnected.as_bool(),
                            });
                        }
                    }
                }
            }
        }
        Ok(out)
    }
}

fn snapshot_endpoints_with_mask(
    enumerator: &IMMDeviceEnumerator,
    flow: windows::Win32::Media::Audio::EDataFlow,
    flow_name: &str,
    mask: windows::Win32::Media::Audio::DEVICE_STATE,
) -> Vec<EndpointSnapshot> {
    unsafe {
        let def_console = enumerator
            .GetDefaultAudioEndpoint(flow, eConsole)
            .ok()
            .map(|d| device_id(&d))
            .unwrap_or_default();
        let def_comms = enumerator
            .GetDefaultAudioEndpoint(flow, eCommunications)
            .ok()
            .map(|d| device_id(&d))
            .unwrap_or_default();

        let Ok(coll) = enumerator.EnumAudioEndpoints(flow, mask) else {
            return Vec::new();
        };
        let count = coll.GetCount().unwrap_or(0);
        let pkey_enum = devpkey_to_pkey(DEVPKEY_Device_EnumeratorName);
        let pkey_inst = devpkey_to_pkey(DEVPKEY_Device_InstanceId);

        let mut list = Vec::new();
        for i in 0..count {
            let Ok(dev) = coll.Item(i) else { continue };
            let id = device_id(&dev);
            let store = dev.OpenPropertyStore(STGM_READ).ok();
            let (friendly_name, interface_name, form_factor_raw, enumerator_name, instance_id) =
                if let Some(ref st) = store {
                    (
                        prop_string(st, &PKEY_Device_FriendlyName),
                        prop_string(st, &PKEY_DeviceInterface_FriendlyName),
                        prop_u32(st, &PKEY_AudioEndpoint_FormFactor),
                        prop_string(st, &pkey_enum),
                        prop_string(st, &pkey_inst),
                    )
                } else {
                    (String::new(), String::new(), None, String::new(), String::new())
                };
            let (jacks, jacks_error) = match read_jacks(&dev) {
                Ok(j) => (j, None),
                Err(e) => (Vec::new(), Some(e)),
            };
            list.push(EndpointSnapshot {
                is_default_console: !def_console.is_empty() && id == def_console,
                is_default_comms: !def_comms.is_empty() && id == def_comms,
                id,
                flow: flow_name.to_string(),
                friendly_name,
                interface_name,
                form_factor_name: form_factor_label(form_factor_raw),
                form_factor_raw,
                enumerator_name,
                instance_id,
                jacks,
                jacks_error,
            });
        }
        list
    }
}

fn scan_device_sessions(dev: &IMMDevice, is_console: bool, is_comms: bool) -> Result<Vec<ActiveCaptureSession>, String> {
    unsafe {
        let id = device_id(dev);
        let name = dev
            .OpenPropertyStore(STGM_READ)
            .map(|st| prop_string(&st, &PKEY_Device_FriendlyName))
            .unwrap_or_default();
        let mgr: IAudioSessionManager2 = dev
            .Activate(CLSCTX_ALL, None)
            .map_err(|e| format!("Activate IAudioSessionManager2: {e}"))?;
        let enum_s = mgr
            .GetSessionEnumerator()
            .map_err(|e| format!("GetSessionEnumerator: {e}"))?;
        let count = enum_s.GetCount().map_err(|e| format!("GetCount: {e}"))?;
        let mut out = Vec::new();
        for i in 0..count {
            let Ok(ctrl) = enum_s.GetSession(i) else { continue };
            let state_raw = ctrl.GetState().unwrap_or(AudioSessionStateInactive);
            let state = if state_raw == AudioSessionStateActive {
                "Active"
            } else if state_raw == AudioSessionStateInactive {
                "Inactive"
            } else if state_raw == AudioSessionStateExpired {
                "Expired"
            } else {
                "Other"
            };
            let (pid, session_id, is_sys) = if let Ok(c2) = ctrl.cast::<IAudioSessionControl2>() {
                let pid = c2.GetProcessId().unwrap_or(0);
                let sid = c2
                    .GetSessionIdentifier()
                    .ok()
                    .map(|p| {
                        let s = p.to_string().unwrap_or_default();
                        CoTaskMemFree(Some(p.0 as _));
                        s
                    })
                    .unwrap_or_default();
                let is_sys = c2.IsSystemSoundsSession().0 == 0;
                (pid, sid, is_sys)
            } else {
                (0, String::new(), false)
            };
            let disp = ctrl
                .GetDisplayName()
                .ok()
                .map(|p| {
                    let s = p.to_string().unwrap_or_default();
                    CoTaskMemFree(Some(p.0 as _));
                    s
                })
                .unwrap_or_default();
            out.push(ActiveCaptureSession {
                endpoint_id: id.clone(),
                endpoint_name: name.clone(),
                is_default_console: is_console,
                is_default_comms: is_comms,
                pid,
                display_name: disp,
                session_id,
                is_system_sounds: is_sys,
                state: state.to_string(),
            });
        }
        Ok(out)
    }
}

fn check_mic_method_a(enumerator: &IMMDeviceEnumerator) -> Result<(bool, Vec<ActiveCaptureSession>), String> {
    unsafe {
        let dev = enumerator
            .GetDefaultAudioEndpoint(eCapture, eConsole)
            .map_err(|e| format!("GetDefaultAudioEndpoint(eCapture,eConsole): {e}"))?;
        let sessions = scan_device_sessions(&dev, true, false)?;
        let busy = sessions.iter().any(|s| s.state == "Active");
        Ok((busy, sessions))
    }
}

fn check_mic_method_b(enumerator: &IMMDeviceEnumerator) -> Result<(bool, Vec<ActiveCaptureSession>), String> {
    unsafe {
        let def_console = enumerator
            .GetDefaultAudioEndpoint(eCapture, eConsole)
            .ok()
            .map(|d| device_id(&d))
            .unwrap_or_default();
        let def_comms = enumerator
            .GetDefaultAudioEndpoint(eCapture, eCommunications)
            .ok()
            .map(|d| device_id(&d))
            .unwrap_or_default();

        let coll = enumerator
            .EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)
            .map_err(|e| format!("EnumAudioEndpoints(eCapture): {e}"))?;
        let count = coll.GetCount().map_err(|e| format!("GetCount: {e}"))?;
        let mut all = Vec::new();
        for i in 0..count {
            let dev = coll.Item(i).map_err(|e| format!("Item({i}): {e}"))?;
            let id = device_id(&dev);
            let mut s = scan_device_sessions(&dev, id == def_console, id == def_comms)?;
            all.append(&mut s);
        }
        let busy = all.iter().any(|s| s.state == "Active");
        Ok((busy, all))
    }
}

fn check_mic_method_b_fast(enumerator: &IMMDeviceEnumerator) -> Result<(bool, usize), String> {
    unsafe {
        let coll = enumerator
            .EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)
            .map_err(|e| format!("EnumAudioEndpoints(eCapture): {e}"))?;
        let count = coll.GetCount().map_err(|e| format!("GetCount: {e}"))?;
        for i in 0..count {
            let dev = coll.Item(i).map_err(|e| format!("Item({i}): {e}"))?;
            let mgr: IAudioSessionManager2 = dev
                .Activate(CLSCTX_ALL, None)
                .map_err(|e| format!("Activate IAudioSessionManager2: {e}"))?;
            let enum_s = mgr
                .GetSessionEnumerator()
                .map_err(|e| format!("GetSessionEnumerator: {e}"))?;
            let sc = enum_s.GetCount().map_err(|e| format!("GetCount: {e}"))?;
            for j in 0..sc {
                let ctrl = enum_s.GetSession(j).map_err(|e| format!("GetSession({j}): {e}"))?;
                if ctrl.GetState().map_err(|e| format!("GetState: {e}"))? == AudioSessionStateActive {
                    return Ok((true, count as usize));
                }
            }
        }
        Ok((false, count as usize))
    }
}

fn reg_query_qword(hkey: HKEY, name: &str) -> Option<u64> {
    unsafe {
        let wname = HSTRING::from(name);
        let mut val: u64 = 0;
        let mut size = std::mem::size_of::<u64>() as u32;
        let mut ty = REG_VALUE_TYPE(0);
        let res = RegQueryValueExW(
            hkey,
            PCWSTR(wname.as_ptr()),
            None,
            Some(&mut ty),
            Some(&mut val as *mut u64 as *mut u8),
            Some(&mut size),
        );
        if res == ERROR_SUCCESS && ty == REG_QWORD {
            Some(val)
        } else {
            None
        }
    }
}

fn scan_consent_subkey(root_path: &str, out: &mut Vec<RegMicEntry>) -> Result<(), String> {
    unsafe {
        let wpath = HSTRING::from(root_path);
        let mut hkey = HKEY::default();
        let rc = RegOpenKeyExW(HKEY_CURRENT_USER, PCWSTR(wpath.as_ptr()), Some(0), KEY_READ, &mut hkey);
        if rc != ERROR_SUCCESS {
            return Err(format!("RegOpenKeyExW({root_path}): {rc:?}"));
        }
        let mut idx = 0u32;
        let mut name_buf = [0u16; 512];
        loop {
            let mut name_len = name_buf.len() as u32;
            let er = RegEnumKeyExW(
                hkey,
                idx,
                Some(windows::core::PWSTR(name_buf.as_mut_ptr())),
                &mut name_len,
                None,
                None,
                None,
                None,
            );
            if er != ERROR_SUCCESS {
                break;
            }
            let sub = OsString::from_wide(&name_buf[..name_len as usize])
                .to_string_lossy()
                .to_string();
            let full = format!("{root_path}\\{sub}");
            if sub == "NonPackaged" {
                let _ = scan_consent_subkey(&full, out);
            } else {
                let wfull = HSTRING::from(&full);
                let mut sub_hkey = HKEY::default();
                if RegOpenKeyExW(HKEY_CURRENT_USER, PCWSTR(wfull.as_ptr()), Some(0), KEY_READ, &mut sub_hkey) == ERROR_SUCCESS {
                    let start = reg_query_qword(sub_hkey, "LastUsedTimeStart").unwrap_or(0);
                    let stop = reg_query_qword(sub_hkey, "LastUsedTimeStop").unwrap_or(0);
                    if start > 0 {
                        let active = stop == 0;
                        if active {
                            out.push(RegMicEntry {
                                path: sub,
                                start,
                                stop,
                                active,
                            });
                        }
                    }
                    let _ = RegCloseKey(sub_hkey);
                }
            }
            idx += 1;
        }
        let _ = RegCloseKey(hkey);
        Ok(())
    }
}

fn check_mic_method_c() -> Result<(bool, Vec<RegMicEntry>), String> {
    let mut entries = Vec::new();
    scan_consent_subkey(
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone",
        &mut entries,
    )?;
    let busy = entries.iter().any(|e| e.active);
    Ok((busy, entries))
}

fn calc_stats(mut samples_us: Vec<u64>) -> LatencyStats {
    samples_us.sort_unstable();
    let n = samples_us.len();
    LatencyStats {
        runs: n,
        min_us: samples_us[0],
        p50_us: samples_us[n / 2],
        p95_us: samples_us[(n * 95) / 100],
        max_us: samples_us[n - 1],
    }
}

fn main() {
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED)
            .ok()
            .expect("CoInitializeEx failed");
    }
    let res = run();
    unsafe { CoUninitialize() };
    if let Err(e) = res {
        eprintln!("audio-probe error: {e}");
        std::process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let enumerator: IMMDeviceEnumerator = unsafe {
        CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
            .map_err(|e| format!("CoCreateInstance MMDeviceEnumerator: {e}"))?
    };

    let reg_before = check_mic_method_c().map(|(_, v)| v.len()).unwrap_or(0);
    let render_endpoints = snapshot_endpoints_with_mask(&enumerator, eRender, "render", DEVICE_STATE_ACTIVE);
    let capture_endpoints = snapshot_endpoints_with_mask(&enumerator, eCapture, "capture", DEVICE_STATE_ACTIVE);
    let historical_render = snapshot_endpoints_with_mask(
        &enumerator,
        eRender,
        "render_unplugged_or_disabled",
        DEVICE_STATE(DEVICE_STATE_UNPLUGGED.0 | DEVICE_STATE_DISABLED.0),
    );
    let historical_capture = snapshot_endpoints_with_mask(
        &enumerator,
        eCapture,
        "capture_unplugged_or_disabled",
        DEVICE_STATE(DEVICE_STATE_UNPLUGGED.0 | DEVICE_STATE_DISABLED.0),
    );

    let a_once = check_mic_method_a(&enumerator);
    let b_once = check_mic_method_b(&enumerator);
    let c_once = check_mic_method_c();

    // Benchmark 30 interleaved runs of A, B, B_fast, C
    let runs = 30usize;
    let mut lat_a = Vec::with_capacity(runs);
    let mut lat_b = Vec::with_capacity(runs);
    let mut lat_b_fast = Vec::with_capacity(runs);
    let mut lat_c = Vec::with_capacity(runs);
    let mut err_a = 0usize;
    let mut err_b = 0usize;
    let mut err_b_fast = 0usize;
    let mut err_c = 0usize;

    for _ in 0..runs {
        let t0 = Instant::now();
        if check_mic_method_a(&enumerator).is_err() {
            err_a += 1;
        }
        lat_a.push(t0.elapsed().as_micros() as u64);

        let t0 = Instant::now();
        if check_mic_method_b(&enumerator).is_err() {
            err_b += 1;
        }
        lat_b.push(t0.elapsed().as_micros() as u64);

        let t0 = Instant::now();
        if check_mic_method_b_fast(&enumerator).is_err() {
            err_b_fast += 1;
        }
        lat_b_fast.push(t0.elapsed().as_micros() as u64);

        let t0 = Instant::now();
        if check_mic_method_c().is_err() {
            err_c += 1;
        }
        lat_c.push(t0.elapsed().as_micros() as u64);
    }

    let reg_after = check_mic_method_c().map(|(_, v)| v.len()).unwrap_or(0);

    let report = serde_json::json!({
        "render_endpoints": render_endpoints,
        "capture_endpoints": capture_endpoints,
        "historical_render_endpoints": historical_render,
        "historical_capture_endpoints": historical_capture,
        "method_a_default_capture_sessions": match a_once {
            Ok((busy, s)) => serde_json::json!({"ok": true, "busy": busy, "session_count": s.len(), "sessions": s}),
            Err(e) => serde_json::json!({"ok": false, "error": e}),
        },
        "method_b_all_capture_sessions": match b_once {
            Ok((busy, s)) => serde_json::json!({"ok": true, "busy": busy, "session_count": s.len(), "sessions": s}),
            Err(e) => serde_json::json!({"ok": false, "error": e}),
        },
        "method_c_consent_store_reg": match c_once {
            Ok((busy, entries)) => serde_json::json!({"ok": true, "busy": busy, "active_entries": entries}),
            Err(e) => serde_json::json!({"ok": false, "error": e}),
        },
        "privacy_light_check": {
            "active_reg_entries_before": reg_before,
            "active_reg_entries_after": reg_after,
            "probe_left_trace": reg_after > reg_before,
        },
        "latency_us": {
            "method_a": { "stats": calc_stats(lat_a), "errors": err_a },
            "method_b": { "stats": calc_stats(lat_b), "errors": err_b },
            "method_b_fast": { "stats": calc_stats(lat_b_fast), "errors": err_b_fast },
            "method_c": { "stats": calc_stats(lat_c), "errors": err_c },
        }
    });

    println!("{}", serde_json::to_string_pretty(&report).unwrap());
    Ok(())
}
