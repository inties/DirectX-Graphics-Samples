#pragma once

#include "EngineProfiling.h"
#include <array>
#include <cstdio>
#include <string>
#include <wrl/client.h>
#include <dxgi1_4.h>

class GraphicsContext;

// SceneViewer owns the UI and recording policy; Core supplies frame-aligned timings.
class PerformancePanel
{
public:
    void Initialize();
    void Update();
    void Render(GraphicsContext& context);
    void Shutdown();

private:
    struct MemorySample
    {
        double TimeSeconds = 0.0;
        uint64_t WorkingSet = 0, PrivateBytes = 0, PeakWorkingSet = 0;
        uint64_t LocalUsage = 0, LocalBudget = 0, NonLocalUsage = 0;
        bool RamValid = false, LocalValid = false, NonLocalValid = false;
    };

    struct Sample
    {
        EngineProfiling::FrameTiming Timing;
        MemorySample Memory;
    };

    static constexpr size_t kHistorySize = 512;
    void Collect();
    void SampleMemory();
    void StartRecording();
    void FlushCsv(bool finish = false);
    void WriteCsv(const Sample& sample);

    std::array<Sample, kHistorySize> m_History;
    MemorySample m_Memory;
    Microsoft::WRL::ComPtr<IDXGIAdapter3> m_Adapter;
    uint64_t m_LastFrame = UINT64_MAX;
    uint64_t m_NextCsvFrame = 0;
    uint64_t m_StopCsvFrame = UINT64_MAX;
    FILE* m_Csv = nullptr;
    std::wstring m_CsvDirectory;
    std::wstring m_CsvName;
    std::string m_Message;
    bool m_Visible = true;
};
