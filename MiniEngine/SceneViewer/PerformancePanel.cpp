#include "GameCore.h"
#include "PerformancePanel.h"
#include "CommandContext.h"
#include "BufferManager.h"
#include "Display.h"
#include "GameInput.h"
#include "GraphRenderer.h"
#include "TextRenderer.h"
#include <psapi.h>
#include <shlobj.h>
#include <algorithm>
#include <cmath>
#include <vector>

#pragma comment(lib, "psapi.lib")

using EngineProfiling::GpuStatus;

namespace
{
    constexpr double kMiB = 1024.0 * 1024.0;
    const Color kCpuColor(0.25f, 0.9f, 1.0f);
    const Color kGpuColor(1.0f, 0.65f, 0.2f);
    const Color kOtherColor(0.65f, 0.8f, 0.65f);

    struct Statistics
    {
        float Average = 0, P95 = 0, Peak = 0;
    };

    Statistics Summarize(std::vector<float>& values)
    {
        Statistics result;
        if (values.empty())
            return result;
        for (float value : values)
            result.Average += value;
        result.Average /= float(values.size());
        std::sort(values.begin(), values.end());
        result.P95 = values[size_t(std::ceil(values.size() * 0.95)) - 1];
        result.Peak = values.back();
        return result;
    }
}

void PerformancePanel::Initialize()
{
    Microsoft::WRL::ComPtr<IDXGIFactory4> factory;
    if (SUCCEEDED(CreateDXGIFactory1(IID_PPV_ARGS(&factory))))
        factory->EnumAdapterByLuid(Graphics::g_Device->GetAdapterLuid(), IID_PPV_ARGS(&m_Adapter));

    // Keep profiling output outside the executable/assets directories.
    if (!CommandLineArgs::GetString(L"profile-dir", m_CsvDirectory))
        m_CsvDirectory = L"../../../../../../tmp/sceneviewer-profile";
    wchar_t absolute[MAX_PATH];
    const DWORD length = GetFullPathNameW(m_CsvDirectory.c_str(), MAX_PATH, absolute, nullptr);
    if (length > 0 && length < MAX_PATH)
        m_CsvDirectory = absolute;
    uint32_t record = 0;
    if (CommandLineArgs::GetInteger(L"profile-csv", record) && record)
        StartRecording();
    SampleMemory();
}

void PerformancePanel::SampleMemory()
{
    m_Memory = MemorySample();
    m_Memory.TimeSeconds = EngineProfiling::GetTimeSeconds();
    PROCESS_MEMORY_COUNTERS_EX counters = {};
    counters.cb = sizeof(counters);
    m_Memory.RamValid = GetProcessMemoryInfo(GetCurrentProcess(),
        reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&counters), sizeof(counters)) != FALSE;
    if (m_Memory.RamValid)
    {
        m_Memory.WorkingSet = counters.WorkingSetSize;
        m_Memory.PrivateBytes = counters.PrivateUsage;
        m_Memory.PeakWorkingSet = counters.PeakWorkingSetSize;
    }
    if (!m_Adapter)
        return;
    DXGI_QUERY_VIDEO_MEMORY_INFO info = {};
    m_Memory.LocalValid = SUCCEEDED(m_Adapter->QueryVideoMemoryInfo(0, DXGI_MEMORY_SEGMENT_GROUP_LOCAL, &info));
    if (m_Memory.LocalValid)
    {
        m_Memory.LocalUsage = info.CurrentUsage;
        m_Memory.LocalBudget = info.Budget;
    }
    m_Memory.NonLocalValid = SUCCEEDED(m_Adapter->QueryVideoMemoryInfo(0, DXGI_MEMORY_SEGMENT_GROUP_NON_LOCAL, &info));
    if (m_Memory.NonLocalValid)
        m_Memory.NonLocalUsage = info.CurrentUsage;
}

void PerformancePanel::Collect()
{
    // Refresh pending timings by original frame ID, never by the current CPU frame.
    for (auto& sample : m_History)
        if (sample.Timing.FrameIndex != UINT64_MAX && sample.Timing.Status == GpuStatus::Pending)
            if (const auto* timing = EngineProfiling::GetFrameTiming(sample.Timing.FrameIndex))
                sample.Timing = *timing;

    const uint64_t currentFrame = Graphics::GetFrameCount();
    if (currentFrame > 0 && m_LastFrame != currentFrame - 1)
    {
        if (const auto* timing = EngineProfiling::GetFrameTiming(currentFrame - 1))
        {
            auto& slot = m_History[timing->FrameIndex % kHistorySize];
            // A pathological GPU delay must not silently discard CSV rows on ring wrap.
            if (m_Csv && slot.Timing.FrameIndex == m_NextCsvFrame)
            {
                WriteCsv(slot);
                ++m_NextCsvFrame;
            }
            slot.Timing = *timing;
            slot.Memory = m_Memory;
            m_LastFrame = timing->FrameIndex;
        }
    }
    FlushCsv();
}

