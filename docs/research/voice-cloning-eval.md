# 音色复刻路线与 Colab 离线生成调研（2026-12）

状态：**已定案**。决定日期 2026-12-25。

## 决定

静态播报池改用未微调的非蒸馏模型 `Aratako/Irodori-TTS-v5-Small`（RF 24 步）配合 3 段平稳单声区参考音频拼接（48.9 秒原始，29.1 秒有效干声），并在 Colab T4 上离线批量生成。不采用 GPT-SoVITS，不训练 LoRA，也不使用 Speaker Inversion。

原因：

- 此前在 [realtime-tts.md](./realtime-tts.md) 中观察到的发空与摩擦声，主因是 4 步 MeanFlow 蒸馏版（`Irodori-TTS-v5-Small-MF`），并非参考音频质量不足。切回非蒸馏 24 步 RF 基座后，三轮单盲听测的干净度从 3.50 提升到 4.63 至 5.00（5 分制）。
- 零样本 3 段平稳参考拼接（`B0_rf_concat49s`）在第二轮（10 句二选一）和第三轮（8 句四选一）盲听中均胜出。无论 29 秒探针 LoRA、10 分钟单声区正式 LoRA，还是 112.3 秒游戏台词长拼接，都未在听感上超过它。
- GPT-SoVITS（`v2ProPlus` 零样本与 `v4` LoRA）在同源语料和固定 24 句测试集上，综合听感与片假名稳定性均明显落后于 Irodori RF 路线。
- 在 Colab 标准 T4（1.32 CU/hr）上离线生成 160 条 24 步 RF 静态池，实测耗时约 7 至 10 分钟，算力消耗低于 0.3 CU，不占用本地 Apple Silicon GPU。

## 一手源码与前提核查

实验前直接核对了 `Aratako/Irodori-TTS`（commit `96a2195`）与 `RVC-Boss/GPT-SoVITS`（`main`）上游源码：

- **MeanFlow 权重不可用于微调。** `irodori_tts/training/checkpoint_init.py` 与 `initialization.py` 明确拒绝使用蒸馏权重（`Irodori-TTS-v5-Small-MF`）初始化 LoRA 或 Speaker Inversion。任何微调必须回退到非蒸馏基座 `Aratako/Irodori-TTS-v5-Small`。
- **参考音频上限与长度限制。** `Irodori-TTS` 支持 `ref_wavs` 多段拼接，上限为 120 秒（`ref_max_seconds: 120.0`）。单条训练样本不超过 60 秒（1500 DACVAE 帧）。
- **Speaker Inversion 跨权重偏移。** 用 RF 基座训出的 `.speaker.safetensors` 直接套用到 MeanFlow 推理时，实测中位基频从 335 Hz 掉至 288.5 Hz，CER 升至 3.64%，不能无损复用。
- **GPT-SoVITS 日语链路与环境约束。** `GPT-SoVITS` 依赖 `pyopenjtalk`（需 CMake/Cython 构建）且未解决 Apple Silicon MPS 上部分算子回退 CPU 的稳定性问题，维护与重抽成本显著高于已有的 Irodori 单栈。

## 实验设计与测试集

所有路线共享同一组 24 条固定日语测试句（8 条礼貌短提醒、10 条高密度片假名工具名提醒、6 条 60 至 100 字长摘要），每条使用固定随机种子（`101 + idx * 7`），不做挑优。

自动诊断仅用于排雷，不单独作为最终结论：

- 现有 `voice-notify` 声学门禁：`F0 >= 200 Hz`、`peak >= 0.08`、时长与语速边界。
- `kotoba-tech/kotoba-whisper-v2.0` 日语 CER 与 55 个片假名 IT 专词错读率。
- `microsoft/wavlm-base-plus-sv` 说话人嵌入余弦相似度（对照 3 段平静锚点均值向量，原声自相似为 0.9792）。

所有盲听样本均做 -18 dBFS 响度归一化、去标签乱序，并通过本地 `voice-notifyd --check-route` 耳机与麦克风门禁后播放。听感只来自一位听者。

