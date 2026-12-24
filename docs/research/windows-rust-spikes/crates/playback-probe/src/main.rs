use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use serde::Serialize;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};
use windows::core::{implement, PCWSTR};
use windows::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0};
use windows::Win32::Media::Audio::{
    eConsole, eRender, EDataFlow, ERole, IAudioClient, IAudioRenderClient, IMMDevice,
    IMMDeviceEnumerator, IMMNotificationClient, IMMNotificationClient_Impl, MMDeviceEnumerator,
    AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK, DEVICE_STATE,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
    COINIT_MULTITHREADED,
};
use windows::Win32::System::Threading::{
    AvRevertMmThreadCharacteristics, AvSetMmThreadCharacteristicsW, CreateEventW, SetEvent,
    WaitForMultipleObjects, INFINITE,
};
use windows_core::HSTRING;

#[implement(IMMNotificationClient)]
struct RouteNotifier {
    abort_flag: Arc<AtomicBool>,
    abort_event: usize, // HANDLE stored as usize for Send+Sync
    events_seen: Arc<AtomicU64>,
}

impl IMMNotificationClient_Impl for RouteNotifier_Impl {
    fn OnDeviceStateChanged(&self, _pwstrdeviceid: &PCWSTR, _dwnewstate: DEVICE_STATE) -> windows_core::Result<()> {
        self.events_seen.fetch_add(1, Ordering::Relaxed);
        self.abort_flag.store(true, Ordering::SeqCst);
        unsafe {
            let _ = SetEvent(HANDLE(self.abort_event as *mut _));
        }
        Ok(())
    }
    fn OnDeviceAdded(&self, _pwstrdeviceid: &PCWSTR) -> windows_core::Result<()> {
        self.events_seen.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }
    fn OnDeviceRemoved(&self, _pwstrdeviceid: &PCWSTR) -> windows_core::Result<()> {
        self.events_seen.fetch_add(1, Ordering::Relaxed);
        self.abort_flag.store(true, Ordering::SeqCst);
        unsafe {
            let _ = SetEvent(HANDLE(self.abort_event as *mut _));
        }
        Ok(())
    }
    fn OnDefaultDeviceChanged(&self, flow: EDataFlow, _role: ERole, _pwstrdefaultdeviceid: &PCWSTR) -> windows_core::Result<()> {
        self.events_seen.fetch_add(1, Ordering::Relaxed);
        if flow == eRender {
            self.abort_flag.store(true, Ordering::SeqCst);
            unsafe {
                let _ = SetEvent(HANDLE(self.abort_event as *mut _));
            }
        }
        Ok(())
    }
    fn OnPropertyValueChanged(&self, _pwstrdeviceid: &PCWSTR, _key: &windows::Win32::Foundation::PROPERTYKEY) -> windows_core::Result<()> {
        Ok(())
    }
}

#[derive(Serialize, Debug, Clone)]
struct TrialMetrics {
    backend: String,
    under_load: bool,
    callbacks: usize,
    expected_period_ms: f64,
    jitter_p50_ms: f64,
    jitter_p95_ms: f64,
    jitter_max_ms: f64,
    late_callbacks_gt_2x: usize,
    stop_latency_us: u64,
    mmcss_active: bool,
    notifier_registered: bool,
    errors: usize,
}

fn percentile_f64(sorted: &[f64], pct: usize) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    sorted[(sorted.len() * pct / 100).min(sorted.len() - 1)]
}

