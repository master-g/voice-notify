# Windows 移植与跨平台 Rust 重写方案（2026-12）

状态：**方案已定案，待进入 Phase 1 实现**。日期：2026-12-24。

## 背景与已定范围

`voice-notify` 现有实现基于 macOS 原生 Swift（CoreAudio 耳机与麦克风门禁、`AVAudioPlayer(data:)` 内存播放、`0600` Unix Domain Socket）以及 Python 离线缓存生成脚本。本次调研针对本仓源码（`src/voice_notifyd.swift`、`src/voice_notify_hook.swift`、`scripts/verify_daemon.py`、`integrations/pi-voice-notify.ts`、`integrations/omp-voice-notify.ts`、`docs/research/realtime-tts.md`），并在 Windows 真机上运行四个隔离 Rust 原型，以实测数据定夺底层技术选型。

已确认的产品与工程范围：

- **TTS 与语音范围**：第一阶段仅交付零 GPU 预生成静态语音池（`manifest.json` 多变体轮播），与 `docs/research/realtime-tts.md` 的当前主路径保持一致；协议与核心代码保留实时合成扩展位。
- **后台运行形态**：纯静默后台守护进程加 CLI 管理（Task Scheduler 登录自启、无控制台窗口、CLI 查询路由与健康状态），不做系统托盘。
- **仓库定位**：跨平台统一 Rust 实现，分阶段替代现有 macOS Swift 代码，由一套核心逻辑对接 Windows 与 macOS 平台适配层。
- **首期接入编程代理**：Claude Code、Antigravity（`agy`）、OpenAI Codex CLI、Pi 与 OMP（TypeScript 扩展在 Windows 下直连 Named Pipe）。
- **Windows 默认数据目录**：`%LOCALAPPDATA%\voice-notify`，保留 `VOICE_NOTIFY_BASE_DIR` 与配置文件路径覆盖。

---

## 核心不变量与 Windows 语义对齐矩阵

| 不变量 | macOS 现有实现 | Windows 语义差异与原生方案 |
|---|---|---|
| 输出路由防外放 | CoreAudio `transport`（`blue`/`bltn`/`usb`）+ `dataSource`（`hdpn`/耳机）+ 扬声器关键词黑名单 | 设备显示名常不含“耳机”或“HDMI”。本机实测前置 3.5mm 耳机名为 `Realtek HD Audio 2nd output`（`FormFactor=3`），显示器音频名为 `PHL275M1RZPRO`（`FormFactor=9`，`geo_location=11`）。以 `PKEY_AudioEndpoint_FormFactor`、`PKEY_Device_EnumeratorName`、`IKsJackDescription` 为主，关键词黑名单兜底。 |
| 麦克风 fail-closed 门禁 | 仅查默认输入设备的 `kAudioDevicePropertyDeviceIsRunningSomewhere`，错误或未知一律阻断 | 本机实测无麦克风台式机调用 `GetDefaultAudioEndpoint(eCapture, eConsole)` 必报 `0x80070490 (ERROR_NOT_FOUND)`。改用 `EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)` 明确区分“零活跃捕获端点（`NoCaptureDevice`）”与“COM/API 异常（`Unknown`，严格阻断）”，同时扫描全部活跃捕获端点以覆盖 `eCommunications` 角色与非默认麦克风，并叠加 `CapabilityAccessManager` 注册表复核。 |
| 三阶段门禁与播放中断 | 合成前、播放前、`AVAudioPlayer` 播放期间每约 60 ms 轮询并 `stop()` | 播放前把 `IMMDevice` 绑定到已放行的具体 `output_device_id`（防止系统切默认输出时音频漂移漏音），并注册 `IMMNotificationClient` 事件回调 + `WaitForMultipleObjects` 立即 `Stop()` + `Reset()`，同时每 60 ms 复核捕获会话。 |
| 生产禁模拟路由 | 无 `--allow-sim-route` 时拒绝 `sim_route`/`sim_route_post`；开启时强制 `dry_run = true` | 平台无关，直接复刻至纯 Rust 核心层。 |
| 优先级队列、去重回滚与 TTL | 满 5 条时高优淘汰最旧低优并回滚其去重键；`PermissionRequest` 与无 `tool` 的 `Notification` 共享泛化键；60 s 单调时钟 TTL | 平台无关，使用 `std::time::Instant` 在纯 Rust 核心层实现。 |
| F0 门禁与零 GPU 主路径 | 启动加载与运行时双重校验 `f0_med_hz >= 200.0`；标准静态事件走 `manifest.json` 池 | 平台无关。首期静态池为唯一启用路径，实时 TTS 以 `NoopTtsClient` 占位。 |
| 单实例锁与最小权限 IPC | `0600` UDS + 非阻塞 `flock` + 拒绝删非 socket + `(st_dev, st_ino)` 清理 + 2 s 探活退出 | Named Pipe 使用 `FILE_FLAG_FIRST_PIPE_INSTANCE` 实现内核级单实例防抢注，配 Owner-only SDDL（`D:P(A;;GA;;;<USER_SID>)`）与 `PIPE_REJECT_REMOTE_CLIENTS`。进程强杀后内核自动销毁命名空间，无残留文件。 |
| 80 ms Hook 预算与事件映射 | 统一 80 ms 单调截止时间、stdin 40 ms 切片、`--emit-empty-json` 必输出 `{}` 并退出 `0`；保留 Claude/Agy/Codex 全部映射与抑制规则 | Windows 匿名管道不支持 `poll`，改用 `GetFileType` + `PeekNamedPipe` 40 ms 切片。Pi/OMP 扩展在 `win32` 分支直连 Named Pipe，跳过 POSIX `lstatSync().isSocket()` 与 `process.getuid()`。 |
| 后台托管与会话隔离 | macOS LaunchAgent（`ProcessType=Interactive`） | Windows Service 运行在 Session 0，无法访问交互用户音频会话。必须以当前登录用户运行在 Session >= 1，采用 Task Scheduler 登录自启与失败重启，隐藏控制台窗口并监听休眠唤醒事件。 |