## 第一阶段：9 路原型对比与前两轮盲听

### 原型自动诊断（12 句跨栈公共子集与 24 句全集）

在 12 句跨 Irodori 与 GPT-SoVITS 公共子集上（1.46 CU，Colab T4）：

| 路线 | 12 句 CER | 片假名错读（/23） | WavLM-SV 均值 / p10 | F0 中位 | T4 单句中位耗时 | 显存峰值 |
|---|---:|---:|---:|---:|---:|---:|
| `A_mf_single20s`（现役 MF 4 步） | 2.02% | 3 | 0.9578 / 0.9367 | 335.1 Hz | 0.39 s | 4.16 GB |
| `B1_mf_concat49s`（MF + 3 段拼接） | 2.40% | 0 | 0.9642 / 0.9461 | 336.1 Hz | 0.39 s | 4.19 GB |
| `B0_rf_concat49s`（RF 24 步 + 3 段拼接） | 1.95% | 3 | 0.9592 / 0.9348 | 337.1 Hz | 2.29 s | 4.17 GB |
| `B2_rf_spkinv_probe`（RF + 说话人反演） | 1.97% | 3 | 0.9739 / 0.9644 | 299.5 Hz | 2.27 s | 4.17 GB |
| `C_rf_lora_probe`（RF + 29 秒 LoRA 探针） | 2.36% | 4 | 0.9660 / 0.9456 | 327.5 Hz | 3.15 s | 4.40 GB |
| `D0_gsv_v2pp_zs`（GPT-SoVITS v2ProPlus 零样本） | 3.08% | 3 | 0.9494 / 0.9363 | 342.0 Hz | 2.31 s | 1.78 GB |
| `D0_gsv_v4_zs`（GPT-SoVITS v4 零样本） | 1.95% | 1 | 0.9304 / 0.9195 | 313.6 Hz | 2.23 s | 2.38 GB |
| `D2_gsv_v4_lora_probe`（GPT-SoVITS v4 LoRA） | 6.42% | 6 | 0.9625 / 0.9503 | 326.6 Hz | 2.39 s | 2.66 GB |

### 第一轮盲听（8 句 × 6 路，5 分制）

| 路线 | 综合均分 | 声线像真度 | 自然度/重音 | 干净度 |
|---|---:|---:|---:|---:|
| `C_rf_lora_probe` | 4.79 | 4.75 | 4.62 | 5.00 |
| `B2_rf_spkinv_probe` | 4.04 | 4.12 | 4.00 | 4.00 |
| `A_mf_single20s` | 3.88 | 4.12 | 4.00 | 3.50 |
| `B1_mf_concat49s` | 3.71 | 3.88 | 3.75 | 3.50 |
| `D0_gsv_v2pp_zs` | 3.08 | 3.25 | 3.00 | 3.00 |
| `D2_gsv_v4_lora_probe` | 1.88 | 2.25 | 1.62 | 1.75 |

结论：GPT-SoVITS、MeanFlow 拼接与 Speaker Inversion 全部出局。切回非蒸馏 24 步 RF 是画质跃升的主要来源。

### 第二轮消融盲听（10 句，`B0_rf_concat49s` vs `C_rf_lora_probe`）

结果为 `B0_rf_concat49s` 5 胜、`C_rf_lora_probe` 4 胜、1 平。`B0` 在短句（2/2）与长摘要（3/4）占优，`C` 在片假名难句（3/4）占优。由于探针 LoRA 仅使用 29 秒有效干声，有必要补充 10 分钟同声区语料做正式 LoRA 验证。

## 第二阶段：10 分钟单声区语料与正式 RF LoRA 验证

从同角色无损 44.1 kHz 日语语音库中拉取全部 79 条录音（原始 15.89 分钟，有效 9.15 分钟），自动过滤战斗喊叫键名、基频高于 460 Hz 的高亢片段以及与官方台词 ASR CER 大于 0.35 的失配片段，得到 48 条核心语料（原始 647.5 秒 / 10.79 分钟，有效干声 361.7 秒 / 6.03 分钟，F0 中位 389.4 Hz，最低 SNR 71.8 dB），并从中抽取 10 条平稳台词组成 112.3 秒长参考。