void PerformancePanel::Update()
{
    Collect();
    if (EngineProfiling::GetTimeSeconds() - m_Memory.TimeSeconds >= 0.5)
        SampleMemory();
    if (GameInput::IsFirstPressed(GameInput::kKey_f8))
        m_Visible = !m_Visible;
    if (GameInput::IsFirstPressed(GameInput::kKey_f9))
    {
        if (!m_Csv)
            StartRecording();
        else if (m_StopCsvFrame == UINT64_MAX)
        {
            m_StopCsvFrame = Graphics::GetFrameCount(); // exclusive end
            FlushCsv();
        }
    }
}

void PerformancePanel::StartRecording()
{
    const int result = SHCreateDirectoryExW(nullptr, m_CsvDirectory.c_str(), nullptr);
    if (result != ERROR_SUCCESS && result != ERROR_ALREADY_EXISTS && result != ERROR_FILE_EXISTS)
    {
        m_Message = "CSV directory could not be created";
        return;
    }
    SYSTEMTIME now;
    GetLocalTime(&now);
    wchar_t name[128];
    swprintf_s(name, L"SceneViewer-%04u%02u%02u-%02u%02u%02u-%03u-%lu.csv",
        now.wYear, now.wMonth, now.wDay, now.wHour, now.wMinute, now.wSecond, now.wMilliseconds, GetCurrentProcessId());
    m_CsvName = name;
    if (_wfopen_s(&m_Csv, (m_CsvDirectory + L"/" + m_CsvName).c_str(), L"wb") != 0)
    {
        m_Message = "CSV file could not be opened";
        return;
    }
    // Buffered writes avoid a filesystem flush for every rendered frame.
    setvbuf(m_Csv, nullptr, _IOFBF, 64 * 1024);
    fprintf(m_Csv, "frame_id,time_s,frame_ms,cpu_ms,update_ms,render_ms,present_ms,gpu_graphics_ms,gpu_compute_ms,gpu_status,"
        "memory_sample_s,working_set_bytes,private_bytes,peak_working_set_bytes,local_usage_bytes,local_budget_bytes,"
        "nonlocal_usage_bytes,ram_valid,local_valid,nonlocal_valid,render_width,render_height,display_width,display_height,vsync\n");
    m_NextCsvFrame = Graphics::GetFrameCount();
    m_StopCsvFrame = UINT64_MAX;
    m_Message.clear();
    Utility::Printf(L"Profiling CSV: %s/%s\n", m_CsvDirectory.c_str(), m_CsvName.c_str());
}

void PerformancePanel::WriteCsv(const Sample& sample)
{
    const auto& t = sample.Timing;
    const auto& m = sample.Memory;
    fprintf(m_Csv, "%llu,%.6f,%.4f,%.4f,%.4f,%.4f,%.4f,",
        t.FrameIndex, t.TimeSeconds, t.FrameMs, t.CpuMs, t.UpdateMs, t.RenderMs, t.PresentMs);
    if (t.Status == GpuStatus::Ready)
        fprintf(m_Csv, "%.4f,%.4f,ready,", t.GpuMs, t.ComputeMs);
    else
        fprintf(m_Csv, ",,%s,", t.Status == GpuStatus::Skipped ? "skipped" : "pending");
    fprintf(m_Csv, "%.6f,", m.TimeSeconds);
    if (m.RamValid)
        fprintf(m_Csv, "%llu,%llu,%llu,", m.WorkingSet, m.PrivateBytes, m.PeakWorkingSet);
    else
        fprintf(m_Csv, ",,,");
    if (m.LocalValid)
        fprintf(m_Csv, "%llu,%llu,", m.LocalUsage, m.LocalBudget);
    else
        fprintf(m_Csv, ",,");
    if (m.NonLocalValid)
        fprintf(m_Csv, "%llu,", m.NonLocalUsage);
    else
        fprintf(m_Csv, ",");
    fprintf(m_Csv, "%u,%u,%u,%u,%u,%u,%u,%u\n", unsigned(m.RamValid), unsigned(m.LocalValid),
        unsigned(m.NonLocalValid), t.RenderWidth, t.RenderHeight, t.DisplayWidth, t.DisplayHeight, unsigned(t.VSync));
}