---

## 原型实验与实测结论

实验源码与复现脚本归档在 `docs/research/windows-rust-spikes/`，均为抛弃型原型，不作为生产代码使用。

### 测试环境

- 操作系统：Windows 10.0.26300
- CPU 与基线负载：Intel Core i5-10600KF（12 逻辑核），实验期间基线负载约 57%
- 工具链：Rust 1.99.1（`windows 0.62.2`、`cpal 0.17.3`）、Python 3.11.3、Node.js 18.16.0
- 硬件限制：测试机当时仅连接显示器音频端点，未插物理麦克风与实体蓝牙耳机。无麦陷阱、端点属性失真、延迟与 IPC 互操作为本机实测；实体耳机插拔防漏音与蓝牙 HFP 通话切换留待 Phase 1 真机验收。

### 实验 1：WASAPI 路由属性与三方案麦克风检测

原型：`docs/research/windows-rust-spikes/crates/audio-probe`。

抓取到的本机真实端点（含当前活跃与未插入历史设备）：

- `PHL275M1RZPRO (NVIDIA High Definition Audio)`：当前活跃默认输出，`FormFactor = 9 (DigitalAudioDisplayDevice)`，`EnumeratorName = HDAUDIO`，`jacks[0].geo_location = 11 (eGeoLocHDMI)`。
- `Realtek HD Audio 2nd output (Realtek(R) Audio)`：历史未插入，`FormFactor = 3 (Headphones)`，`EnumeratorName = HDAUDIO`，前置 3.5mm 插孔（`connection_type = 1`，`geo_location = 2`）。
- `扬声器 (Realtek(R) Audio)`：历史未插入，`FormFactor = 1 (Speakers)`，4 个后置 3.5mm 插孔。
- 当前活跃捕获端点：0 个。

30 轮交错延迟与故障率对比：

| 方案 | 30 轮错误数 | min / p50 / p95 / max (ms) | 隐私灯残留 | 结论 |
|---|---:|---|---|---|
| A. 仅查默认 `eConsole` 捕获端点 | 30/30 (`0x80070490`) | 3.92 / 4.11 / 4.80 / 4.82 | 无 | 淘汰。无麦台式机永久误锁死，且漏检通信角色与非默认麦。 |
| B. 全捕获端点 `IAudioSessionManager2`（不调多余默认端点查询） | 0/30 | 2.70 / 2.83 / 3.35 / 3.39 | 无 | 选用为主检测。可安全区分零捕获设备与 COM 异常。 |
| C. `CapabilityAccessManager` 注册表 | 0/30 | 2.17 / 2.25 / 2.67 / 2.81 | 无 | 选用为叠加复核。与方案 B 任一报忙或失败即 fail-closed 阻断。 |

### 实验 2：防漏音内存播放对比（直接 WASAPI + MMCSS vs `cpal 0.17.3`）

