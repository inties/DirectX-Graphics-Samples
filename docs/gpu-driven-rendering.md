# MiniEngine GPU driven 绘制设计

状态：设计草案，尚未实现。日期：2026-11-07。

本文面向 SceneViewer 使用的模型渲染路径，定义从 CPU 逐 Mesh 剔除和提交，迁移到 GPU 实例级视锥剔除、命令筛选和分批间接绘制的最小方案。代码片段是接口和布局约定，不是已合入的实现。

文中采用“状态优先、组内无序”的候选方案说明完整数据流，但不把取消原有距离排序视为已经批准的决定。排序策略及验收条件见第 7 节和第 12 节。架构取舍汇总在 [ADR 0001](adr/0001-gpu-driven-indirect-batches.md)。

## 1. 目标与边界

目标是让 GPU 决定本帧哪些 Mesh 实例通过视锥测试，并生成这些实例对应的绘制命令及命令数量。CPU 继续组织渲染阶段、绑定批次共享状态和调用 `ExecuteIndirect`，不回读可见列表后再逐物体提交。

第一阶段覆盖当前 SceneViewer 的单个 `ModelInstance`，它可以包含整份大型场景。剔除单位仍是该实例内部的 Mesh，不能把整个场景当作一个剔除对象。ModelViewer 继续使用原有路径。

| 内容 | 设计范围 |
| --- | --- |
| 普通不透明 Mesh | GPU 视锥剔除，深度、颜色和阴影阶段间接绘制 |
| Alpha Test 镂空材质 | 同样进入 GPU 路径，保留深度和阴影阶段的纹理采样及透明度裁切 |
| Alpha Blend 透明混合材质 | 保留 CPU 剔除、距离排序和原有直接绘制 |
| 节点变换与节点动画 | 保留 `ModelInstance::Update()`，剔除读取更新后的 GPU 变换缓冲 |
| 骨骼蒙皮 | 首版检测到蒙皮时，整份模型使用原渲染路径 |
| 深度预通过开关 | GPU 路径先覆盖当前默认的 `SeparateZPass=true`；关闭时使用原路径 |
| SSAO、天空盒、TAA、后处理 | 保留现有渲染阶段和依赖关系 |

本方案不包括遮挡剔除、LOD、meshlet、Mesh Shader、bindless 材质、合并多个实例的 instanced draw、异步计算或通用场景管理器。

当前 CPU 已执行同粒度视锥剔除，因此不能把“迁移到 GPU”直接等同于减少几何绘制量。预期改善的是 CPU 剔除、排序及逐物体命令记录成本；新增 Compute 工作和绘制顺序变化是否改善整帧时间，需要测量。

## 2. 当前代码与排序行为

现有流程为：

1. `ModelInstance::Update()` 在 CPU 更新节点变换，并上传到实例的 `m_MeshConstantsGPU`。
2. `Model::Render()` 遍历模型中的 Mesh，将包围球变换到观察空间，再调用视锥相交测试。
3. `MeshSorter::AddMesh()` 为通过测试的 Mesh 生成阶段、PSO 和距离相关的排序键。
4. `MeshSorter::Sort()` 在 CPU 排序。
5. `MeshSorter::RenderMeshes()` 逐 Mesh 绑定物体常量、材质常量、贴图、采样器、PSO 和几何缓冲，再逐 `Mesh::Draw` 提交绘制。

对应入口是 [Model.cpp](../MiniEngine/Model/Model.cpp)、[Renderer.h](../MiniEngine/Model/Renderer.h) 和 [Renderer.cpp](../MiniEngine/Model/Renderer.cpp)。

当前 `SortKey` 在项目所用的 MSVC 位域布局中，从低位到高位为：

| 位 | 内容 |
| --- | --- |
| 0–15 | `objectIdx` |
| 16–27 | `psoIdx` |
| 28–59 | `key`，保存非负距离的浮点位表示或其按位取反 |
| 60–63 | `passID` |

代码按整个 `uint64_t` 升序排序，所以实际优先级是 **阶段、距离、PSO、对象索引**。普通不透明和阴影使用从近到远的距离键，透明物体使用反向距离键。当前没有以材质作为主键的全局批次排序。

用于排序的距离是 `max(-centerVS.z - radiusVS, 0)`，表示包围球靠近相机的一侧，而非球心的欧氏距离。任何声称“保留现有深度排序”的后续方案都必须说明是否保留这一距离定义。

## 3. 数据单位与所有权

| 名称 | 含义 | 与其他单位的关系 |
| --- | --- | --- |
| `Model` | 已加载的几何、材质、场景节点和 Mesh 数据 | 可以被多个 `ModelInstance` 引用 |
| `ModelInstance` | 一份模型在场景中的实例及其变换数据 | 当前 SceneViewer 持有一个实例 |
| Mesh 实例 | 某个 `ModelInstance` 内的一条 Mesh 记录及其节点变换 | 一个剔除单位 |
| `Mesh::Draw` | Mesh 内的一段索引绘制范围 | 一个 Mesh 可以包含多条 Draw |
| 间接命令 | 绘制一条 Draw 所需的动态参数 | 每条 Draw 在每个参与阶段各有一条模板 |
| 批次 | 可以在同一共享状态下执行的一组命令 | 一次 `ExecuteIndirect` 消费一个批次 |

`mesh.meshCBV` 是节点变换记录的索引，不是 Mesh 实例的唯一 ID。不同 Mesh 可以共用同一节点变换。GPU 剔除记录使用独立、连续的 `cullItemIndex`，命令通过它引用可见性结果。

`GpuDrivenRenderer` 管理新增缓冲和批次，借用 `ModelInstance` 及模型资源，不复制或拥有原几何、材质和纹理。被借用的实例地址及资源必须保持有效，直到所有引用它们的 GPU 工作完成并销毁渲染器。

## 4. 类职责与接口

### 4.1 新增渲染器