在 Colab T4 High-RAM（2.17 CU/hr）上用 `Irodori-TTS-v5-Small` 训练 300 步 LoRA（`r=16`, `alpha=32`, `dropout=0.05`, `bf16`, `batch_size=1`, `grad_accum=4`, `lr=1e-4` WSD 调度，训练耗时 21.81 分钟，全流程含清洗、评测与下载共耗 2.26 CU）。验证集 loss 在 step 100（约 9 epoch）降至最低 0.641，随后在 step 150、200、250、300 分别回升至 0.674、0.676、0.752、0.772，确认 step 300 已过拟合。

### 24 句全集自动诊断

| 路线 | QA 通过 | 24 句 CER | 片假名错读（/55） | WavLM-SV 均值 / p10 / std | F0 中位 | T4 单句中位耗时 |
|---|---:|---:|---:|---:|---:|---:|
| `A_mf_single20s` | 24/24 | 1.84% | 5 (9.1%) | 0.9543 / 0.9266 / 0.0217 | 335.1 Hz | 0.42 s |
| `B0_rf_concat49s` | 24/24 | 2.14% | 5 (9.1%) | 0.9546 / 0.9039 / 0.0279 | 339.0 Hz | 2.45 s |
| `C_rf_lora_probe` | 24/24 | 2.01% | 6 (10.9%) | 0.9702 / 0.9500 / 0.0141 | 322.8 Hz | 3.25 s |
| `B1_rf_ref120s`（零样本 112.3 秒） | 24/24 | 1.46% | 3 (5.5%) | 0.9658 / 0.9557 / 0.0210 | 368.1 Hz | 3.28 s |
| `C10_rf_lora_best`（step 100 + 3 段） | 24/24 | 2.28% | 4 (7.3%) | 0.9691 / 0.9499 / 0.0134 | 325.6 Hz | 3.88 s |
| `C10_rf_lora_best_ref120s`（step 100 + 112 秒） | 24/24 | 2.01% | 5 (9.1%) | 0.9660 / 0.9484 / 0.0164 | 357.1 Hz | 4.34 s |
| `C10_rf_lora_final`（step 300 过拟合） | 24/24 | 3.14% | 7 (12.7%) | 0.9698 / 0.9537 / 0.0129 | 327.5 Hz | 3.61 s |

### 第三轮盲听（8 句 × 4 路，5 分制）

| 路线 | 单组最佳 | 综合均分 | 声线像真度 | 自然度/重音 | 干净度 |
|---|---:|---:|---:|---:|---:|
| `B0_rf_concat49s`（未微调 RF + 3 段 48.9 秒） | 5 / 8 | 4.46 | 4.13 | 4.63 | 4.63 |
| `C10_rf_lora_best`（10 分钟 LoRA step 100 + 3 段） | 0 / 8 | 4.04 | 4.13 | 3.88 | 4.13 |
| `C10_rf_lora_best_ref120s`（10 分钟 LoRA + 112 秒） | 1 / 8 | 3.96 | 4.00 | 4.00 | 3.88 |
| `B1_rf_ref120s`（未微调 RF + 112.3 秒长参考） | 2 / 8 | 3.88 | 3.88 | 3.63 | 4.13 |

归因：游戏角色台词即便底噪极低、文本准确，依然包含角色扮演腔调、叹气与停顿习惯。将这些语料训进 LoRA（同时连带微调 `duration_predictor`）或拼进 112.3 秒长参考后，会压低客观 CER 或提升嵌入均值，但在代码通知场景下明显损害播报自然度与干净度，且像真度未超过精挑的 3 段平稳参考。

## Colab 算力成本与可用性实测

2026-12-25 实测 Google Colab Ultra（`subTier: 2`）：

