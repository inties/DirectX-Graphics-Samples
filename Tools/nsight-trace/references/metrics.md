# 数据口径与工具边界

## 环境与数据源

采集面向 Windows x64 / DX12。Python 使用标准库，Systems 从 NVIDIA 安装目录或个人 `.codex/tools/nsight-systems-*` 目录发现，也支持 `--tool` 显式路径。

正式验收状态以技能交付时的实际验证记录为准。开发中确认旧 Systems 2024.6.2 在本机当前驱动下会丢弃 DX12 GPU 时间戳；有 CPU/WDDM 数据并不代表 GPU 执行事件存在。优先使用经过真实验收的 Systems 版本，不把旧版 CLI 返回零当作兼容性证明。

## 时间与指标

- 原生 `DIAGNOSTIC_EVENT` 中的 Profiling started/stopped 定义记录区间，保留其纳秒时间原点。进程事件自身的起止时间用于检查有效覆盖，不用脚本运行总时长代替。
- `DX12_API` 为主机 API 事件，`DX12_WORKLOAD` 为 GPU 执行事件，不能混淆两者。队列由原生上下文标识定位，同队列区间求并集，跨队列不直接相加。
- CPU 调度区间来自 `SCHED_EVENTS` 的线程切入、切出事件。CPU 采样来自 `COMPOSITE_EVENTS` 与 `SAMPLING_CALLCHAINS`。一个样本包含多个栈帧，inclusive 样本占比不能相加。
- 帧间隔来自选定窗口的相邻 Present 事件；优先采用工具已记录的 Present，再采用对应 DxgKrnl/DXGI ETW 事件。注明来源，不能当作实际显示延迟。没有有效边界时不生成帧耗时百分位。
- GPU 阶段有嵌套关系，不直接相加。硬件采样属于设备级观测，可能受其他 GPU 进程影响。
- 图表概览允许按时间分箱，但统计基于完整归一化事件。空闲区间与采集缺失不同；不能因为没有事件就判断为丢帧。

## 质量结果

- `passed`：必要数据、目标和覆盖检查通过，未发现相关限制。
- `limited`：必要数据可用，但工具报告潜在完整性问题、符号或帧边界不足等限制。
- `failed`：缺少必要 CPU/GPU 数据，覆盖不足，原生报告无法导出，或明确出现丢弃、丢失和溢出。

模糊的 “Not all ... might have been collected” 不等同于已测得丢失计数，作为限制显示。明确的 discarded/lost/dropped/overflow 诊断属于失败。仅检查当前目标和全局相关诊断，其他进程没有使用 DX12/NVTX 不应污染本次目标结论。

## 原生文件与可追溯性

Systems 原生文件为 `.nsys-rep`，Graphics GPU Trace 为 `.ngfx-gputrace`。SQLite 是派生数据，不能代替原生文件。保留工具版本、构建哈希、进程路径与创建时间、采集参数、时间范围和诊断。原生数据不改写。

符号解析可能需要额外时间；Windows 默认先保留原始采样。用匹配的程序与 PDB 在 Nsight 中继续解析。需要源码级定位时，应保留匹配构建和符号，不能只留下会被清理的临时路径。

## 官方参考

- [Systems CLI 与 Windows 附加](https://docs.nvidia.com/nsight-systems/UserGuide/)
- [GPU Trace 的内存与时间范围](https://docs.nvidia.com/nsight-graphics/UserGuide/gpu-trace-overview.html)
- [NGFX SDK 注入和附加条件](https://docs.nvidia.com/nsight-graphics/UserGuide/sdk.html)

解析器的帧边界来源与表选择对照 NVIDIA 随 Systems 分发的 `gfx_hotspot/nsys_cpu_stats/nsysrep_loader.py`；使用实际导出 schema，不推测事件枚举编号。
