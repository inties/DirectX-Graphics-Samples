---
name: nsight-trace
description: Capture and analyze a live Windows DX12 game's CPU/GPU performance over a selected time interval with Nsight, preserve native traces, and generate an offline evidence report. Use for interactive performance capture, repeated captures, or analysis of this skill's existing results.
---

# Nsight 性能采集

交付实际采集的数据、可离线浏览的 HTML 报告，以及能用对应版本 Nsight 打开的原生文件。游戏内容由使用者决定；技能只负责接入、采集、校验与分析。

## 采集前的交互

从用户请求和运行环境中提取信息，只询问尚未确定且会改变采集行为的选项。独立问题一起询问，并给出建议。

- 分析目的：常规卡顿诊断（推荐）、CPU 函数热点、GPU 硬件瓶颈。常规诊断使用 Systems；GPU 硬件瓶颈使用独立的 Graphics GPU Trace。
- 目标：运行中的 PID，或程序、参数及工作目录。先用 `trace.py list` 发现候选；只有多个合理候选时才让用户选择。PID 必须配合进程路径与创建时间确认。
- 时间：立即开始，或准备后触发；指定持续时间，或主动停止。启动游戏后通常使用 `--wait-start`，让用户进入要分析的片段后再开始。
- 符号：默认先保存采样，避免符号解析延迟原生文件收尾。需要 CPU 函数名称时，说明解析成本并选择 `--resolve-symbols`；没有符号不虚构函数归因。

请求已包含以上信息时直接执行。工具路径、版本、GPU、权限、数据是否有效由脚本检查，不要求用户选择底层计数器或拼写命令。

## 固定入口

所有路径基于本技能目录。使用 Python 3.10+，仅需标准库。工具支持 Windows x64 / DX12，正式验收版本和条件见 [指标与兼容性](references/metrics.md)。

```text
python scripts/trace.py doctor
python scripts/trace.py list
python scripts/trace.py run --pid <PID> --duration 60 --elevate
python scripts/trace.py run --exe <EXE> --cwd <CWD> --app-arg=<ARG> --duration 60 --wait-start --elevate
python scripts/trace.py run --pid <PID> --manual-stop --elevate
python scripts/trace.py start <采集目录>
python scripts/trace.py stop <采集目录>
python scripts/trace.py status <采集目录>
python scripts/trace.py open <采集目录>
python scripts/report.py <已有采集目录>
```

`--app-arg` 每项传递一个参数；以 `-` 开头的值使用 `--app-arg=-model` 形式，路径作为下一项传入。参数由 Python 数组传给工具，不使用 shell 字符串。

`run --elevate` 请求 Windows 正常管理员提权后启动独立采集进程，返回的是“已启动”，并非“采集成功”。读取输出中的采集目录，等待 `capture.json` 到达 `complete` 或 `failed`。脚本自行控制计时、停止和导出，聊天中断后不能依靠模型补发停止操作。

`ready` 表示工具会话已准备好，不表示游戏已加载完成。使用者准备后调用 `start`。`--duration` 从开始命令成功返回后计时，实际覆盖范围最终以 trace 中的记录为准。

在当前项目下运行，最终成果默认进入 `outputs/nsight/<采集ID>/`，临时数据进入 `tmp/nsight-trace/<采集ID>/`。使用 `--output-root` 和 `--work-root` 指定其他项目的明确路径。每次采集目录唯一；保留原生报告，不覆盖既有结果。

## Systems 采集

固定预设包括 DX12 API 与标记、批次级 GPU 执行、同步等待、CPU 调度和 100 Hz 调用栈采样。需要更细 CPU 采样时使用 `--sampling-hz 1000` 并在汇报中注明。

- 启动方式使用工具预接入。附加方式使用 Windows 系统级采集；原生文件可包含其他进程，分析按目标 PID 筛选。
- 附加图形进程需要目标窗口获得焦点。准备阶段说明这一条件；不要未经授权操纵游戏。没有目标图形事件必须判定为接入失败。
- `--duration` 支持 0–300 秒之间的正数；主动停止也有 300 秒缓冲保护上限。达到保护上限时报告必须标注。更长连续采集不冒充已验证能力，另行评估分段及缺口。
- 正常停止保留游戏运行。只清理本次工具会话，不能按进程名批量结束其他采集或游戏。
- Windows 采集需要管理员令牌；受沙箱限制时使用经过授权的外部执行，并让脚本正常提权。UAC 被拒绝时明确说明，不绕过 Windows 权限机制。
- 启动使用基本 Windows 环境，避免把代理进程的凭据和调试环境嵌入原生报告。依赖特殊启动器或环境的游戏优先选择附加；不要静默修改游戏所需环境。

## GPU 硬件深入采集

```text
python scripts/trace.py run --backend graphics --exe <EXE> --cwd <CWD> --app-arg=<ARG> --duration 1 --delay 15 --elevate
python scripts/trace.py run --backend graphics --exe <EXE> --duration 1 --hotkey --elevate
```

此模式保留 `.ngfx-gputrace` 和实际导出的阶段表。`--hotkey` 使用工具的目标应用采集热键；外部 `start.request` 不是 NGFX SDK 触发，不能把两者混用。

Graphics 附加要求目标预先注入或初始化；普通已运行进程不能保证直接获得深度 GPU 数据。遇到同名适配器 LUID 不匹配，只有在日志明确提示且当前版本支持时使用 `--redirect-adapter`，记录该环境变更。

阶段表不证明完整时间覆盖，也不能代替逐 Draw 数据。原生 GPU Trace 的实际覆盖与逐绘制信息需要在 Nsight 中核对；自动报告必须保留该限制。MCP 为可选分析入口，不是采集依赖。

## 校验与汇报

先读取 `capture.json` 和 `analysis.json`，再给出结论。`state=complete` 仅表示流水线结束，还要检查 `quality.status`。

- 检查原生文件可被官方导出器解析、目标 PID 正确、记录范围满足要求、CPU 样本与调度事件存在、GPU 执行事件存在。
- 实际丢弃、丢失或缓冲溢出诊断不能忽略。工具的模糊完整性警告作为限制保留；缺失的采集源不能填零。
- 区分原生解析验证和 GUI 打开验证。只有实际在对应 Nsight 中观察到加载结果，才能声称已完成 GUI 打开验收。
- 采集失败保留已有文件、错误原因与日志；重新采集产生新的 ID。不要把后来的运行当作先前错过的片段。

对话按“结论、关键证据与时间范围、影响和限制、报告与原生文件链接”的顺序回复。报告里的结论需要能定位到同一个原生文件及时间区间。符号缺失时只报告已有地址、模块和采样占比。

HTML 提供质量状态、全段时间线、异常片段、CPU 热点、GPU 队列与阶段、原生 trace 入口。使用匹配版本的 `trace.py open` 打开原生报告，不依赖系统文件关联是否指向旧版 Nsight。