原型：`docs/research/windows-rust-spikes/crates/playback-probe`。使用静音 PCM 帧驱动真实 10 ms WASAPI 渲染周期，避免测试外放。空闲与 12 核全速 CPU 压力下各跑 5 轮 A/B 交错（每轮 500 ms）。

先查 `cpal 0.17.3` 源码确认三处缺口：音频线程注释写明 `TODO: Actually set the thread priority.`（未启用 MMCSS）；未注册 `IMMNotificationClient`（无法感知默认输出切换）；在调用线程永久初始化 COM STA 且不反初始化，同线程后续切换 MTA 触发 `RPC_E_CHANGED_MODE (0x80010106)`。

5 轮 A/B 交错实测结果：

| 场景与后端 | 回调数范围 | 最大抖动范围 (ms) | 停止截断延迟中位 / 范围 (µs) | MMCSS / 事件回调 |
|---|---|---|---|---|
| 空闲，直接 WASAPI + MMCSS | 50 至 50 | 0.082 至 0.187 | 383 µs（346 至 527 µs） | `true` / `true` |
| 空闲，`cpal 0.17.3` | 50 至 50 | 0.088 至 0.263 | 1,778 µs（1,476 至 2,203 µs） | `false` / `false` |
| 12 核满载，直接 WASAPI + MMCSS | 59 至 75 | 0.039 至 0.133 | **387 µs（324 至 425 µs）** | `true` / `true` |
| 12 核满载，`cpal 0.17.3` | **28 至 50（启动饥饿）** | 0.027 至 0.158 | **44,395 µs（16,317 至 87,921 µs）** | `false` / `false` |

成因说明：12 核满载下普通线程被调度器饥饿。启用 MMCSS `Pro Audio` 的直接 WASAPI 音频线程保持 10 ms 稳定回调，收到停止信号后 0.39 ms 内完成 `Stop()` + `Reset()`（回调数达 59 至 75 是因为普通优先级的停止触发线程晚醒约 100 至 250 ms）。`cpal` 音频线程因无 MMCSS 优先级，在满载下出现启动饥饿，停止延迟飙升至最高 87.92 ms（慢 115 倍）。

结论：直接通过 `windows` crate 调用 WASAPI 共享模式渲染，并将所有 WASAPI 探测与播放固定在专用 MTA 线程中运行。

### 实验 3：四端 IPC 互操作、权限隔离与崩溃恢复

原型：`docs/research/windows-rust-spikes/crates/ipc-probe`、`run_ipc_and_hook_bench.py` 与 `verify_pipe_sddl.py`。

| 维度 | Windows Named Pipe | Windows `AF_UNIX` |
|---|---|---|
| Rust 到 Rust 进程内 IPC（20 轮 p50 / p95） | **0.22 ms / 0.26 ms**（41/41 实收） | 4.78 ms / 5.05 ms（20/20 实收，受 `WSAStartup` 拖累慢 21.7 倍） |
| Node.js 18（`node:net`） | **直接连通**，返回 `enqueued`（`process.getuid` 为 `undefined`） | **失败**。`lstatSync` 与 `createConnection` 均报 `EACCES` |
| Python 3.11 标准库 | **直接连通**。`open(pipe, 'r+b', buffering=0)` 零依赖通过 `ping` 与 20 KB 超长帧 | **失败**。Windows CPython 3.11 标准库无 `socket.AF_UNIX` |
| 内核权限实证 | Win32 `GetSecurityInfo` 读回真实内核 DACL 为 `D:P(A;;FA;;;LA)`（受保护 DACL，仅当前用户全权，拒绝远程客户端） | `icacls` 仅当前用户 `(F)`，但存在 `bind` 与设 ACL 间的竞态窗口 |
| 单实例防抢注 | `FILE_FLAG_FIRST_PIPE_INSTANCE` 令重复实例立刻报 `ERROR_ACCESS_DENIED (5)` | 需额外文件锁并检查 `FILE_ATTRIBUTE_REPARSE_POINT` 防止误删普通文件 |
| 强杀恢复 | 内核自动回收管道，新实例立即重绑成功 | 磁盘残留 `.sock` 文件，依赖启动清理 |

