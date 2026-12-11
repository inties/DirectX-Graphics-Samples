//
// Copyright (c) Microsoft. All rights reserved.
// This code is licensed under the MIT License (MIT).
// THIS CODE IS PROVIDED *AS IS* WITHOUT WARRANTY OF
// ANY KIND, EITHER EXPRESS OR IMPLIED, INCLUDING ANY
// IMPLIED WARRANTIES OF FITNESS FOR A PARTICULAR
// PURPOSE, MERCHANTABILITY, OR NON-INFRINGEMENT.
//
// Developed by Minigraph
//
// Author:  James Stanard 
//

#include "pch.h"
#include "GpuTimeManager.h"
#include "GraphicsCore.h"
#include "CommandContext.h"
#include "CommandListManager.h"
#include <array>
#include <algorithm>

namespace
{
    constexpr uint32_t kBufferedFrames = 8;

    struct QueueQueries
    {
        Microsoft::WRL::ComPtr<ID3D12QueryHeap> Heap;
        Microsoft::WRL::ComPtr<ID3D12Resource> Readback;
        std::vector<uint8_t> State;
        std::vector<uint32_t> Used;
        const uint64_t* Mapped = nullptr;
        uint64_t Fence = 0;
    };

    struct QueryFrame
    {
        QueueQueries Queues[2];
        uint64_t FrameIndex = 0;
        bool Pending = false;
    };

    std::array<QueryFrame, kBufferedFrames> s_Frames;
    QueryFrame* s_Recording = nullptr;
    QueryFrame* s_Reading = nullptr;
    uint32_t s_MaxTimers = 0;
    uint32_t s_NumTimers = 1;
    double s_TickSeconds[2] = {};

    float ReadTime(const QueueQueries& queries, uint32_t timer, uint32_t queue)
    {
        if (!queries.Mapped || timer >= s_MaxTimers || queries.State[timer] != 3)
            return 0.0f;
        const uint64_t start = queries.Mapped[timer * 2];
        const uint64_t end = queries.Mapped[timer * 2 + 1];
        return end >= start ? float((end - start) * s_TickSeconds[queue]) : 0.0f;
    }
}

void GpuTimeManager::Initialize(uint32_t MaxNumTimers)
{
    s_MaxTimers = MaxNumTimers;
    for (uint32_t queue = 0; queue < 2; ++queue)
    {
        const auto type = queue ? D3D12_COMMAND_LIST_TYPE_COMPUTE : D3D12_COMMAND_LIST_TYPE_DIRECT;
        uint64_t frequency = 0;
        ASSERT_SUCCEEDED(Graphics::g_CommandManager.GetQueue(type).GetCommandQueue()->GetTimestampFrequency(&frequency));
        s_TickSeconds[queue] = 1.0 / double(frequency);
        for (auto& frame : s_Frames)
        {
            auto& queries = frame.Queues[queue];
            queries.State.resize(MaxNumTimers);
            queries.Used.reserve(MaxNumTimers);
            D3D12_QUERY_HEAP_DESC heap = {};
            heap.Count = MaxNumTimers * 2;
            heap.Type = D3D12_QUERY_HEAP_TYPE_TIMESTAMP;
            ASSERT_SUCCEEDED(Graphics::g_Device->CreateQueryHeap(&heap, IID_PPV_ARGS(&queries.Heap)));
            const auto properties = CD3DX12_HEAP_PROPERTIES(D3D12_HEAP_TYPE_READBACK);
            const auto buffer = CD3DX12_RESOURCE_DESC::Buffer(sizeof(uint64_t) * MaxNumTimers * 2);
            ASSERT_SUCCEEDED(Graphics::g_Device->CreateCommittedResource(&properties, D3D12_HEAP_FLAG_NONE,
                &buffer, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&queries.Readback)));
            queries.Readback->SetName(L"Async GPU timing readback");
        }
    }
}

void GpuTimeManager::Shutdown()
{
    // Graphics::Shutdown has already idled the queues.
    for (auto& frame : s_Frames)
        for (auto& queries : frame.Queues)
        {
            queries.Readback.Reset();
            queries.Heap.Reset();
        }
    s_Recording = s_Reading = nullptr;
}

uint32_t GpuTimeManager::NewTimer()
{
    return s_NumTimers++;
}

bool GpuTimeManager::BeginFrame(uint64_t FrameIndex)
{
    ASSERT(s_Recording == nullptr);
    for (auto& frame : s_Frames)
    {
        if (frame.Pending)
            continue;
        frame.FrameIndex = FrameIndex;
        for (auto& queries : frame.Queues)
        {
            std::fill(queries.State.begin(), queries.State.end(), uint8_t(0));
            queries.Used.clear();
            queries.Fence = 0;
        }
        s_Recording = &frame;
        return true;
    }
    return false;
}

