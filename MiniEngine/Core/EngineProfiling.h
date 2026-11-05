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

#pragma once

#include <string>
#include <cstdint>
#include "TextRenderer.h"

class CommandContext;

namespace EngineProfiling
{
    enum class GpuStatus { Pending, Ready, Skipped };

    struct FrameTiming
    {
        uint64_t FrameIndex = UINT64_MAX;
        double TimeSeconds = 0.0;
        float FrameMs = 0.0f;
        float CpuMs = 0.0f;
        float UpdateMs = 0.0f;
        float RenderMs = 0.0f;
        float PresentMs = 0.0f;
        float GpuMs = 0.0f;
        float ComputeMs = 0.0f;
        uint32_t RenderWidth = 0, RenderHeight = 0;
        uint32_t DisplayWidth = 0, DisplayHeight = 0;
        bool VSync = false;
        bool Complete = false;
        GpuStatus Status = GpuStatus::Pending;
    };

    void BeginFrame();
    void MarkUpdateEnd();
    void MarkPresentStart();
    void MarkPresentEnd();
    void EndFrame();
    void CollectGpuTimes();
    const FrameTiming* GetFrameTiming(uint64_t frameIndex);
    double GetTimeSeconds();
    void Update();

    void BeginBlock(const std::wstring& name, CommandContext* Context = nullptr);
    void EndBlock(CommandContext* Context = nullptr);

    void DisplayFrameRate(TextContext& Text);
    void DisplayPerfGraph(GraphicsContext& Text);
    void Display(TextContext& Text, float x, float y, float w, float h);
    bool IsPaused();
}

#ifdef RELEASE
class ScopedTimer
{
public:
    ScopedTimer(const std::wstring&) {}
    ScopedTimer(const std::wstring&, CommandContext&) {}
};
#else
class ScopedTimer
{
public:
    ScopedTimer( const std::wstring& name ) : m_Context(nullptr)
    {
        EngineProfiling::BeginBlock(name);
    }
    ScopedTimer( const std::wstring& name, CommandContext& Context ) : m_Context(&Context)
    {
        EngineProfiling::BeginBlock(name, m_Context);
    }
    ~ScopedTimer()
    {
        EngineProfiling::EndBlock(m_Context);
    }

private:
    CommandContext* m_Context;
};
#endif