- **实测费率**：CPU `0.08 CU/hr`，标准 T4 `1.32 CU/hr`，高内存 T4 `2.17 CU/hr`。
- **高端卡供给**：下午时段多次尝试分配 L4、A100、H100、G4 均返回 `503 Service Unavailable`，不能作为随时可用的实时或按需重抽依赖，但标准 T4 分配稳定（13 至 24 秒就绪）。
- **累计支出**：第一阶段 9 路原型（1.46 CU）+ 第二阶段 10 分钟清洗与正式 LoRA（2.26 CU）= 3.72 CU。
- **静态池生产成本**：见下节 160 条实际生产记录。

## 160 条静态池离线生成实测

2026-12-25 使用胜出路线 `B0_rf_concat49s`（`Aratako/Irodori-TTS-v5-Small` 非蒸馏 RF 24 步，`t_schedule_mode="nonuniform"`，`bf16`，3 段 48.9 秒平稳参考拼接，`duration_scale=1.10`，`seed = 101 + variant * 7`）在 Colab 标准 T4（`1.32 CU/hr`）上离线重生成全部 160 条固定提示词：

- **生成耗时与成本**：160 条首次合成 495.7 秒（8.26 分钟），加上全量 Kotoba-Whisper v2.0 ASR 筛查与定向三候选重抽，总 GPU 耗时 682.3 秒（11.37 分钟）。包含环境安装与分片下载，全流程实耗 **0.33 CU**，本地 GPU 零占用。
- **声学门禁一次通过率**：**160 / 160（100%）**，显著高于此前本地 MeanFlow 池约 78.8% 的一次合格率（曾重抽 34/160 条）。
- **声学分布**：中位基频 **347.0 Hz**（范围 302.0 至 419.8 Hz，贴合目标平静锚点 345 至 357 Hz），单条时长 1.72 至 5.08 秒（中位 2.86 秒），全部 48 kHz 无削波。
- **ASR 自动筛查与定向重抽**：首次合成全池平均 CER 为 2.52%，检出 9 条 CER 大于 14% 的条目。自动三候选重抽当场修复 5 条（含 `pi:stop#1`、`pi:stop#4`、`pi:needs_input#2`、`omp:stop#4`、`omp:notification#5`），全池最终平均 CER 降至 **1.97%**。余下 4 条中，`pi:permission_prompt#4` 为同音汉字识别差异（`操作` 与 `捜査`），`omp:stop#0`、`#1`、`#5` 为 Whisper 将 `オーエムピーの` 识别为 `OMの`。
- **原子发布与回退**：新池写入独立不可变目录 `cache/generations/20261225-rf24-concat49s/` 并原子替换 `manifest.json`，`voice-notifyd` 按 `mtime` 自动热重载，无需重启后台服务。旧 MeanFlow 池与 `manifest.mf-20261224.bak.json` 完整保留，单条拷贝命令即可回退。

## 复刻指南：如何少走弯路地制作自己的高质量静态池

如果你希望用自己录制的或已获明确授权的日语人声复刻这套播报池，可以跳过本调研中已经证伪的分支，直接按下面的路线执行。

### 1. 直接选用的默认路线

- **静态池模型**：非蒸馏 `Aratako/Irodori-TTS-v5-Small`（RF 24 步，`t_schedule_mode="nonuniform"`）+ `Aratako/Semantic-DACVAE-Japanese-32dim`。不要为了省时间用 4 步 MeanFlow 蒸馏版（`Irodori-TTS-v5-Small-MF`）生成静态池。
- **克隆方式**：纯零样本参考音频条件化，不训 LoRA，不做 Speaker Inversion。
- **生成地点**：在 Google Colab 标准 T4 上离线批量生成全部 160 条并拉回本机；如果你更愿意全离线在 Apple Silicon 本机生成，也可以在 `local.mk` 中把 `TTS_MODEL` 指向本地的 `Irodori-TTS-v5-Small/model.safetensors` 后执行 `make cache`（MPS `fp32` 可跑，只是速度明显慢于 T4 且长时间占用本地内存与 GPU）。
- **日常运行模式**：在 `local.mk` 中设置 `RUNTIME_TTS := 0` 并执行 `make install-agent`（或 `make disable-tts`），日常播报完全走内存中的 `manifest.json` 静态池，零 GPU 占用、零冷启动。只有在确实需要动态拼读项目名/工具名时，才额外为 `WORKER_MODEL` 配置 `Irodori-TTS-v5-Small-MF` 或 MLX 8-bit。