void GpuTimeManager::StartTimer(CommandContext& Context, uint32_t TimerIdx)
{
    if (!s_Recording || TimerIdx >= s_MaxTimers)
        return;
    const auto type = Context.GetCommandList()->GetType();
    if (type != D3D12_COMMAND_LIST_TYPE_DIRECT && type != D3D12_COMMAND_LIST_TYPE_COMPUTE)
        return;
    const uint32_t queue = type == D3D12_COMMAND_LIST_TYPE_COMPUTE ? 1 : 0;
    auto& queries = s_Recording->Queues[queue];
    // Start in the first timed command list, avoiding an artificial CPU-update gap
    // from submitting a standalone timestamp before any rendering work is ready.
    if (queries.Used.empty() && TimerIdx != 0)
        StartTimer(Context, 0);
    if (queries.State[TimerIdx] == 0)
        queries.Used.push_back(TimerIdx);
    queries.State[TimerIdx] = 1;
    Context.InsertTimeStamp(queries.Heap.Get(), TimerIdx * 2);
}

void GpuTimeManager::StopTimer(CommandContext& Context, uint32_t TimerIdx)
{
    if (!s_Recording || TimerIdx >= s_MaxTimers)
        return;
    const auto type = Context.GetCommandList()->GetType();
    if (type != D3D12_COMMAND_LIST_TYPE_DIRECT && type != D3D12_COMMAND_LIST_TYPE_COMPUTE)
        return;
    auto& queries = s_Recording->Queues[type == D3D12_COMMAND_LIST_TYPE_COMPUTE ? 1 : 0];
    if (queries.State[TimerIdx] != 1)
        return;
    Context.InsertTimeStamp(queries.Heap.Get(), TimerIdx * 2 + 1);
    queries.State[TimerIdx] = 3;
}

void GpuTimeManager::EndFrame()
{
    if (!s_Recording)
        return;
    for (uint32_t queue = 0; queue < 2; ++queue)
    {
        auto& queries = s_Recording->Queues[queue];
        if (queries.Used.empty())
            continue;
        CommandContext& context = queue == 0 ? CommandContext::Begin() : ComputeContext::Begin(L"", true);
        StopTimer(context, 0);
        // CPU-only and disabled scopes have no queries. Resolving them is invalid in D3D12.
        for (uint32_t timer : queries.Used)
            if (queries.State[timer] == 3)
                context.GetCommandList()->ResolveQueryData(queries.Heap.Get(), D3D12_QUERY_TYPE_TIMESTAMP,
                    timer * 2, 2, queries.Readback.Get(), sizeof(uint64_t) * timer * 2);
        queries.Fence = context.Finish();
    }
    s_Recording->Pending = true;
    s_Recording = nullptr;
}

bool GpuTimeManager::BeginReadBack()
{
    ASSERT(s_Reading == nullptr);
    QueryFrame* oldest = nullptr;
    for (auto& frame : s_Frames)
        if (frame.Pending && (!oldest || frame.FrameIndex < oldest->FrameIndex))
            oldest = &frame;
    if (!oldest)
        return false;
    for (const auto& queries : oldest->Queues)
        if (queries.Fence && !Graphics::g_CommandManager.IsFenceComplete(queries.Fence))
            return false;

    for (auto& queries : oldest->Queues)
    {
        if (!queries.Fence)
            continue;
        const D3D12_RANGE range = { 0, sizeof(uint64_t) * s_MaxTimers * 2 };
        void* data = nullptr;
        ASSERT_SUCCEEDED(queries.Readback->Map(0, &range, &data));
        queries.Mapped = static_cast<const uint64_t*>(data);
    }
    s_Reading = oldest;
    return true;
}

void GpuTimeManager::EndReadBack()
{
    ASSERT(s_Reading != nullptr);
    for (auto& queries : s_Reading->Queues)
    {
        if (!queries.Mapped)
            continue;
        const D3D12_RANGE empty = {};
        queries.Readback->Unmap(0, &empty);
        queries.Mapped = nullptr;
    }
    s_Reading->Pending = false;
    s_Reading = nullptr;
}

uint64_t GpuTimeManager::GetReadBackFrameIndex()
{
    return s_Reading->FrameIndex;
}

float GpuTimeManager::GetTime(uint32_t TimerIdx)
{
    if (!s_Reading)
        return 0.0f;
    if (TimerIdx == 0)
        return ReadTime(s_Reading->Queues[0], 0, 0);
    return ReadTime(s_Reading->Queues[0], TimerIdx, 0) + ReadTime(s_Reading->Queues[1], TimerIdx, 1);
}

float GpuTimeManager::GetComputeFrameTime()
{
    return s_Reading ? ReadTime(s_Reading->Queues[1], 0, 1) : 0.0f;
}
