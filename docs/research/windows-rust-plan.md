# Windows 移植与 Rust 重写方案

状态：**暂停，等待 Windows 真机环境**。修订日期：2026-12-25，初稿日期：2026-12-24。

恢复工作时先做「Phase 0：真机实验」。实验通过之前不写生产代码。方案和原型都保留在 `docs/windows-rust-plan` 分支。

## 目标与范围

目标是让 `voice-notify` 在 Windows 上播报，同时保留现有的安全行为：只在耳机上出声，麦克风被占用或状态不明时不出声。

已确认的范围：

- 第一阶段只播放预生成的静态语音，不做实时合成。
- 守护进程在后台静默运行，用命令行查询状态，不做系统托盘。
- 接入 Claude Code、Antigravity（`agy`）、Codex CLI、Pi 和 OMP。
- Windows 默认数据目录是 `%LOCALAPPDATA%\voice-notify`，可用 `VOICE_NOTIFY_BASE_DIR` 或 `~/.config/voice-notify/base_dir` 覆盖。
- 核心逻辑用 Rust 编写，并为 macOS 留出复用的可能。是否替换 macOS 的 Swift 版，等 Windows 版稳定后单独决定。

## 恢复前待确认

**没有麦克风的 Windows 电脑是否放行播报？** 本方案暂按放行设计，条件是系统枚举成功，并且明确返回零个活跃捕获端点。枚举失败仍然阻断。

macOS 的规则不变：缺少默认输入设备时返回 `unknown` 并阻断。如果用户不同意在 Windows 上放宽，台式机必须接麦克风才能播报。

## 必须保持的行为

以 `src/voice_notifyd.swift` 和 `src/voice_notify_hook.swift` 为准，Rust 版逐条复刻：

- **四次路由检查。** 选取语音前、选取语音后、解码后即将播放前，以及播放期间约每 60 ms 一次。播放前的最后一次检查同时复查 60 秒过期时间和退出状态。
- **队列。** 上限 5 条。队列满时找出优先级最低、同级中最旧的一条。新事件的优先级高于或等于它时替换，并回滚被替换事件的去重记录。否则丢弃新事件。
- **去重。** 沿用现有各事件的时间窗口。带工具名的授权请求和不带工具名的后续通知共用一个去重键。
- **模拟路由。** 生产模式拒绝 `sim_route` 和 `sim_route_post`。测试模式允许，但强制 `dry_run`。
- **音频质量。** 加载语音清单时拒绝 `f0_med_hz` 低于 200 的条目。
- **协议。** 请求是一行 JSON，上限 16 KB。服务端单连接时限 500 ms，最多同时处理 32 个连接。
- **Hook。** 总时限 80 ms，其中读取 stdin 最多 40 ms，输入上限 1 MB。始终退出 `0`，带 `--emit-empty-json` 时始终输出 `{}`。

## Windows 设计

### 输出设备放行表

下表是待 Phase 0 验证的初始规则。没有列出的组合、读不到的属性和未知值一律阻断。

| 设备类型 | `FormFactor` | 其他条件 | 结果 |
|---|---|---|---|
| 主板或声卡耳机口 | 3（Headphones）、5（Headset） | 插孔报告已连接 | 放行 |
| USB 耳机 | 3、5 | 名称非空，且不含扬声器关键词 | 放行 |
| USB 声卡 | 1（Speakers）、2（LineLevel） | 名称非空，且不含扬声器关键词 | 放行，与 macOS 规则一致 |
| 蓝牙耳机 | 3、5 | 名称不含扬声器关键词 | 放行 |
| 蓝牙设备 | 1 | 无 | 先阻断，由实验 E1 决定 |
| 主板或声卡扬声器 | 1 | 无 | 阻断 |
| 显示器、S/PDIF、网络和虚拟设备 | 0、8、9、10 | 无 | 阻断 |

扬声器关键词只匹配 `PKEY_DeviceInterface_FriendlyName`。`PKEY_Device_FriendlyName` 会带上端点类型前缀，例如实测的 `扬声器 (Realtek(R) Audio)`，用它匹配可能误拦 USB 声卡。

有些笔记本的耳机和扬声器可能共用一个端点。这类端点按上表会被当作扬声器阻断。绑定设备 ID 防不住同一端点内部的切换，所以在实验 E1 找到可靠的判断方法之前不放行。

### 麦克风检查

麦克风状态只有四种，字段不重复表达同一件事：