新增 `MiniEngine/Model/GpuDrivenRenderer.h` 和 `.cpp`，负责加载时生成批次和命令模板、逐视图剔除、生成可见命令以及记录间接绘制。SceneViewer 负责渲染目标、视口和阶段顺序。

```cpp
namespace Renderer
{
    enum class GpuDrawPass : uint32_t
    {
        Depth,
        Opaque,
        Shadow,
        Count
    };

    class GpuDrivenRenderer
    {
    public:
        // 每个对象生命周期内初始化一次。GPU 模式不支持该模型时返回 false。
        bool Initialize(const ModelInstance& instance);
        // 调用前确保使用这些资源的 GPU 工作已经结束。
        void Destroy();

        void PrepareMainView(GraphicsContext& context,
            const BaseCamera& camera, bool enableCulling);
        void PrepareShadowView(GraphicsContext& context,
            const BaseCamera& camera, bool enableCulling);

        // 调用方已设置目标资源状态、RT/DSV、viewport 和 scissor。
        void RenderPass(GraphicsContext& context, GpuDrawPass pass,
            const BaseCamera& camera, const GlobalConstants& globals);

        void SubmitTransparentMeshes(MeshSorter& sorter) const;

    private:
        void BuildRenderData();
        void CullInstances(ComputeContext& context, const BaseCamera& camera);
        void BuildCommands(ComputeContext& context, GpuDrawPass pass);

        const ModelInstance* m_Instance = nullptr;
        std::vector<const Mesh*> m_TransparentMeshes;
        uint32_t m_CullItemCount = 0;
        StructuredBuffer m_CullItems;
        ByteAddressBuffer m_Visibility;
        IndirectPassResources m_Passes[3];
        CommandSignature m_CommandSignature;
        RootSignature m_CullRootSig;
        RootSignature m_BuildRootSig;
        ComputePSO m_CullPSO;
        ComputePSO m_BuildCommandsPSO;
    };
}
```

`IndirectPassResources` 见第 5 节，正式头文件需先声明完整类型，再声明包含它的类。初始化失败不能留下部分 GPU 路径供调用方使用。空模型或不含受支持 Mesh 的模型不创建零大小缓冲，不发出零维 Dispatch；透明子集仍可沿原路径绘制。

首版不增加运行中热重载机制。模型资源被替换时，应等待其 GPU 使用完成，销毁渲染器后建立新对象。现有 `CommandSignature::Destroy()` 和 `Reset()` 不清除 `m_Finalized`，所以不能在同一个已销毁签名对象上直接再次 `Finalize()` 并假设已重建。

### 4.2 Model 的访问和子集提交接口

在 [Model.h](../MiniEngine/Model/Model.h) 的 `ModelInstance` 中增加：

```cpp
const Model& GetModel() const; // 前置条件：实例非空
const ByteAddressBuffer& GetMeshConstantsBuffer() const;

void RenderMeshes(Renderer::MeshSorter& sorter,
    const Mesh* const* meshes, uint32_t meshCount) const;
```

读取接口使新渲染器复用既有资源。子集接口接收该模型拥有的 Mesh 指针，仅对指定子集执行现有 CPU 剔除与入队逻辑。将 `Model::Render()` 中单个 Mesh 的处理提取为文件内部共用函数，由全量和子集路径复用。

`SubmitTransparentMeshes()` 只提交初始化时缓存的透明子集。GPU 模式下不得调用原全量 `Render()` 再丢弃不透明结果，否则 CPU 仍会遍历和剔除整个模型。

### 4.3 公共图形状态绑定

从 `MeshSorter::RenderMeshes()` 中提取：

```cpp
void BindModelGlobals(GraphicsContext& context,
    const BaseCamera& camera, const GlobalConstants& globals);
```

该函数绑定模型根签名、三角形拓扑、现有纹理和采样器堆、公共纹理以及公共常量。内部复制 `globals`，填入本次相机矩阵、位置和 Renderer 内部 IBL 参数，不修改调用者的数据。旧路径与新路径都使用它。

它不绑定阶段渲染目标、不清除深度、不选择批次材质，也不重排绘制阶段。这样公共资源绑定可以共用，而资源状态和阶段调度仍由各调用者负责。

## 5. 数据结构与材质地址

### 5.1 间接命令布局

```cpp
#pragma pack(push, 4)
struct IndirectCommand
{
    D3D12_VERTEX_BUFFER_VIEW vertexBuffer;
    D3D12_INDEX_BUFFER_VIEW indexBuffer;
    D3D12_GPU_VIRTUAL_ADDRESS meshCBV;
    D3D12_DRAW_INDEXED_ARGUMENTS draw;
};
#pragma pack(pop)

static_assert(sizeof(IndirectCommand) == 60);
static_assert(offsetof(IndirectCommand, vertexBuffer) == 0);
static_assert(offsetof(IndirectCommand, indexBuffer) == 16);
static_assert(offsetof(IndirectCommand, meshCBV) == 32);
static_assert(offsetof(IndirectCommand, draw) == 40);
```

命令签名依次是 VBV、IBV、物体根 CBV、`DRAW_INDEXED`，并使用现有 `Renderer::m_RootSig` 创建。VBV 和 IBV 是顶点及索引缓冲的地址、大小和格式描述，不是复制后的几何内容。

```cpp
m_CommandSignature.Reset(4);
m_CommandSignature[0].VertexBufferView(0);
m_CommandSignature[1].IndexBufferView();
m_CommandSignature[2].ConstantBufferView(Renderer::kMeshConstants);
m_CommandSignature[3].DrawIndexed();
m_CommandSignature.Finalize(&Renderer::m_RootSig);
```

现有 [CommandSignature.cpp](../MiniEngine/Core/CommandSignature.cpp) 直接相加各参数大小，得到 60 字节步长；默认 C++ 尾部对齐可能产生 64 字节。局部 `pack` 和偏移断言用于明确线性缓冲协议，不修改其他结构的对齐。Compute 以 15 个 32 位字复制命令，不解释其中的 64 位 GPU 地址。

