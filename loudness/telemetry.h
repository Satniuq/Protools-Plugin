#pragma once

#include "meter.h"

#include <windows.h>

#include <cstddef>
#include <cstdint>
#include <string>

namespace loudness {

inline constexpr std::uint32_t telemetryVersion = 1;

struct Telemetry {
    volatile LONG sequence;
    std::uint32_t version;
    std::uint64_t frames;
    std::uint64_t droppedFrames;
    std::uint32_t sampleRate;
    std::uint32_t active;
    Metrics metrics;
};

static_assert(sizeof(Telemetry) == 72 && offsetof(Telemetry, metrics) == 32);

inline std::wstring telemetryName() {
    return L"Local\\ProToolsLoudnessProbe-v1-" + std::to_wstring(GetCurrentProcessId());
}

inline std::wstring resetEventName() {
    return L"Local\\ProToolsLoudnessProbe-reset-v1-" + std::to_wstring(GetCurrentProcessId());
}

} // namespace loudness
