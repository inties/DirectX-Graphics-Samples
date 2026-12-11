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

#include "GameCore.h"

class CommandContext;

namespace GpuTimeManager
{
    void Initialize( uint32_t MaxNumTimers = 4096 );
    void Shutdown();

    // Reserve a unique timer index
    uint32_t NewTimer(void);

    // Write start and stop time stamps on the GPU timeline
    void StartTimer(CommandContext& Context, uint32_t TimerIdx);
    void StopTimer(CommandContext& Context, uint32_t TimerIdx);

    // A busy query ring skips profiling for this frame instead of waiting for the GPU.
    bool BeginFrame(uint64_t FrameIndex);
    void EndFrame(void);

    // Drain completed frames in order. Never map or reuse a slot before both queues finish.
    bool BeginReadBack(void);
    void EndReadBack(void);
    uint64_t GetReadBackFrameIndex(void);

    // Returns seconds. Timer 0 is the graphics frame interval; missing scopes return zero.
    float GetTime(uint32_t TimerIdx);
    float GetComputeFrameTime(void);
}