void PerformancePanel::FlushCsv(bool finish)
{
    if (!m_Csv)
        return;
    while (m_LastFrame != UINT64_MAX && m_NextCsvFrame <= m_LastFrame && m_NextCsvFrame < m_StopCsvFrame)
    {
        const auto& sample = m_History[m_NextCsvFrame % kHistorySize];
        if (sample.Timing.FrameIndex != m_NextCsvFrame)
            break;
        if (!finish && sample.Timing.Status == GpuStatus::Pending)
            break;
        WriteCsv(sample);
        ++m_NextCsvFrame;
    }
    const bool error = ferror(m_Csv) != 0;
    if (finish || error || m_NextCsvFrame >= m_StopCsvFrame)
    {
        const bool closeError = fclose(m_Csv) != 0;
        m_Csv = nullptr;
        m_Message = error || closeError ? "CSV write failed (check disk space)" : "CSV saved";
    }
}

void PerformancePanel::Shutdown()
{
    // The application's normal shutdown has already waited for GPU completion.
    Collect();
    FlushCsv(true);
    m_Adapter.Reset();
}

void PerformancePanel::Render(GraphicsContext& context)
{
    if (!m_Visible)
        return;

    constexpr uint32_t count = uint32_t(kHistorySize);
    std::array<float, count> cpu, gpu, frame, ram, commit, local, budget;
    cpu.fill(-1); gpu.fill(-1); frame.fill(-1); ram.fill(-1); commit.fill(-1); local.fill(-1); budget.fill(-1);
    std::vector<float> cpuValues, gpuValues;
    cpuValues.reserve(count); gpuValues.reserve(count);
    uint32_t pending = 0, skipped = 0;
    const Sample* latestGpu = nullptr;
    if (m_LastFrame != UINT64_MAX)
    {
        const uint64_t available = std::min<uint64_t>(m_LastFrame + 1, count);
        for (uint64_t i = 0; i < available; ++i)
        {
            const uint64_t id = m_LastFrame + 1 - available + i;
            const auto& sample = m_History[id % count];
            const auto& t = sample.Timing;
            const auto& m = sample.Memory;
            const size_t x = size_t(count - available + i);
            cpu[x] = t.CpuMs;
            frame[x] = t.FrameMs;
            cpuValues.push_back(t.CpuMs);
            if (t.Status == GpuStatus::Ready)
            {
                gpu[x] = t.GpuMs;
                gpuValues.push_back(t.GpuMs);
                latestGpu = &sample;
            }
            else if (t.Status == GpuStatus::Pending)
                ++pending;
            else
                ++skipped;
            if (m.RamValid)
            {
                ram[x] = float(m.WorkingSet / kMiB);
                commit[x] = float(m.PrivateBytes / kMiB);
            }
            if (m.LocalValid)
            {
                local[x] = float(m.LocalUsage / kMiB);
                budget[x] = float(m.LocalBudget / kMiB);
            }
        }
    }
    const auto cpuStats = Summarize(cpuValues);
    const auto gpuStats = Summarize(gpuValues);
    const float timeScale = std::max(16.67f, std::max(*std::max_element(frame.begin(), frame.end()),
        std::max(cpuStats.Peak, gpuStats.Peak)) * 1.1f);
    const float ramScale = std::max(1.0f, std::max(*std::max_element(ram.begin(), ram.end()),
        *std::max_element(commit.begin(), commit.end())) * 1.1f);
    const float vramScale = std::max(1.0f, std::max(*std::max_element(local.begin(), local.end()),
        *std::max_element(budget.begin(), budget.end())) * 1.1f);
    const float sx = Graphics::g_OverlayBuffer.GetWidth() / 1920.0f;
    const float sy = Graphics::g_OverlayBuffer.GetHeight() / 1080.0f;
    auto plot = [&](const std::array<float, count>& values, float y, float scale, Color color, bool background)
    {
        D3D12_VIEWPORT viewport = { 1230.0f * sx, y * sy, 660.0f * sx, 125.0f * sy, 0.0f, 1.0f };
        GraphRenderer::DrawHistory(context, values.data(), count, viewport, scale, color, background);
    };
    plot(frame, 450, timeScale, kOtherColor, true);
    plot(cpu, 450, timeScale, kCpuColor, false);
    plot(gpu, 450, timeScale, kGpuColor, false);
    plot(ram, 640, ramScale, kCpuColor, true);
    plot(commit, 640, ramScale, kGpuColor, false);
    plot(local, 830, vramScale, kGpuColor, true);
    plot(budget, 830, vramScale, kOtherColor, false);
    context.SetViewportAndScissor(0, 0, Graphics::g_OverlayBuffer.GetWidth(), Graphics::g_OverlayBuffer.GetHeight());

    TextContext text(context);
    text.Begin();
    text.SetTextSize(19);
    text.ResetCursor(1230, 40);
    text.DrawString("SCENEVIEWER PERFORMANCE   F8: panel   F9: CSV\n");
    text.DrawString("                     Now       Avg       P95      Peak\n");
    if (m_LastFrame != UINT64_MAX)
    {
        const auto& t = m_History[m_LastFrame % count].Timing;
        text.SetColor(kCpuColor);
        text.DrawFormattedString("CPU work (ms)   %8.2f  %8.2f  %8.2f  %8.2f\n", t.CpuMs, cpuStats.Average, cpuStats.P95, cpuStats.Peak);
        text.SetColor(kGpuColor);
        if (latestGpu)
            text.DrawFormattedString("GPU gfx (ms)    %8.2f  %8.2f  %8.2f  %8.2f\n",
                latestGpu->Timing.GpuMs, gpuStats.Average, gpuStats.P95, gpuStats.Peak);
        else
            text.DrawString("GPU gfx (ms)    waiting for completed queries\n");
        text.SetColor(Color(1.0f, 1.0f, 1.0f));
        text.DrawFormattedString("Frame %.2f ms | %.1f FPS | Present %.2f ms\n",
            t.FrameMs, t.FrameMs > 0 ? 1000.0f / t.FrameMs : 0.0f, t.PresentMs);
        text.DrawFormattedString("CPU update %.2f ms | render/submit %.2f ms\n", t.UpdateMs, t.RenderMs);
        text.DrawFormattedString("Render %ux%u | VSync %s | CPU frame %llu\n",
            t.RenderWidth, t.RenderHeight, t.VSync ? "on" : "off", t.FrameIndex);
    }
    if (latestGpu)
        text.DrawFormattedString("GPU frame %llu | compute %.2f ms (separate)\n", latestGpu->Timing.FrameIndex, latestGpu->Timing.ComputeMs);
    text.DrawFormattedString("History: %u pending, %u skipped GPU samples\n", pending, skipped);
    if (m_Memory.RamValid)
    {
        text.DrawFormattedString("RAM working set %.1f MiB | private %.1f MiB\n", m_Memory.WorkingSet / kMiB, m_Memory.PrivateBytes / kMiB);
        text.DrawFormattedString("RAM peak working set %.1f MiB\n", m_Memory.PeakWorkingSet / kMiB);
    }
    else
        text.DrawString("RAM unavailable\n");
    if (m_Memory.LocalValid)
        text.DrawFormattedString("VRAM local %.1f / %.1f MiB (usage / budget)\n", m_Memory.LocalUsage / kMiB, m_Memory.LocalBudget / kMiB);
    else
        text.DrawString("VRAM local unavailable\n");
    if (m_Memory.NonLocalValid)
        text.DrawFormattedString("GPU non-local %.1f MiB | memory sample 0.5 s\n", m_Memory.NonLocalUsage / kMiB);
    else
        text.DrawString("GPU non-local unavailable\n");
    text.DrawString(m_Csv ? (m_StopCsvFrame == UINT64_MAX ? "CSV: RECORDING\n" : "CSV: finishing pending GPU frames\n") : "CSV: off\n");
    if (!m_Message.empty())
        text.DrawString(m_Message + "\n");
    if (!m_CsvName.empty())
        text.DrawString(m_CsvName);
    auto label = [&](float y, const char* title, float scale)
    {
        text.ResetCursor(1230, y);
        text.DrawFormattedString("%s | 0 - %.1f\n", title, scale);
    };
    label(420, "CPU cyan / GPU orange / frame green (ms)", timeScale);
    label(610, "RAM working set cyan / private orange (MiB)", ramScale);
    label(800, "VRAM local orange / budget green (MiB)", vramScale);
    text.ResetCursor(1230, 975);
    text.DrawString("Last 512 frames; GPU gaps are missing samples.\n");
    text.DrawString("CPU excludes Present; GPU includes queue idle gaps.");
    text.End();
}