### 2. 参考音频选材与预处理（最影响最终听感）

- **少而稳优于长而杂**：挑选 **2 至 4 段**（总原始时长约 20 至 50 秒、有效干声 15 至 35 秒）语速平稳、情绪中性、声区一致的礼貌或叙述型语料。不要贪长塞入 100 秒以上带情绪起伏、喘息、叹气或角色扮演腔的片段。
- **基础声学体检**：确保参考音频无背景音乐与明显混响、无峰值削波（`peak < 0.99`）、底噪足够低，且几段参考的基频中位数接近（避免把高亢喊叫和低沉低语拼在一起）。
- **提前拼接成单条 WAV**：虽然 `Irodori-TTS` 支持 `ref_wavs` 列表（总上限 120 秒），但仓库的 `voices.json` 与 `scripts/generate_cache.py` 使用单个 `ref_wav` 路径计算缓存指纹。最省事的做法是提前把挑好的 2 至 4 段干声统一重采样为 48 kHz 单声道并拼成一条 WAV（段间可留约 0.2 至 0.3 秒静音），这样 Colab 离线生成、本机 `make cache` 与后续 `--reroll` 共享同一份输入。

### 3. Colab T4 离线批量生成与本机原子导入

1. **选卡与成本控制**：直接选用 **标准 T4**（`1.32 CU/hr`）。实测标准 T4 分配稳定（13 至 24 秒就绪），160 条生成加全量 ASR 筛查重抽总共约 11 分钟、实耗约 0.33 CU；不必排队等高频 `503` 的 L4/A100/H100。
2. **直接复用仓库脚本与词表**：在 Colab 中克隆本仓库（或上传 `scripts/tts_worker.py`），直接导入 `PHRASE_VARIANTS`、`measure_f0_and_normalize`、`MIN_F0_HZ`、`MIN_PEAK` 和 `cache_key`，不要手工抄写 160 条提示词或重写声学归一化逻辑。
3. **推理参数基线**：
   - 模型：`Aratako/Irodori-TTS-v5-Small` + `Aratako/Semantic-DACVAE-Japanese-32dim`
   - 精度与设备：CUDA `bf16`（T4 显存峰值约 4.2 GB；若环境不支持 `bf16` 可改用 `fp16`）
   - 采样：`num_steps=24`、`t_schedule_mode="nonuniform"`、`duration_scale=1.10`（按个人语速偏好微调）、固定种子 `101 + variant * 7`（失败时递增 `+1` 最多重试 4 次）
   - 声学门禁：必须满足 `F0 >= 200 Hz`、`peak >= 0.08`、`0.4 <= duration_s <= 12.0` 并经过峰值限幅；`voice-notifyd` 加载 `manifest.json` 时也会再次强制拦截 `f0_med_hz < 200` 的条目。
4. **全量 ASR 排雷 + 少量人工复听**：
   - 全部 160 条生成完成后，在同一台 T4 上用 `kotoba-tech/kotoba-whisper-v2.0` 跑一遍日文转写，计算每条与目标文本的 CER。
   - 对 `CER > 14%`（或明显吞字/多字）的条目自动换 3 个新种子重抽并择优，可自动修复大部分偶发错读。
   - 对自动重抽后 CER 仍偏高的少数条目**人工实听确认**——Whisper 常把同音汉字（如 `操作`/`捜査`）或片假名缩写（如 `オーエムピー` 识别成 `OM`）判成高 CER，实际听感往往正常，不要只看数字反复重抽。