`InstanceCount=1`，`StartInstanceLocation=0`。剔除 Mesh 实例和将多个实例合成一次 instanced draw 是不同工作，本方案只处理前者。`BaseVertexLocation` 是有符号字段，写模板时核对现有数据可表示范围，不改变索引偏移的语义。

### 5.2 剔除记录和绘制记录

```cpp
struct GpuCullItem
{
    float localSphere[4];            // 球心 xyz 和半径
    uint32_t meshConstantsOffset;    // 实例变换缓冲内的字节偏移
    uint32_t padding[3];
};
static_assert(sizeof(GpuCullItem) == 32);

struct GpuDrawItem
{
    uint32_t cullItemIndex;
    uint32_t batchIndex;             // 当前阶段内的批次索引
    uint32_t outputBase;             // 当前阶段输出区起点，单位为命令
    uint32_t reserved;
};
static_assert(sizeof(GpuDrawItem) == 16);
```

一个受支持 Mesh 实例只有一条 `GpuCullItem`。每条 Draw 在每个阶段拥有一条 `GpuDrawItem`，数组下标与该阶段的命令模板下标一致。多 Draw Mesh 共享一个可见标记，但会输出多条命令。

HLSL 使用相同字段顺序和大小。`meshConstantsOffset` 以 `sizeof(MeshConstants)` 计算，不能将节点索引直接当字节偏移。

### 5.3 批次键及阶段资源

```cpp
struct BatchKey
{
    Renderer::GpuDrawPass pass;
    uint32_t psoIndex;
    D3D12_GPU_VIRTUAL_ADDRESS materialCBV;
    uint32_t srvTable;
    uint32_t samplerTable;
};

struct DrawBatch
{
    BatchKey key;
    uint32_t firstCommand;           // 模板与输出中该批次的起点
    uint32_t commandCapacity;        // 该批次候选 Draw 总数
};

struct IndirectPassResources
{
    std::vector<DrawBatch> batches;
    ByteAddressBuffer commandTemplates;
    StructuredBuffer drawItems;
    IndirectArgsBuffer visibleCommands;
    ByteAddressBuffer commandCounts;
    uint32_t drawCount = 0;
    bool useVisibleCommands = false;
};
```

`BatchKey` 和 `DrawBatch` 只在 CPU 使用，不依赖其内存布局做 GPU 比较，不用 `memcmp` 比较可能含填充的结构。`commandCounts` 是显式的 32 位计数数组，每个批次占 4 字节，不使用 AppendBuffer 的隐式计数器。

### 5.4 materialCBV 的来源、含义和有效期

`Mesh::materialCBV` 是一个 16 位的**材质记录索引**。`BatchKey::materialCBV` 则是 `D3D12_GPU_VIRTUAL_ADDRESS`，表示该材质常量记录在 GPU 缓冲中的**地址**。类型和命名相近，但二者不能互换。

地址沿用现有 `Model::Render()` 的计算方式：

```cpp
const auto materialAddress = model.m_MaterialConstants.GetGpuVirtualAddress()
    + uint64_t(mesh.materialCBV) * sizeof(MaterialConstants);
const auto objectAddress = instance.GetMeshConstantsBuffer().GetGpuVirtualAddress()
    + uint64_t(mesh.meshCBV) * sizeof(MeshConstants);
```

`MaterialConstants` 存放基础颜色、金属度、粗糙度、材质标志及 Alpha Test 阈值等数值。批次提交时执行：

```cpp
context.SetConstantBuffer(Renderer::kMaterialConstants, batch.key.materialCBV);
context.SetDescriptorTable(Renderer::kMaterialSRVs,
    Renderer::s_TextureHeap[batch.key.srvTable]);
context.SetDescriptorTable(Renderer::kMaterialSamplers,
    Renderer::s_SamplerHeap[batch.key.samplerTable]);
```

因此，材质地址不包含贴图和采样器的绑定信息，不能单独作为完整材质键。相同贴图但粗糙度不同的材质，也不能在不改变材质常量绑定的情况下合成一个批次。

这里的地址用于根 CBV，不是 CPU 可解引用的指针，不是描述符堆索引，也不是持久化材质 ID。现有两个常量结构均按 256 字节对齐；模板和批次构建时检查记录大小及地址对齐，不另行压紧为不满足 CBV 对齐的小记录。

地址只在底层 GPU 缓冲分配有效期间使用。仅原地更新常量内容且不改变分类时不必重建批次，但更新必须与 GPU 读取同步。缓冲重建、材质记录位置变化、描述符堆重新分配或 PSO/透明分类变化，会使对应键或模板失效，须在旧资源使用结束后重建。地址不写入 `.mini`，不作为跨进程缓存键。

不同模型中同一个材质索引不能代表同一材质。本方案保存解析后的实际地址，且固定使用 Renderer 的两个描述符堆，因此不会仅凭索引相同而误合批；它也不尝试去重内容相同但分配不同的材质。

## 6. 加载时分组和 PSO 排序

### 6.1 分组条件

同一批次必须具有相同的阶段、实际 PSO、材质常量地址、贴图表和采样器表。阶段内部还固定相同的根签名、渲染目标、视口、拓扑和描述符堆；不兼容的视图或阶段不能混入同一批次。

| 状态 | 分组键中的处理 | 原因 |
| --- | --- | --- |
| 渲染阶段 | 保留 | 不同目标和相机分别提交 |
| 实际 PSO 索引 | 保留 | `ExecuteIndirect` 不逐命令切换 PSO |
| 材质根 CBV 地址 | 基线方案保留 | 本命令签名没有逐命令材质 CBV 字段 |
| 贴图表、采样器表 | 保留 | 不能用本次间接命令切换描述符表 |
| 物体根 CBV 地址 | 不放入 | 每条命令已有 `meshCBV` |
| VBV、IBV | 不放入 | 每条命令分别设置，允许几何地址、索引格式不同 |
| 相机距离 | 不放入兼容性键 | 距离是排序因素，不决定是否能共用状态 |