结论：Windows 端统一采用 Named Pipe（默认命名 `\\.\pipe\voice-notify-<user-sid-sha256-16>`，支持环境变量覆盖供并发测试隔离）。权限检查通过 Win32 `GetSecurityInfo` 直接读取内核 SDDL（PowerShell `Get-Acl` 实测不支持 `\\.\pipe\` 路径）。

### 实验 4：Hook 80 ms 预算与非阻塞 stdin 基准

原型：`docs/research/windows-rust-spikes/crates/hook-spike`（release 体积 211.5 KB，无异步运行时）。所有轮次均校验退出码为 `0`、stdout 为 `{}` 且服务端计数递增。

| 场景（交错轮次） | 端到端 p50 / p95 / max (ms) | 进程内 p50 (ms) | 进程启动与退出占比 | 核对结果 |
|---|---:|---:|---:|---|
| 首次冷启动（Pipe + `PeekNamedPipe`） | 17.39（单次） | 0.38 | 97.8% | 1/1 |
| 正常 stdin，Pipe + `PeekNamedPipe`（20 轮） | **13.07 / 14.65 / 14.65** | 0.30（stdin 0.05 + IPC 0.22） | 97.6%（12.76 ms） | 20/20，服务端 41/41 |
| 正常 stdin，Pipe + 读线程（20 轮） | 13.04 / 14.66 / 14.66 | 0.45（stdin 0.20 + IPC 0.21） | 96.5%（12.59 ms） | 20/20 |
| 正常 stdin，`AF_UNIX` + `PeekNamedPipe`（20 轮） | 17.43 / 18.47 / 18.47 | 4.86（IPC 4.78） | 72.8%（12.69 ms） | 20/20，服务端 20/20 |
| 挂起未关 stdin，`PeekNamedPipe`（10 轮） | **53.48 / 60.17 / 60.17** | 40 ms 切片 + 0.2 ms IPC | 约 13 ms | 10/10，0 超时 |
| 挂起未关 stdin，读线程正常返回（10 轮） | 62.65 / 69.10 / 69.10 | 40 ms 切片 + 线程清理 | 约 22 ms | 10/10，0 超时 |
| 挂起未关 stdin，读线程 + `ExitProcess(0)`（10 轮） | 57.88 / 60.05 / 60.05 | 40 ms 切片 | 约 17 ms | 10/10，0 超时 |
| 10 并发拉起，Pipe + `PeekNamedPipe` | **27.62 / 37.36 / 37.36** | 0.31 | 98.9% | 10/10，服务端增量 10/10 |

成因说明：Windows 单次 Hook 97.6% 的耗时在 `CreateProcess` 与进程销毁（约 12.8 ms），Rust 进程内处理仅 0.30 ms。80 ms 预算在 Windows 上成立，选用 `PeekNamedPipe` 避免孤儿阻塞线程并获得更短的挂起退出时间。

---

## 跨平台统一 Rust 架构设计

### Cargo Workspace 布局

```text
crates/
├── voice-notify-core/          # 纯 Rust，零 OS 依赖，双平台共享
│   └── src/
│       ├── protocol.rs         # JSONL 协议编解码、16 KB 帧上限、生产 sim_route 拒绝
│       ├── route.rs            # 跨平台设备快照模型与纯函数 evaluate_route()
│       ├── governor.rs         # 优先级队列 (cap=5)、单调去重与淘汰回滚、60 s TTL
│       ├── manifest.rs         # manifest.json 热加载、F0 >= 200 Hz 门禁、非连续轮播
│       ├── hook_map.rs         # Claude / Antigravity / Codex 事件映射与抑制优先级
│       ├── tts.rs              # TtsClient trait + 首期 NoopTtsClient 扩展位
│       └── log_sink.rs         # 5 MB 轮转 JSONL 审计日志
├── voice-notify-platform/      # 薄平台适配层，通过 #[cfg] 隔离 unsafe 与 OS 句柄
│   └── src/
│       ├── lib.rs              # 5 个平台边界 trait + 默认数据目录解析
│       ├── win/                # Phase 1：WASAPI 探测与播放、Named Pipe、PeekNamedPipe、休眠监听
│       └── macos/              # Phase 2：CoreAudio、0600 UDS + flock、poll stdin、statfs 挂载校验
├── voice-notifyd/              # 守护进程二进制（含 --check-route / --self-test-route / --check-health）
└── voice-notify-hook/          # 极简 Hook 二进制（opt-level="z" + LTO + strip）
```

保留 Python 的组件：`scripts/generate_cache.py`、`scripts/tts_worker.py`（可选实时合成）以及跨语言黑盒验证脚本 `scripts/verify_daemon.py`。

### 平台边界 Trait 与核心领域类型

五个边界 trait：`AudioRouteProbe`、`InMemoryAudioPlayer`、`IpcServer`/`IpcClient`、`StdinReader`、`BaseDirGuard`。核心类型在编译期消除非法状态：

```rust
pub enum MicGateState {
    Idle { active_capture_endpoints: usize },
    NoCaptureDevice,
    Busy { source: MicBusySource, detail: String },
    Unknown { code: i32, detail: String },
}