/// Direct WASAPI bound to an explicit IMMDevice handle + MMCSS Pro Audio + IMMNotificationClient + silent RAM frames.
fn run_direct_wasapi_trial(duration_ms: u64, under_load: bool) -> Result<TrialMetrics, String> {
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED)
            .ok()
            .map_err(|e| format!("CoInit: {e}"))?;
    }
    let result = (|| -> Result<TrialMetrics, String> {
        unsafe {
            let enumerator: IMMDeviceEnumerator =
                CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
                    .map_err(|e| format!("CoCreateInstance: {e}"))?;
            let device: IMMDevice = enumerator
                .GetDefaultAudioEndpoint(eRender, eConsole)
                .map_err(|e| format!("GetDefaultAudioEndpoint: {e}"))?;

            let abort_event = CreateEventW(None, true, false, None)
                .map_err(|e| format!("CreateEvent abort: {e}"))?;
            let buffer_event = CreateEventW(None, false, false, None)
                .map_err(|e| format!("CreateEvent buffer: {e}"))?;

            let abort_flag = Arc::new(AtomicBool::new(false));
            let events_seen = Arc::new(AtomicU64::new(0));
            let notifier: IMMNotificationClient = RouteNotifier {
                abort_flag: abort_flag.clone(),
                abort_event: abort_event.0 as usize,
                events_seen,
            }
            .into();
            let notifier_registered = enumerator.RegisterEndpointNotificationCallback(&notifier).is_ok();

            let audio_client: IAudioClient = device
                .Activate(CLSCTX_ALL, None)
                .map_err(|e| format!("Activate IAudioClient: {e}"))?;
            let mix_ptr = audio_client
                .GetMixFormat()
                .map_err(|e| format!("GetMixFormat: {e}"))?;
            let mut default_period: i64 = 0;
            let mut min_period: i64 = 0;
            let _ = audio_client.GetDevicePeriod(Some(&mut default_period), Some(&mut min_period));
            let expected_period_ms = if default_period > 0 {
                default_period as f64 / 10_000.0
            } else {
                10.0
            };

            audio_client
                .Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                    default_period.max(100_000) * 2,
                    0,
                    mix_ptr,
                    None,
                )
                .map_err(|e| format!("Initialize: {e}"))?;
            let buffer_frames = audio_client
                .GetBufferSize()
                .map_err(|e| format!("GetBufferSize: {e}"))?;
            audio_client
                .SetEventHandle(buffer_event)
                .map_err(|e| format!("SetEventHandle: {e}"))?;
            let render_client: IAudioRenderClient = audio_client
                .GetService()
                .map_err(|e| format!("GetService IAudioRenderClient: {e}"))?;

            let mut task_idx: u32 = 0;
            let pro_audio = HSTRING::from("Pro Audio");
            let mmcss_handle = AvSetMmThreadCharacteristicsW(&pro_audio, &mut task_idx).ok();
            let mmcss_active = mmcss_handle.is_some();

            // Pre-fill silent RAM buffer before Start()
            if let Ok(ptr) = render_client.GetBuffer(buffer_frames) {
                let bytes = buffer_frames as usize * (*mix_ptr).nBlockAlign as usize;
                core::ptr::write_bytes(ptr, 0, bytes);
                let _ = render_client.ReleaseBuffer(buffer_frames, 0);
            }

            // Trigger simulated route abort after duration_ms from another thread
            let trigger_flag = abort_flag.clone();
            let trigger_ev = abort_event.0 as usize;
            let trigger_time = Arc::new(AtomicU64::new(0));
            let trigger_time_bg = trigger_time.clone();
            let base_instant = Instant::now();
            let trigger_thread = thread::spawn(move || {
                thread::sleep(Duration::from_millis(duration_ms));
                trigger_time_bg.store(base_instant.elapsed().as_nanos() as u64, Ordering::SeqCst);
                trigger_flag.store(true, Ordering::SeqCst);
                let _ = SetEvent(HANDLE(trigger_ev as *mut _));
            });

            audio_client.Start().map_err(|e| format!("Start: {e}"))?;

            let handles = [abort_event, buffer_event];
            let mut intervals_ms = Vec::new();
            let mut last_cb = Instant::now();
            let mut errors = 0usize;
            let mut stop_latency_us = 0u64;

            loop {
                let wait = WaitForMultipleObjects(&handles, false, INFINITE);
                if wait == WAIT_OBJECT_0 || abort_flag.load(Ordering::SeqCst) {
                    let _ = audio_client.Stop();
                    let _ = audio_client.Reset();
                    let stopped_ns = base_instant.elapsed().as_nanos() as u64;
                    let trig_ns = trigger_time.load(Ordering::SeqCst);
                    if trig_ns > 0 && stopped_ns >= trig_ns {
                        stop_latency_us = (stopped_ns - trig_ns) / 1000;
                    }
                    break;
                }
                let now = Instant::now();
                let dt_ms = now.duration_since(last_cb).as_secs_f64() * 1000.0;
                last_cb = now;
                intervals_ms.push(dt_ms);

                match audio_client.GetCurrentPadding() {
                    Ok(pad) => {
                        let avail = buffer_frames.saturating_sub(pad);
                        if avail > 0 {
                            match render_client.GetBuffer(avail) {
                                Ok(ptr) => {
                                    let bytes = avail as usize * (*mix_ptr).nBlockAlign as usize;
                                    core::ptr::write_bytes(ptr, 0, bytes);
                                    if render_client.ReleaseBuffer(avail, 0).is_err() {
                                        errors += 1;
                                    }
                                }
                                Err(_) => errors += 1,
                            }
                        }
                    }
                    Err(_) => errors += 1,
                }
            }

            let _ = trigger_thread.join();
            if let Some(h) = mmcss_handle {
                let _ = AvRevertMmThreadCharacteristics(h);
            }
            if notifier_registered {
                let _ = enumerator.UnregisterEndpointNotificationCallback(&notifier);
            }
            CoTaskMemFree(Some(mix_ptr as _));
            let _ = CloseHandle(abort_event);
            let _ = CloseHandle(buffer_event);

            let mut jitters: Vec<f64> = intervals_ms
                .iter()
                .skip(1)
                .map(|dt| (*dt - expected_period_ms).abs())
                .collect();
            jitters.sort_by(|a, b| a.total_cmp(b));
            let late_count = intervals_ms
                .iter()
                .skip(1)
                .filter(|dt| **dt > expected_period_ms * 2.0)
                .count();

            Ok(TrialMetrics {
                backend: "direct_wasapi_mmcss".to_string(),
                under_load,
                callbacks: intervals_ms.len(),
                expected_period_ms,
                jitter_p50_ms: percentile_f64(&jitters, 50),
                jitter_p95_ms: percentile_f64(&jitters, 95),
                jitter_max_ms: jitters.last().copied().unwrap_or(0.0),
                late_callbacks_gt_2x: late_count,
                stop_latency_us,
                mmcss_active,
                notifier_registered,
                errors,
            })
        }
    })();
    unsafe { CoUninitialize() };
    result
}