```rust
pub enum MicState {
    Idle,             // 至少一个活跃捕获端点，且全部空闲
    NoCaptureDevice,  // 枚举成功，活跃端点数为零
    Busy,
    Unknown(i32),     // 任何枚举或读取失败
}
```

- 主检查用 `EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)` 列出全部活跃捕获端点，再用 `IAudioSessionManager2` 读取会话状态。任一会话处于活跃状态即为 `Busy`。
- `CapabilityAccessManager` 注册表是候选的补充检查。应用崩溃后可能残留占用记录，导致长期静音。只有实验 E2 证明它能发现主检查漏掉的占用，并且残留可以识别时才采用。
- 任何一步读取失败都返回 `Unknown`，包括读取单个会话或注册表子项。原型 `audio-probe` 会忽略部分失败，这种写法不能带进生产代码。

### 播放与中断

播放直接调用 WASAPI 共享模式，因为需要绑定具体设备并监听设备变化。启动顺序固定如下：

1. 注册 `IMMNotificationClient`。
2. 把已放行的设备 ID 解析成 `IMMDevice`，解码 WAV 并准备好缓冲区。
3. 做最后一次路由、过期时间和退出状态检查。
4. 开始播放。

渲染和检查分属两个线程：

- **渲染线程**只填充音频并等待停止事件，启用 MMCSS。它不调用设备枚举，也不读注册表。
- **检查线程**按自己的单调时钟约每 60 ms 检查一次路由和麦克风。不通过时触发停止事件，通过时更新“最近通过时间”。
- 渲染线程每次被唤醒时查看“最近通过时间”。超过 250 ms 没有更新就停止播放，防止检查线程卡住后继续出声。250 ms 是暂定值，由实验 E3 校准。
- 绑定的设备失效，或默认输出改变时，设备通知直接触发停止事件。无关设备的变化不打断播放。

不能用 `WaitForMultipleObjects` 的 60 ms 超时来触发检查。缓冲事件约每 10 ms 到来一次，正常播放时等待不会超时。

现有 160 条语音都是 48 kHz、单声道、16 位 PCM。初始化时使用 `AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM` 和 `AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY`，让系统转换成设备格式。播完后先等缓冲区排空再停止，避免截掉句尾。

每次播报重新获取设备对象，不跨事件缓存。这样不需要监听休眠和解锁，也不需要隐藏窗口与消息循环。

### 进程间通信

使用 Named Pipe。守护进程的启动步骤如下：

1. 独占锁定 `<base_dir>\.notifyd.lock`。锁定失败说明已有实例，直接退出。锁的范围与 macOS 一致，按数据目录区分。
2. 生成带 128 位随机数的管道名，用 `FILE_FLAG_FIRST_PIPE_INSTANCE`、`PIPE_REJECT_REMOTE_CLIENTS` 和仅限当前用户的 DACL 创建管道。
3. 把管道名写入 `<base_dir>\notify.pipe`，先写临时文件再替换。

客户端读取 `notify.pipe` 得到管道名。Hook 的 `--sock` 和环境变量 `VOICE_NOTIFY_SOCK` 仍可直接指定。用文件传递名字有两个原因：

- Pi 和 OMP 扩展运行在 Node 里，标准库拿不到用户 SID，无法自行推算按 SID 生成的名字。
- 随机名字无法提前抢占。`FILE_FLAG_FIRST_PIPE_INSTANCE` 只能让后创建的一方失败，挡不住别人先占用固定名字。

剩余风险是守护进程崩溃后，其他用户用同名管道冒充它，直到新实例写入新名字。Hook 连接时设置 `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION`，限制服务端借用客户端身份。连接后核对管道所有者，不是当前用户就放弃发送。Node 扩展做不到这项核对，接受该窗口期。

客户端和服务端的连接、读取和写入都用带截止时间的异步 I/O（`FILE_FLAG_OVERLAPPED`），超时后取消。原型用的是同步读写，对方不回复时会一直阻塞。

### Hook 的 stdin

用 `GetFileType` 区分输入类型，管道用 `PeekNamedPipe` 轮询，不另开读取线程。事件映射和抑制规则与 Swift 版一致，包括 `VOICE_NOTIFY_SUMMARY=1` 的处理。

### 时钟

过期和去重必须计入休眠时间，否则唤醒后会播放旧消息。Rust 的 `Instant` 在 macOS 上使用 `CLOCK_UPTIME_RAW`，不计休眠时间。Windows 用 `GetTickCount64`，macOS 用 `CLOCK_MONOTONIC`。80 ms 这类短时限可以继续用 `Instant`。

