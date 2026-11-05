---
name: repository-layout
description: 保留完整仓库作为项目根目录，并以 MiniEngine 为主要开发区域。
metadata:
  type: rule
---

# 项目根目录与开发范围

## 规则与事实

项目根目录为 `C:\repos\DirectX-Graphics-Samples`，主要在 `MiniEngine/` 开发。保留现有目录结构，不将 `MiniEngine/` 独立作为项目根目录，也不迁移依赖。

## Why

这是用户明确选择的开发范围。MiniEngine 的构建配置引用仓库根目录的 NuGet 包和 vcpkg 配置，SceneViewer 也使用仓库中的 Bistro 资源；保留结构可维持这些相对路径。

## How to apply

以仓库根目录解析项目路径，通过 `PATH.md` 定位开发入口和依赖。修改项目引用或资源路径前核对现有关系；仅在用户明确要求改变布局时进行拆分或迁移。