/// cpal 0.17.3 default WASAPI output stream (silent frames, no MMCSS, no IMMNotificationClient).
fn run_cpal_trial(duration_ms: u64, under_load: bool) -> Result<TrialMetrics, String> {
    let host = cpal::default_host();
    let device = host
        .default_output_device()
        .ok_or_else(|| "cpal: no default output device".to_string())?;
    let cfg = device
        .default_output_config()
        .map_err(|e| format!("cpal default_output_config: {e}"))?;

    let intervals = Arc::new(std::sync::Mutex::new(Vec::<f64>::new()));
    let intervals_cb = intervals.clone();
    let last_cb = Arc::new(std::sync::Mutex::new(Instant::now()));
    let last_cb_ref = last_cb.clone();
    let errs = Arc::new(AtomicU64::new(0));
    let errs_cb = errs.clone();

    let stream = device
        .build_output_stream(
            &cfg.into(),
            move |data: &mut [f32], _| {
                let now = Instant::now();
                let mut prev = last_cb_ref.lock().unwrap();
                let dt_ms = now.duration_since(*prev).as_secs_f64() * 1000.0;
                *prev = now;
                drop(prev);
                intervals_cb.lock().unwrap().push(dt_ms);
                data.fill(0.0);
            },
            move |_err| {
                errs_cb.fetch_add(1, Ordering::Relaxed);
            },
            None,
        )
        .map_err(|e| format!("cpal build_output_stream: {e}"))?;

    stream.play().map_err(|e| format!("cpal play: {e}"))?;
    thread::sleep(Duration::from_millis(duration_ms));
    let stop_t0 = Instant::now();
    let _ = stream.pause();
    drop(stream);
    let stop_latency_us = stop_t0.elapsed().as_micros() as u64;

    let iv = intervals.lock().unwrap().clone();
    let expected_period_ms = 10.0;
    let mut jitters: Vec<f64> = iv
        .iter()
        .skip(1)
        .map(|dt| (*dt - expected_period_ms).abs())
        .collect();
    jitters.sort_by(|a, b| a.total_cmp(b));
    let late_count = iv
        .iter()
        .skip(1)
        .filter(|dt| **dt > expected_period_ms * 2.0)
        .count();

    Ok(TrialMetrics {
        backend: "cpal_0_17_wasapi".to_string(),
        under_load,
        callbacks: iv.len(),
        expected_period_ms,
        jitter_p50_ms: percentile_f64(&jitters, 50),
        jitter_p95_ms: percentile_f64(&jitters, 95),
        jitter_max_ms: jitters.last().copied().unwrap_or(0.0),
        late_callbacks_gt_2x: late_count,
        stop_latency_us,
        mmcss_active: false,
        notifier_registered: false,
        errors: errs.load(Ordering::Relaxed) as usize,
    })
}