### 静态语音的分发

语音继续在 macOS 上生成。`scripts/generate_cache.py` 会导入依赖 `fcntl` 的 `tts_worker.py`，不能直接在 Windows 上运行。现有清单里的 `wav` 又全是 macOS 绝对路径，所以需要一个导出步骤：

1. 新增一个导出脚本，复制清单引用的 WAV，并把清单中的 `wav` 改成相对路径。
2. 用户把导出目录复制到 Windows 的 `<base_dir>\cache`。
3. Rust 加载清单时，以清单所在目录为基准解析相对路径，同时继续接受绝对路径。

语音文件不提交到仓库。

### 代码组织

一个 crate 包含一个库和两个程序，平台差异用 `#[cfg]` 模块隔离：

```text
src/
├── lib.rs
├── protocol.rs      # 请求解析与长度限制
├── route.rs         # 路由判断纯函数
├── queue.rs         # 队列、去重与过期
├── manifest.rs      # 清单加载与轮播
├── hook_map.rs      # 事件映射
├── log.rs           # 5 MB 轮转日志
├── platform/
│   ├── mod.rs       # 用 #[cfg] 选择实现
│   └── windows.rs   # 音频、管道、stdin 与文件锁
└── bin/
    ├── voice-notifyd.rs
    └── voice-notify-hook.rs
```

每个平台在编译时只有一套实现，因此不定义平台 trait。第一阶段没有实时合成，也不写空的 TTS 客户端。带 `project`、`tool` 或 `text` 的请求按现有回退规则播放静态语音。

### 后台运行

通过 Task Scheduler 在当前用户登录时启动，失败后重启，不显示控制台窗口。不能用 Windows Service，因为 Session 0 访问不到用户的音频会话。

## 已有原型的结论与局限

原型和原始结果在 [windows-rust-spikes](windows-rust-spikes/)。测试环境是 Windows 10.0.26300、Intel Core i5-10600KF（12 逻辑核）和 Rust 1.99.1，基线负载约 57%。测试机只有显示器音频输出，没有活跃麦克风，也没有连接耳机。

### 可以采信的结论

- 没有麦克风时，查询默认捕获设备必然返回 `0x80070490`，30 次全部如此。枚举活跃端点能正常返回零个。
- `FormFactor` 能区分测试机上的显示器输出（9）、前置耳机口（3）和扬声器（1）。后两者当时没有插入设备。
- Named Pipe 能被 Rust、Node.js 18 和 Python 3.11 标准库直接连接，重复创建时返回错误 5，强杀后可以立即重建。
- 同一台机器上，Node.js 18 连接 `AF_UNIX` 报 `EACCES`，Python 3.11 标准库没有 `socket.AF_UNIX`。
- 服务端正常回复时，Hook 端到端 p50 为 13.07 ms，p95 为 14.65 ms（20 次）。其中进程内只占 0.30 ms，其余是进程启动和退出。
- stdin 不关闭时，`PeekNamedPipe` 方式的端到端最长耗时为 60.17 ms（10 次）。
- 10 个 Hook 并发时全部送达，最长 37.36 ms。

### 不能外推的数据

| 数据 | 实际测到的内容 | 没有覆盖的内容 |
|---|---|---|
| 会话检查 p50 2.83 ms，注册表检查 p50 2.25 ms | 零个活跃麦克风时的耗时 | 有麦克风时的耗时、占用能否识别、隐私图标是否出现 |
| 直接 WASAPI 停止耗时 0.32 至 0.53 ms | 程序自己发出停止信号到 `Stop()` 和 `Reset()` 返回 | 真实拔插、切换默认输出，以及系统通知的延迟 |
| `cpal` 0.17.3 满载停止耗时 16.32 至 87.92 ms | 普通线程调用 `pause()`，再等待音频线程退出 | 与上一行起止点不同，不能算倍数 |
| 管道 DACL 读回 `D:P(A;;FA;;;LA)` | 权限只给当前账户。`LA` 是内置 Administrator，说明测试用的是该账户 | 标准用户能否正常运行，其他用户是否被拒绝 |
| 播放实验 | 静音帧 | 真实语音、格式转换和句尾是否完整 |

初稿称 `cpal` 的音频线程没有提高优先级，这不准确。0.17.3 默认会设置 `THREAD_PRIORITY_TIME_CRITICAL`，启用 `audio_thread_priority` 功能后还会申请实时优先级。不选 `cpal` 的理由是它没有监听设备变化，与上面的耗时对比无关。