5. **分片回传与本机原子发布**：
   - 如果通过代理或 `colab` CLI 回传几百 MB 的 WAV 压缩包，先排除无关大文件（如优化器状态 `trainer_state.pt`）并按约 **25 MB** 切分（`split -b 25m`），避免在 ~50 MB 处被代理截断。
   - 在本机将 WAV 解压到独立的不可变目录 `<base_dir>/cache/generations/<gen_id>/`（例如 `20261225-rf24-concat49s/`），将 `manifest.json` 中每条的 `wav` 路径改写为本机绝对路径（确保保留 `agent`、`event`、`variant`、`voice`、`lang`、`model`、`text`、`seed`、`fingerprint`、`duration_scale`、`wav`、`duration_s`、`sample_rate`、`f0_med_hz`、`peak` 字段）。
   - 先备份现有 `<base_dir>/cache/manifest.json` 为 `manifest.<old-tag>.bak.json`（`generate_cache.py` 清理旧目录时会自动保护所有 `manifest*.json` 引用的世代目录），再将新 manifest 写到同目录临时文件后用 `mv` / `os.replace` 原子覆盖 `manifest.json`。`voice-notifyd` 会按 `mtime` 自动热重载，无需重启守护进程。
6. **上线后的局部修音**：若日常使用中听出个别条目重音别扭，无需整池重做；本机有权重时直接跑 `scripts/generate_cache.py --reroll <agent:event#variant> --seed-offset 37`（或在 Colab 仅重抽对应键并合并进新世代目录）即可。

### 4. 可以直接跳过的弯路

| 常见直觉 | 实测结论与避坑原因 |
|---|---|
| “静态池也用 MeanFlow 4 步，生成更快” | MeanFlow 蒸馏正是声音发空与摩擦声的主因；切回非蒸馏 RF 24 步后干净度从 3.50 跳到 4.63–5.00，T4 生成全池也只需 ~10 分钟。 |
| “直接拿 MeanFlow 权重微调 LoRA 或做 Speaker Inversion” | `Irodori-TTS` 源码显式禁止用蒸馏权重初始化训练；即使在 RF 基座上训出 Speaker Inversion 嵌入，跨到 MF 推理时中位基频也会从 335 Hz 掉到 288.5 Hz 且 CER 升高。 |
| “凑 10 分钟语料训个 RF LoRA 或拼 100 秒长参考，音色一定更像” | 带戏剧腔、叹气与停顿习惯的台词语料会污染 `duration_predictor` 与韵律；实测 10 分钟正式 LoRA 与 112.3 秒长参考在盲听中均输给精挑的 48.9 秒平稳参考。 |
| “换 GPT-SoVITS 训小样本会不会更稳” | `v2ProPlus` 零样本（3.08/5）和 `v4` LoRA（1.88/5）在同源语料上均明显落后，且额外引入 `pyopenjtalk`（CMake/Cython）与 Apple Silicon MPS 兼容负担。 |
| “看 WavLM-SV 相似度和 Whisper CER 最低的路线直接定案” | 客观指标只适合排雷，不能替代人耳盲听。本轮中 `B1_rf_ref120s` 的 CER 最低、`C10_rf_lora_best` 的嵌入方差最小，但盲听都输给了 `B0_rf_concat49s`。 |
| “在 Colab 上必须抢 A100/H100/L4 才能做生成” | 高端卡下午时段高频 `503`，而 Irodori-TTS-v5-Small 推理显存峰值仅 ~4.2 GB，标准 T4 稳定、便宜且足够快。 |

### 5. 如果你要自己对比模型或参数

若你的目标语言、音色或上游版本与本调研不同，需要重新做小规模实验，建议沿用以下验证纪律以减少误判：

- **固定测试集与固定种子**：准备 15 至 25 条覆盖短提醒、高密度片假名/专有名词和长句的固定测试句，每条绑定固定种子，不做挑优。
- **先自动排雷，再单盲听测**：先用声学门禁 + ASR 排除明显崩溃的路线；对进入决赛的 2 至 4 条路线，统一做 **-18 dBFS 响度归一化**、去标签、乱序后盲听打分（分别记声线像真度、自然度/重音、干净度），避免“声音更大就觉得更好听”的响度偏差。