fn spawn_cpu_burners(stop: Arc<AtomicBool>, threads: usize) -> Vec<thread::JoinHandle<()>> {
    (0..threads)
        .map(|seed| {
            let s = stop.clone();
            thread::spawn(move || {
                let mut x = (seed as u64).wrapping_add(0x9e3779b97f4a7c15);
                while !s.load(Ordering::Relaxed) {
                    for _ in 0..10_000 {
                        x = x.wrapping_mul(6364136223846793005).wrapping_add(1);
                    }
                    std::hint::black_box(x);
                }
            })
        })
        .collect()
}

fn main() {
    let duration_ms = 500u64;
    let rounds = 5usize;
    let mut idle_trials = Vec::new();
    let mut load_trials = Vec::new();

    // Interleaved A/B without extra CPU load (each trial isolated on its own thread to keep COM apartments clean)
    for _ in 0..rounds {
        idle_trials.push(thread::spawn(move || run_direct_wasapi_trial(duration_ms, false).unwrap()).join().unwrap());
        idle_trials.push(thread::spawn(move || run_cpal_trial(duration_ms, false).unwrap()).join().unwrap());
    }

    // Interleaved A/B under heavy CPU contention (logical cores * 1)
    let cpus = thread::available_parallelism().map(|n| n.get()).unwrap_or(8);
    let stop_burn = Arc::new(AtomicBool::new(false));
    let burners = spawn_cpu_burners(stop_burn.clone(), cpus);
    thread::sleep(Duration::from_millis(100));

    for _ in 0..rounds {
        load_trials.push(thread::spawn(move || run_direct_wasapi_trial(duration_ms, true).unwrap()).join().unwrap());
        load_trials.push(thread::spawn(move || run_cpal_trial(duration_ms, true).unwrap()).join().unwrap());
    }

    stop_burn.store(true, Ordering::Relaxed);
    for b in burners {
        let _ = b.join();
    }

    let report = serde_json::json!({
        "cpu_threads_burned": cpus,
        "trial_duration_ms": duration_ms,
        "rounds_per_side": rounds,
        "idle_trials": idle_trials,
        "under_load_trials": load_trials,
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap());
}
