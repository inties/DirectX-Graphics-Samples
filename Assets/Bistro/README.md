# Bistro 场景资源

源资源来自 [zeux/niagara_bistro](https://github.com/zeux/niagara_bistro)，固定版本为
`2bdb6a410f8ebd475d3737e7c8e038ed2b00b02e`。它是 NVIDIA 示例中 Amazon Lumberyard
Bistro 的 glTF 版本，包含室内、室外和动画。原始资产来源及署名许可见
[NVIDIA ORCA](https://developer.nvidia.com/orca/amazon-lumberyard-bistro)，原始资产采用 CC BY 4.0。
下载时保留该仓库的 README 和 LICENSE。

## 目录与转换

- `source/`：完整源资源，保持原样；可将上述固定版本的仓库归档解压到此目录。
- `prepared/`：供 MiniEngine 加载的 glTF 和 BC7 DDS 贴图；几何及动画仍引用 `source/` 的二进制文件。
- `tools/texconv.exe`：Microsoft [DirectXTex May 2026](https://github.com/microsoft/DirectXTex/releases/tag/may2026) 的 x64 工具。
- `prepare.py`：离线材质转换脚本，需要 Python、Pillow 和 NumPy。

从仓库根目录运行：

```powershell
python Assets/Bistro/prepare.py
```

脚本保留全部几何、6006 个节点、254 个材质及动画，不合并场景对象。
按节点引用累计约 421 万三角形。贴图最长边为 2048，输出 BC7 与完整 mip 链，
以控制显存占用；颜色贴图使用 sRGB，法线和金属度／粗糙度贴图使用线性格式。
输出是使用 DDS 图片引用的 MiniEngine 适配版 glTF。

转换使用 Khronos 的
[高光／光泽度到金属度／粗糙度算法](https://github.com/KhronosGroup/glTF/blob/main/extensions/2.0/Archived/KHR_materials_pbrSpecularGlossiness/examples/convert-between-workflows/js/three.pbrUtilities.js)，
在逐像素计算前后进行 sRGB 与线性颜色转换。
源文件中的 `MSFT_texture_dds` 引用被解析为实际存在的 DDS 文件。

由于沿用 ModelViewer 的渲染路径，玻璃使用 alpha 混合近似，不包含折射；
场景灯光采用查看器的太阳光和环境光，源 glTF 的局部灯光没有导入。

中间 PNG、下载和转换日志位于仓库的 `tmp/bistro/`。
转换可复用已有中间图片和 DDS；更改转换算法或分辨率后，需要清理
`prepared/` 和 `tmp/bistro/textures/` 再重新转换。不要只删除源资源，
因为适配版仍引用源目录中的几何和动画。

启动入口为 [SceneViewer/LaunchBistro.ps1](../../MiniEngine/SceneViewer/LaunchBistro.ps1)。