pub enum OutputTransport {
    Bluetooth { is_hands_free: bool },
    WiredHeadphones,
    UsbAudio,
    DisplayDigital,
    BuiltInSpeakers,
    VirtualOrUnknown(String),
}
```

线程与防漏音约束：

- **专用 MTA Audio Worker 线程**：顺序消费队列，负责 WASAPI 探测、内存 PCM 播放（`hound` 解码 WAV 后常驻内存）与 `IMMNotificationClient` 注册。
- **按 `output_device_id` 显式打开设备**：放行后通过 `IMMDeviceEnumerator::GetDevice(id)` 直接在目标耳机句柄上创建 `IAudioClient`，消除放行后到起播前的默认设备切换竞态。
- **双重看门狗**：渲染循环用 `WaitForMultipleObjects([abort_event, buffer_event], timeout = 60ms)`，设备拔出或默认输出变更在 0.4 ms 内中止，每 60 ms 同步复核一次麦克风门禁。
- **交互会话托管与无窗运行**：`voice-notifyd` 生产构建启用 `windows_subsystem = "windows"`（CLI 诊断子命令附加父控制台输出 JSON），通过 Task Scheduler 注册当前用户登录自启任务，监听 `PBT_APMRESUMEAUTOMATIC` 与 `WTS_SESSION_UNLOCK` 在休眠恢复后刷新 COM 句柄。

### 四套编程代理接线

- **Claude Code / Antigravity / Codex CLI**：各自 hook 配置调用 `voice-notify-hook.exe`，参数、stdin JSON 映射与抑制优先级与 `src/voice_notify_hook.swift` 逐条一致。
- **Pi / OMP**：在 `integrations/pi-voice-notify.ts` 与 `integrations/omp-voice-notify.ts` 增加 `process.platform === "win32"` 分支，默认解析 Named Pipe 地址，跳过 POSIX `lstatSync().isSocket()` 与 `process.getuid()`，直接走 `node:net` 80 ms 超时发送并静默失败。

---

## 分阶段迁移与验收路线

### Phase 1：跨平台 Core + 完整 Windows 实现

1. 落地 `voice-notify-core`、`voice-notify-platform::win`、`voice-notifyd`、`voice-notify-hook`。
2. 适配 `integrations/pi-voice-notify.ts`、`integrations/omp-voice-notify.ts` 与 Windows Task Scheduler 安装/状态/启停脚本。
3. 适配 `scripts/verify_daemon.py` 支持 Windows Named Pipe 客户端，跑通全部安全与并发回归用例（生产 `sim_route` 拒绝、重复实例 `ERROR_ACCESS_DENIED`、Win32 `GetSecurityInfo` SDDL 审计、JSONL 分片/半帧/超长帧、挂起 stdin、10 并发 `{}` Hook、Node.js Pi/OMP 实连）。
4. 实体硬件破坏性验收（需接入真实耳机与麦克风）：播报中途拔出耳机或切换默认输出到扬声器，确认外放物理零漏音；蓝牙切 HFP 与应用占用默认/非默认麦克风时确认门禁阻断且不触发系统麦克风隐私灯。

### Phase 2：补齐 macOS 适配层

1. 实现 `voice-notify-platform::macos`（CoreAudio 门禁、`AVAudioPlayer(data:)` 或 CoreAudio 内存播放、`0600` UDS + `flock` + inode 校验、`poll` 非阻塞 stdin、`/Volumes/<vol>` `statfs` 挂载校验）。
2. 在 Apple Silicon macOS 上跑通原 `scripts/verify_daemon.py` 全量回归（含 `tts_worker.py` 与 `0600` 权限审计）以及真实 AirPods/有线耳机路由验收。

### Phase 3：统一切换并删除 Swift 源码

1. 将 `Makefile` 与安装流程统一切换至 Cargo 构建产物。
2. 确认无残留调用方后，在同一变更波次中删除 `src/voice_notifyd.swift` 与 `src/voice_notify_hook.swift`。
