# 项目路径地图

## 开发入口

- `MiniEngine/SceneViewer/SceneViewer.slnx`：大型场景查看器入口；构建和启动方法见 [SceneViewer 说明](MiniEngine/SceneViewer/README.md)。
- `MiniEngine/ModelViewer/ModelViewer.slnx`：模型查看示例入口；基础用法见 [MiniEngine 说明](MiniEngine/readme.md)。

## 目录职责

| 路径 | 职责 |
| --- | --- |
| `MiniEngine/Core/` | DirectX 12 基础设施、资源与命令管理、输入、相机、性能统计和基础着色器。 |
| `MiniEngine/Model/` | 模型与 glTF 加载、材质、场景渲染和相关着色器。 |
| `MiniEngine/SceneViewer/` | 大型场景查看器、自由飞行交互和性能面板。 |
| `MiniEngine/ModelViewer/` | 模型查看示例及其自带场景和环境贴图。 |
| `MiniEngine/ModelConverter/`、`MiniEngine/Tools/` | 模型转换、字体生成和项目模板等辅助工具。 |
| `MiniEngine/PropertySheets/` | MiniEngine 共用的 MSBuild 编译与着色器设置。 |
| `Libraries/` | 仓库中的 DirectX 辅助库源码，是否使用取决于具体项目引用。 |
| `Packages/` | 由 NuGet 提供的本地依赖包；MiniEngine 项目包含对该目录的相对引用。 |
| `vcpkg/` | 共用的 MSBuild 依赖集成配置；仓库根目录的 `vcpkg.json` 定义依赖。 |
| `Assets/Bistro/` | Bistro 场景的源资源、加载资源和转换工具；来源与转换约束见 [资源说明](Assets/Bistro/README.md)。 |
| `Samples/`、`TechniqueDemos/`、`Tools/` | 仓库其他 DirectX 示例、技术演示和工具。 |
| `memory/` | 项目长期规则和事实的完整记忆。 |
| `docs/` | 技术设计文档；`docs/adr/` 保存架构取舍、决策状态和取代关系。 |
| `tmp/`、`outputs/` | 临时工作资料与需保留的非客户端成果；存放规则见 `AGENTS.md`。 |

## 外部工具定位

- Visual Studio 安装定位：`C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe`；通过它查找 MSBuild，避免绑定具体编译器版本。
- vcpkg 工具：优先使用 `VCPKG_ROOT`，否则由构建配置定位 Visual Studio 安装目录下的 `VC\vcpkg\`；仓库内的 `vcpkg/` 仅存放集成配置。
- Windows SDK：`C:\Program Files (x86)\Windows Kits\10\`，由项目设置选择 SDK 和着色器编译工具。
- Nsight Graphics：本机安装于 `C:\Program Files\NVIDIA Corporation\Nsight Graphics 2026.3.1\`；`host/windows-desktop-nomad-x64/` 为帧捕获、GPU Trace 和回放命令行工具入口。