DACL 的读回结果没有保存到 `results/`，恢复后需要在标准用户下重测并存档。

## Phase 0：真机实验

需要一台 Windows 电脑，用标准用户账户登录，并准备有线耳机、USB 耳机或声卡、蓝牙耳机、一个麦克风和第二个用户账户。最好另有一台耳机与扬声器共用插孔的笔记本。

先按下面的要求改原型，再做实验。每项都保存原始输出，包括失败的轮次。表中的时间上限是暂定值。

| 编号 | 操作 | 通过标准 | 不通过时 |
|---|---|---|---|
| E1 设备识别 | 逐一连接各类耳机和音箱，记录 `FormFactor`、枚举器名称、两种显示名和插孔状态。笔记本对比插拔前后的结果 | 所有耳机放行，所有音箱阻断 | 改放行表。无法区分的类型保持阻断 |
| E2 麦克风 | 分别用默认和非默认麦克风录音，再测蓝牙通话、独占模式、立体声混音和录音程序被强杀 | 每次占用都识别为 `Busy`，正常结束后恢复 `Idle`，检查本身不触发隐私图标 | 调整检查组合。仍有漏检就暂停项目 |
| E3 播放中断 | 播放真实语音时拔耳机、断开蓝牙、切换默认输出、打开麦克风。空闲和满载各 10 次，并用外部录音检查扬声器 | 扬声器没有任何语音，事件发生后 100 ms 内停止，正常播放时句尾完整 | 改中断设计。仍会外放就暂停项目 |
| E4 管道权限 | 标准用户运行守护进程，再用第二个用户连接，并尝试抢占管道名 | 本人能用，第二个用户被拒绝，无法提前抢占 | 改管道创建和核对方式 |
| E5 Hook 时限 | 服务端接受连接后不读、不回复，或只回复半行。再通过 Claude Code、`agy` 和 Codex 实际触发，并测试 600 KB 输入 | 进程内不超过 80 ms，退出码为 `0`，600 KB 输入能送达 | 改 I/O 实现，不放宽时限 |
| E6 后台启动 | 用 Task Scheduler 登录启动，再测锁屏、休眠和唤醒 | 无窗口，唤醒后仍能播报，休眠前的过期消息不播 | 改启动方式或时钟 |

E1、E2 和 E3 决定项目是否继续，应先做。E4、E5 和 E6 可以并行。

## 后续阶段

### Phase 1：最小 Windows 版

前提是 Phase 0 通过，并已确认无麦克风时的规则。

1. 实现纯逻辑模块和单元测试，再实现 `platform/windows.rs` 与两个程序。
2. 实现语音导出脚本，以及 Task Scheduler 的安装、状态、启动和停止命令。
3. 给 Pi 和 OMP 扩展增加 `win32` 分支：读取 `notify.pipe`，跳过 `lstatSync().isSocket()` 和用户 ID 检查，保留 80 ms 超时。
4. 让 `scripts/verify_daemon.py` 支持 Windows，并按下表调整用例。
5. 用生产程序重跑 E1 至 E6，全部通过才算完成。

| 现有用例 | Windows 上的处理 |
|---|---|
| 队列、去重、模拟路由、清单重载、事件映射和并发 Hook | 原样保留，只换连接方式 |
| `0600` 权限和 `flock` | 改为检查管道 DACL 和锁文件 |
| 半帧后关闭写端，期待 `incomplete_frame` | Named Pipe 不能只关闭写端。改为两项：发半帧后保持连接，期待 `timeout`。发半帧后断开，再确认服务仍能响应 `ping` |
| `tts_worker.py`、`launchd` 和 `/Volumes` 相关用例 | 只在 macOS 上运行 |
| 服务端不回复 | 新增 |

### Phase 2：决定是否替换 macOS 版

Windows 版稳定使用后，由用户单独决定。Swift 版目前可用。替换的收益是少维护一套代码，代价是重新验证全部音频门禁。选择不替换时，两套实现共用 `scripts/verify_daemon.py` 作为行为标准。

决定替换后，必须先完成以下各项，再在同一次变更中删除 Swift 源码并切换 `Makefile`：

1. 实现 `platform/macos.rs`，包括 CoreAudio 检查、内存播放、`0600` socket、`flock`、inode 核对、socket 自检退出和 `/Volumes` 挂载检查。
2. 实现 TTS 客户端，行为与 Swift 版的 `requestRuntimeTTS` 一致，包括超时和 F0 检查。
3. 在 macOS 上通过完整的 `make test`，并用 AirPods 和有线耳机做真机验收。