材质根 CBV 在 API 上可以成为间接参数；这里将它固定在批次中是候选实现的取舍，不是 D3D12 限制。未来即使把材质地址也放进命令，贴图和采样器表仍然限制合批，不能据此宣称不同材质都能一次提交。API 能力见 [Indirect Drawing](https://learn.microsoft.com/en-us/windows/win32/direct3d12/indirect-drawing)。

无 Alpha Test 的深度和阴影 shader 不读取材质，可以进一步按阶段和 PSO 合并。基线先对所有受支持阶段使用完整键，以共用绑定逻辑；这会产生不必要的深度批次。是否对无材质依赖的阶段缩减键列为待决策项，不能把颜色阶段的批次数直接解释成深度阶段不可降低的下限。

### 6.2 阶段和命令模板选择

在无蒙皮且 `SeparateZPass=true` 的范围内，按照现有 `MeshSorter::AddMesh()` 选择实际 PSO：

| 阶段 | 普通不透明 | Alpha Test | 顶点流 |
| --- | --- | --- | --- |
| Depth | 深度 PSO 0 | 深度 PSO 1 | `vbDepthOffset`，步长分别为 12、16 |
| Opaque | `mesh.pso + 1` | `mesh.pso + 1` | `vbOffset`、`vbStride` |
| Shadow | 阴影 PSO 4 | 阴影 PSO 5 | `vbDepthOffset`，步长分别为 12、16 |

这些编号反映当前 Renderer 的注册顺序，不是新的通用约定。实现时集中在一个阶段选择函数中，并对照 Renderer 的 PSO 注册逻辑维护。颜色阶段的 `+1` 选择深度相等测试版本，不能直接使用 `mesh.psoFlags` 代替实际 PSO 键。

模板保留每条 Draw 原有的索引数量、起始索引及基顶点。几何缓冲地址是模型 `m_DataBuffer` 地址加对应 Mesh 偏移。Alpha Test 深度路径继续使用现有 `CutoutDepthPS`，它读取材质阈值和基础色贴图，不能合并到不采样材质的深度批次。

### 6.3 比较器和连续区间构建

加载时临时使用 `PendingDraw`，不将其上传 GPU：

```cpp
struct PendingDraw
{
    BatchKey key;
    uint32_t cullItemIndex;
    IndirectCommand command;
};

bool BatchKeyLess(const BatchKey& a, const BatchKey& b)
{
    return std::tie(a.pass, a.psoIndex, a.materialCBV, a.srvTable, a.samplerTable)
         < std::tie(b.pass, b.psoIndex, b.materialCBV, b.srvTable, b.samplerTable);
}

bool BatchKeyEqual(const BatchKey& a, const BatchKey& b)
{
    return !BatchKeyLess(a, b) && !BatchKeyLess(b, a);
}
```

各阶段分别收集候选 Draw。对候选项按 `BatchKeyLess` 做稳定排序，再扫描相邻项。只有键完全相同的连续项才属于一个批次。示意代码中的临时数组均属于当前阶段：

```cpp
std::stable_sort(pending.begin(), pending.end(),
    [](const PendingDraw& a, const PendingDraw& b)
    { return BatchKeyLess(a.key, b.key); });

for (uint32_t first = 0; first < pending.size(); )
{
    uint32_t end = first + 1;
    while (end < pending.size() && BatchKeyEqual(pending[first].key, pending[end].key))
        ++end;

    uint32_t batchIndex = static_cast<uint32_t>(batches.size());
    batches.push_back({pending[first].key, first, end - first});
    for (uint32_t i = first; i < end; ++i)
    {
        templates.push_back(pending[i].command);
        drawItems.push_back({pending[i].cullItemIndex, batchIndex, first, 0});
    }
    first = end;
}
```

模型规模先检查能否放入现有 32 位记录和缓冲大小范围。`firstCommand` 和 `outputBase` 的单位是命令条数，调用 API 和写 raw buffer 时才乘 60；计数缓冲偏移另按 `batchIndex * 4` 计算。

这一步明确保留了 **阶段内 PSO 优先排序**。相同 PSO 的批次相邻，但不同材质仍是不同 `ExecuteIndirect`。材质地址的数值顺序仅用于当前进程内稳定分组，不表示材质重要性，也不保证跨运行地址顺序相同。

### 6.4 多 Draw Mesh 示例

下面只观察一个 Opaque 阶段。M10、M20 代表完整材质绑定，且示例中 M10 的键小于 M20。距离只是演示数据。Mesh D 距离近但位于视锥侧面之外。

| 原始 Draw | Mesh | PSO | 材质绑定 | 距离 | 可见 |
| --- | --- | --- | --- | --- | --- |
| d0 | A | 5 | M20 | 4 | 是 |
| d1 | B | 2 | M10 | 30 | 是 |
| d2 | C，Draw 0 | 2 | M20 | 8 | 是 |
| d3 | C，Draw 1 | 2 | M20 | 8 | 是 |
| d4 | D | 2 | M10 | 3 | 否 |
| d5 | E | 5 | M20 | 1 | 是 |

加载时排序和分组结果：

| 批次 | 键 | 模板顺序 | 起点 | 容量 |
| --- | --- | --- | --- | --- |
| 0 | PSO 2、M10 | d1、d4 | 0 | 2 |
| 1 | PSO 2、M20 | d2、d3 | 2 | 2 |
| 2 | PSO 5、M20 | d0、d5 | 4 | 2 |

GPU 为 A–E 各计算一次可见性，C 的两条 Draw 共用一个标记。压紧后，一种合法输出是：

| 批次 | 输出区 | GPU 计数 |
| --- | --- | --- |
| 0 | `[d1, 未使用]` | 1 |
| 1 | `[d3, d2]` | 2 |
| 2 | `[d5, d0]` | 2 |

原子计数器决定位置，所以同批 d2/d3、d0/d5 的顺序没有保证。未使用位置不需要每帧清空，因为该批计数限定了被执行的前缀。

CPU 按批次 0、1、2 执行三次间接调用。PSO 顺序始终是 2、2、5，同一个 PSO 下只切换材质，切换到 5 时才更换 PSO。执行次序并不是全局从近到远，示例中距离 30 的 d1 可能先于距离 1 的 d5 绘制。

## 7. 组间顺序、组内顺序与距离排序

排序不是一个开关。方案需要分别声明以下保证：

| 范围 | 状态优先候选方案的保证 |
| --- | --- |
| 渲染阶段之间 | 保留深度、SSAO、阴影、颜色、天空盒和透明阶段的调度依赖 |
| 同一阶段的批次之间 | CPU 按 PSO 和完整材质键排序后提交 |
| 同一批次的模板 | 初始化时保留相同键项的输入顺序，便于定位 |
| 同一批次的可见输出 | GPU 原子追加，不稳定，不保证距离顺序 |
| 透明混合物体 | 由原 MeshSorter 按距离排序，独立于 GPU 批次 |

加载时排序模板不能保证 GPU 压紧后的顺序；稳定压紧也只能保留输入顺序，不能自动变成随相机变化的距离排序。

尚待选择的策略如下，本文接口和缓冲布局完整展开的是 A：

| 策略 | 保留的顺序 | 额外工作与代价 |
| --- | --- | --- |
| A. PSO/材质优先，组内无序 | 批次状态顺序 | 两个 Compute shader 即可；失去不透明物体的逐帧距离排序 |
| B. PSO/材质优先，组内距离排序 | 批次状态顺序及每批内近到远 | 每帧计算距离并分段排序；仍不保证跨批次近到远，新增排序时间和临时缓冲 |
| C. 距离优先，再按相邻兼容状态提交 | 更接近当前全局距离顺序 | 同一 PSO/材质可能反复出现；固定“一键一个批次”不再成立，需要重新设计状态段与命令提交，不属于当前最小布局 |

粗深度区间内按状态分组是 C 的一种折中，但深度区间数量、输出容量和提交次数都需要另作决定，不能作为隐含默认行为。

各阶段受影响的原因不同：

- 深度和阴影阶段需要建立深度结果，近到远顺序可能减少后续片元处理；Alpha Test 还可能承担纹理采样和裁切成本。
- 当前独立深度预通过后的颜色阶段使用深度相等测试，顺序对遮挡像素着色的影响通常小于深度阶段，但仍会影响缓存访问和执行效率，不能直接断言没有成本。
- 普通不透明表面常可重排，但共面、相同深度、精度边界或依赖绘制次序的内容可能改变结果。验收要明确这些情况，不能承诺任何场景逐像素完全相同。
- Alpha Blend 的混合结果依赖顺序，因此不使用无序追加路径。

排序策略应在实现阶段前明确选择；本设计文档的提交不等于确认采用 A，也不把 B 或 C 写成已经实现的能力。

## 8. GPU 剔除与命令生成

### 8.1 CullMeshCS 的接口和几何测试

新增 `MiniEngine/Model/Shaders/CullMeshCS.hlsl`。每个线程处理一个 `GpuCullItem`，每次 Dispatch 都写出所有有效实例的 0/1 标记，不沿用上一视图或上一帧的标记。

```hlsl
StructuredBuffer<GpuCullItem> CullItems : register(t0);
ByteAddressBuffer MeshConstants : register(t1);
RWByteAddressBuffer Visibility : register(u0);

cbuffer CullConstants : register(b0)
{
    float4 FrustumPlanesWS[6];
    uint MeshCount;
    uint3 Padding;
};

[numthreads(64, 1, 1)]
void main(uint3 threadID : SV_DispatchThreadID);
```

CPU 从 `BaseCamera::GetWorldSpaceFrustum()` 获取六个内向平面。直接复用引擎的透视/正交视锥与 Reverse-Z 约定，不另写一套投影矩阵平面提取逻辑。Dispatch 组数为 `ceil(MeshCount / 64)`，线程首先判断是否越界。

设局部包围球为球心 `c`、半径 `r`，物体到世界矩阵为 `M`，世界空间平面为 `pWS`。采用列向量表达时：

```text
worldPoint = M * localPoint
pLS = transpose(M) * pWS
signedCenter = dot(pLS.xyz, c) + pLS.w
projectedRadius = r * length(pLS.xyz)
outside = signedCenter < -projectedRadius
```

将世界平面变换到局部空间后测试原包围球，可以处理非均匀缩放、负缩放及层级组合导致的剪切，也不需要求逆矩阵。任一平面完全排除包围球即可返回不可见；通过六个平面只表示可能与视锥相交，不意味着没有被其他物体遮挡。

`LoadWorldMatrix(meshConstantsOffset)` 必须让 ByteAddressBuffer 读取结果与现有 `DefaultVS` 对同一 `WorldMatrix` 的解释一致。实现时以平移、旋转和非均匀缩放样例核验行列布局，不能仅凭 C++ 或 HLSL 构造函数的参数顺序推断。若为边界数值误差加入保守余量，CPU 参考算法必须采用相同定义与尺度。

该测试与现有 CPU“变换后用最大轴长度放大包围球”的近似并不严格等价。非均匀缩放时剔除结果可能更紧，剪切时还可能修正原近似的不保守情况。因此新算法以同数学表达的 CPU 参考作集合比较，旧算法用于回归场景对照，不能要求任意仿射变换下两者标记逐项相同。

### 8.2 BuildDrawCommandsCS 的接口和写入

新增 `MiniEngine/Model/Shaders/BuildDrawCommandsCS.hlsl`。每个线程处理一个阶段的一条候选 Draw，关联模板已经按该阶段批次顺序排列。

```hlsl
ByteAddressBuffer Visibility : register(t0);
StructuredBuffer<GpuDrawItem> DrawItems : register(t1);
ByteAddressBuffer CommandTemplates : register(t2);
RWByteAddressBuffer VisibleCommands : register(u0);
RWByteAddressBuffer CommandCounts : register(u1);

cbuffer BuildConstants : register(b0)
{
    uint DrawCount;
    uint3 Padding;
};

[numthreads(64, 1, 1)]
void main(uint3 threadID : SV_DispatchThreadID)
{
    uint drawIndex = threadID.x;
    if (drawIndex >= DrawCount)
        return;

    GpuDrawItem item = DrawItems[drawIndex];
    if (Visibility.Load(item.cullItemIndex * 4) == 0)
        return;

    uint slot;
    CommandCounts.InterlockedAdd(item.batchIndex * 4, 1, slot);

    uint src = drawIndex * 60;
    uint dst = (item.outputBase + slot) * 60;
    for (uint word = 0; word < 15; ++word)
        VisibleCommands.Store(dst + word * 4,
            CommandTemplates.Load(src + word * 4));
}
```

正确容量来自构建过程的不变量：批次容量等于其候选 Draw 数，每个候选线程最多写一次，计数在每次 Build 前归零，所以计数不超过容量。`ExecuteIndirect` 的最大数量限制不能代替写入侧容量保证，也不能防止一个有错误的 Compute shader 越界。

CPU 不能因为预计某批为空而依据上帧计数跳过当前批次。仍记录各批次间接调用，由 GPU 的当前计数决定执行数量。初始化时没有候选项的阶段则直接省略其缓冲、Dispatch 和绘制调用。

### 8.3 Compute 资源绑定

Cull 使用独立 Compute 根签名，包含 b0 常量、t0/t1 根 SRV 和 u0 根 UAV。Build 使用另一份根签名，包含 b0、t0/t1/t2 根 SRV 和 u0/u1 根 UAV。分别建立对应 Compute PSO。

原始字节缓冲和无隐式计数器的结构化数据都可通过根缓冲描述符访问，因此此处不需要切换模型的纹理描述符堆。每次调度都绑定对应 Compute 根签名、PSO、输入输出和动态常量，不能依赖前一次调度残留的根参数。

`GpuCullItem` 和 `GpuDrawItem` 的 HLSL 声明与 CPU 大小保持一致。常量中保存数量和视锥平面，不上传本帧可见列表。输入变换缓冲通过新只读接口借用，保持其现有 `GENERIC_READ` 状态即可同时满足常量与 Compute SRV 读取。

## 9. 每帧执行、状态转换和生命周期

### 9.1 逐阶段调度

现有模型更新在图形队列提交后，SceneViewer 在同一队列记录渲染：

| 次序 | 调用 | 结果与依赖 |
| --- | --- | --- |
| 1 | `ModelInstance::Update()` | 更新并上传本帧节点变换 |
| 2 | `PrepareMainView()` | 主相机 Cull 一次，Build Depth 和 Opaque 两份输出 |
| 3 | `RenderPass(Depth)` | 写入主深度缓冲 |
| 4 | `SSAO::Render()` | 读取主深度 |
| 5 | `PrepareShadowView()` | 用阴影视锥 Cull，再 Build Shadow |
| 6 | `RenderPass(Shadow)` | 写入阴影深度，结束后转为像素 shader 可读 |
| 7 | `RenderPass(Opaque)` | 读取前面已生成的颜色命令、主深度、SSAO 和阴影 |
| 8 | 天空盒、透明物体 | 按原顺序执行；透明子集使用原 MeshSorter |
| 9 | TAA 和后处理 | 延续已有流程 |

主相机可见性只计算一次，深度和颜色复用其标记，但生成不同命令，因为顶点流和 PSO 不同。阴影不能复用主相机的可见集合，视野外物体仍可能投影到视野内。

只需要一个可见标记临时缓冲：在复用它做阴影 Cull 之前，Depth 和 Opaque 命令都已生成。Opaque 输出必须保留到颜色阶段，不能与 Shadow 输出共用同一存储区。现有 SSAO 调试分支跳过颜色和阴影时，维持原有分支语义，不强行执行这些绘制。

### 9.2 资源状态约定

| 资源 | 生产和消费状态 |
| --- | --- |
| 实例剔除记录、Draw 记录 | 初始化上传后 `NON_PIXEL_SHADER_RESOURCE` |
| 模板缓冲 | 初始化后可使用 `NON_PIXEL_SHADER_RESOURCE | INDIRECT_ARGUMENT`，支持 Compute 复制与无剔除对照绘制 |
| 可见标记 | Cull 前 UAV，Cull 后转 `NON_PIXEL_SHADER_RESOURCE` 供 Build 读取 |
| 命令计数 | `COPY_DEST` 清零，转 UAV 写入，再转 `INDIRECT_ARGUMENT` |
| 可见命令 | Build 前 UAV，Build 后转 `INDIRECT_ARGUMENT` |
| 原模型几何和常量 | 保持原加载、更新路径提供的有效读取状态 |

计数清零使用现有 `FillBuffer()` 或等价复制。使用 Copy 清零时，`COPY_DEST → UAV` 转换衔接复制与原子写入。如果改用 UAV 清零且随后仍为 UAV 访问，则在清零与 Build 之间加入 UAV barrier。

Cull 到 Build 的 UAV→SRV、Build 到绘制的 UAV→间接参数转换用于衔接写入与消费。资源始终保持 UAV 且存在读写依赖时使用 UAV barrier，不机械地在所有转换前再附加一个冗余 UAV barrier。规则依据 [D3D12 Resource Barriers](https://learn.microsoft.com/en-us/windows/win32/direct3d12/using-resource-barriers-to-synchronize-resource-states-in-direct3d-12)。

每阶段一套输出可以跨帧复用，前提是所有对这些资源的访问都在同一图形队列按上述顺序记录，并通过状态转换隔开前一帧读取与后一帧写入。不能将这个结论推广到 CPU 原地覆盖上传内存或另一条异步计算队列。

本方案不新增帧间 CPU 等待。常量上传仍须遵循原引擎的在途数据生命周期；新的 Cull/Build 参数使用 `SetDynamicConstantBufferView()` 的临时分配，不写入仍被 GPU 消费的共享 CPU 存储。

### 9.3 间接提交

`RenderPass()` 先调用 `BindModelGlobals()`，再顺序遍历该阶段批次。每批设置材质绑定，并用实际 PSO 调用 `SetPipelineState()`。现有封装已经缓存当前 PSO，相邻批次使用相同 PSO 时不会重复调用底层设置。Compute、SSAO 等也会改变当前管线，所以每个阶段都必须正常恢复图形 PSO，不能跨阶段假设状态仍有效。

```cpp
const uint64_t argumentOffset = uint64_t(batch.firstCommand) * 60;
const uint64_t counterOffset = uint64_t(batchIndex) * sizeof(uint32_t);
context.ExecuteIndirect(m_CommandSignature,
    pass.visibleCommands, argumentOffset, batch.commandCapacity,
    &pass.commandCounts, counterOffset);
```

关闭剔除时，`PrepareMainView/PrepareShadowView` 只将相应阶段标记为模板模式，`RenderPass()` 选择 `commandTemplates`、固定容量和空计数缓冲，不读取上帧可见命令。模式切换不依赖 CPU 回读。

数量缓冲和命令缓冲必须处于间接参数状态，偏移满足 4 字节对齐，最大读取范围在分配区内。签名包含根 CBV，所以执行时的图形根签名必须与签名匹配，见 [ExecuteIndirect](https://learn.microsoft.com/en-us/windows/win32/api/d3d12/nf-d3d12-id3d12graphicscommandlist-executeindirect)。

间接调用修改的 VBV、IBV 和物体根 CBV 在执行后会被重置。后续天空盒、透明 Mesh 和其他绘制必须重新设置其所需状态；不能将这些参数仍然有效作为调用前置条件。批次固定的材质绑定不在此签名内，但每个新批次仍显式设置所需材质。

### 9.4 销毁和失效

正常退出沿用引擎在应用 Cleanup 前等待 GPU 的生命周期，先 `GpuDrivenRenderer::Destroy()`，再释放 `ModelInstance`、材质和纹理。不能只释放 CPU 批次容器而提前销毁仍被命令地址引用的 GPU 资源。

节点矩阵内容变化不改变地址和命令区间，因此不重建模板。模型更换、几何缓冲重分配、材质记录搬迁、描述符表位置变化或 Mesh 的 PSO/透明分类变化则需要重建；首版通过等待后重建整个渲染器处理，不增加增量维护接口。

## 10. 分步实现与工程接入

### 10.1 不剔除的间接绘制

工作包括建立 `GpuDrivenRenderer`、命令签名和模板、CPU 批次排序、Model 读取与透明子集接口，以及共用的 `BindModelGlobals()`。SceneViewer 接入新路径，但先从模板执行全部受支持 Draw。

验证同一相机和渲染设置下的深度、颜色、阴影及 Alpha Test，检查命令布局和资源绑定。此步骤不能作为性能收益结论，因为它比原 CPU 剔除路径多画了视锥外候选项。

### 10.2 GPU 可见性与命令压紧

加入 `GpuCullItem`、`GpuDrawItem`、可见标记、输出和计数缓冲，编写两个 Compute shader，并完成状态转换。主相机 Cull 复用到两阶段，阴影使用独立 Cull。

验证当前视图所有有效标记均被覆盖，批次计数及输出前缀正确，剔除后的绘制不依赖 CPU 回读。若最终选择组内距离排序，需在这一阶段另行补充距离记录、分段排序和测试，不能把当前原子追加代码直接标为排序实现。

### 10.3 对照路径和收益验证

保留原 CPU 路径、间接模板全绘制和 GPU 剔除三个对照模式，支持同一资源下切换。使用 Profile 的现有 `ScopedTimer` 为 Cull、Build 和各间接绘制阶段计时，整帧数据沿用已有面板和 CSV。

验证排序策略的画面条件与运行成本后，再决定是否默认启用 GPU 模式。这里的实现完成与默认启用是两个可独立验收的动作，不用未测量的加速预期替代最终选择。

### 10.4 文件改动范围

以下均为未来实现涉及的文件，本次设计文档不声称已经修改它们：

| 路径 | 工作 |
| --- | --- |
| `MiniEngine/Model/GpuDrivenRenderer.h/.cpp` | 新类、数据结构、批次与资源管理、签名、Compute 调度和绘制 |
| `MiniEngine/Model/Shaders/CullMeshCS.hlsl` | 包围球与视锥测试 |
| `MiniEngine/Model/Shaders/BuildDrawCommandsCS.hlsl` | 可见命令压紧与计数 |
| `MiniEngine/Model/Model.h/.cpp` | 只读资源接口、子集提交、单 Mesh CPU 逻辑共用 |
| `MiniEngine/Model/Renderer.h/.cpp` | 公共图形状态绑定函数 |
| `MiniEngine/Model/Model.vcxproj` 及 `.filters` | 注册新增源文件和两个 Compute 的 FxCompile 项 |
| `MiniEngine/SceneViewer/SceneViewer.cpp` | 初始化与释放、渲染模式分支、阶段调度和透明子集 |

沿用已有 HLSL 编译设置和生成头文件机制，不修改原材质 VS/PS 或 `.mini` 文件格式。Core 已有命令签名、缓冲、状态转换和 `ExecuteIndirect` 包装，基础流程不要求扩展 Core。

## 11. 正确性与性能验收

### 11.1 数据与绑定不变量

- 每个受支持 Mesh 实例有且只有一条剔除记录。一个 Mesh 的所有 Draw 引用同一 `cullItemIndex`。
- 每个阶段的 `drawItems` 与 `commandTemplates` 数量相同，下标一一对应。
- 一个阶段内，每个候选 Draw 恰好属于一个批次。同批键完全一致，批次按比较器有序。
- 各批次预留区间互不重叠，容量之和等于该阶段候选 Draw 总数。
- 每次生成前计数为零，生成后 `0 <= count <= capacity`，执行只读取该批次有效前缀。
- 每个可见候选恰好输出一次，不可见候选不输出。间接调用的最大数量不能掩盖越界写入。
- 命令步长、字段偏移、CBV 对齐、索引格式和 VB 步长与实际签名、PSO 和资源一致。
- 绘制所用变换与剔除读取的变换属于同一逻辑帧；CPU 不以过期回读结果决定当前提交。

这些不变量可通过布局断言、小型构建数据检查和一份代表帧的缓冲检查验证，不需要逐文件、逐截图进行重复人工检查。

### 11.2 渲染场景覆盖

| 场景 | 预期检查 |
| --- | --- |
| 全部可见、全部不可见 | 计数分别达到候选总量和零，零计数没有旧帧残留绘制 |
| 边缘、近裁剪面、相机进入包围球 | 保守测试不产生边缘闪烁或错误裁掉相交物体 |
| 平移、旋转、非均匀/负缩放、剪切 | 矩阵加载正确，结果符合相同公式的 CPU 参考 |
| 一个 Mesh 多条 Draw | 一次可见性判断对应全部 Draw，不只保留第一条 |
| Alpha Test 与双面内容 | 使用原有对应 PSO、纹理、采样器和阈值；不在本改造中顺带修改旧 PSO 行为 |
| 相机视野外的投影物体 | 阴影视图独立选出应绘制的投影物体 |
| 透明重叠 | CPU 子集排序和原路径结果一致，没有混入无序 GPU 批次 |
| 关闭剔除、关闭预通过、蒙皮模型 | 模式和旧路径选择符合约定，不混用陈旧输出 |
| 共面和相同深度的不同材质 | 判断重排的画面影响，明确允许差异或调整排序策略 |

调试期比较 GPU 标记与同算法 CPU 参考，以及每批次预期命令数。回读仅用于验证，并在 GPU 完成后读取；正常绘制不依赖它。画面对比使用相同动画时刻、相机和渲染设置，控制 TAA 历史差异，避免将时间采样变化误判为剔除错误。

### 11.3 性能对照

使用同一场景、分辨率、VSync、相机路线和动画条件，对比原 CPU 路径与 GPU 剔除路径。模板全绘制只用于分离间接命令正确性及开销，不用它代替原 CPU 路径作为收益基准。

同时记录 CPU 更新与渲染提交、GPU Cull/Build、深度/阴影/颜色阶段以及整帧时间。统计候选 Mesh 数、可见 Draw 数、静态批次数、间接调用数和实际 PSO 切换次数，区分“API 调用减少”和“GPU 实际 Draw 数减少”。

原子追加省掉 CPU 逐项排序，但可能增加 GPU 深度工作；批次键过细又可能保留较多 CPU 调用。因此最终依据是相同画面条件下的整体时间及阶段变化，而非仅看剔除比例或 PSO 次数。

实现后的构建使用现有 SceneViewer 构建入口，打开 D3D12 调试层检查状态和布局，并检查 ModelViewer 的旧路径仍可构建。文档阶段只检查引用、数据布局推导和示例一致性，不声称通过运行时验收。

## 12. 待决策项与限制

1. **不透明排序策略。** 第 7 节 A/B/C 尚未选定。PSO 批次排序是明确的设计内容，组内距离排序是否加入、是否允许放弃全局距离顺序需要另作选择。
2. **深度批次粒度。** 无 Alpha Test 的深度和阴影阶段是否按无材质依赖合并，影响批次数和绑定逻辑。当前完整键是保守候选，不是性能最优结论。
3. **默认启用条件。** 模式覆盖、共面内容结果和整帧收益未验证，不能据本文直接默认切换所有场景。

CPU 节点更新仍然存在，当前场景若主要受其限制，GPU 绘制改造未必带来期望收益。此设计也不解决视锥内遮挡物体过多的问题，不能把通过视锥测试的物体称为已经完成遮挡可见性判定的物体。

## 13. 代码与 API 依据

项目代码入口：

- [Model.h](../MiniEngine/Model/Model.h)：Mesh、Draw、模型和实例的现有数据关系。
- [Model.cpp](../MiniEngine/Model/Model.cpp)：包围球测试、变换上传、现有常量地址计算。
- [ModelConvert.cpp](../MiniEngine/Model/ModelConvert.cpp)：同材质/顶点格式分组和多 Draw 来源。
- [Renderer.h](../MiniEngine/Model/Renderer.h) 与 [Renderer.cpp](../MiniEngine/Model/Renderer.cpp)：排序键、阶段、PSO 选择和绑定。
- [ConstantBuffers.h](../MiniEngine/Model/ConstantBuffers.h)：材质和物体常量布局及对齐。
- [CommandSignature.h](../MiniEngine/Core/CommandSignature.h)、[CommandSignature.cpp](../MiniEngine/Core/CommandSignature.cpp) 和 [CommandContext.h](../MiniEngine/Core/CommandContext.h)：签名与间接绘制封装。
- [SceneViewer.cpp](../MiniEngine/SceneViewer/SceneViewer.cpp)：场景生命周期和渲染阶段。

文中 API 限制分别链接到 Microsoft 的间接绘制、执行参数和资源状态说明。类接口、批次构建、排序取舍及验收设计是本项目的提案，引用 API 说明不代表这些提案已经实现或达到性能目标。
