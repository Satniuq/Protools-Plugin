#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <stdexcept>

#include <ebur128.h>

namespace loudness {

inline constexpr double unavailable = std::numeric_limits<double>::quiet_NaN();

struct Metrics {
    double momentary = unavailable;
    double shortTerm = unavailable;
    double integrated = unavailable;
    double truePeak = unavailable;
    double range = unavailable;
};

class Meter {
public:
    Meter(unsigned channels, unsigned sampleRate)
        : channels_(channels), sampleRate_(sampleRate), state_(
              ebur128_init(channels, sampleRate, EBUR128_MODE_I | EBUR128_MODE_LRA |
                          EBUR128_MODE_TRUE_PEAK | EBUR128_MODE_HISTOGRAM)) {
        if (!state_) {
            throw std::runtime_error("Unable to initialize the loudness meter");
        }
    }

    bool add(const float* interleaved, std::size_t frames) noexcept {
        if (ebur128_add_frames_float(state_.get(), interleaved, frames) != EBUR128_SUCCESS) {
            return false;
        }
        frames_ += frames;
        return true;
    }

    std::uint64_t frames() const noexcept { return frames_; }

    Metrics read() const noexcept {
        Metrics result;
        if (frames_ * 5 >= static_cast<std::uint64_t>(sampleRate_) * 2) {
            ebur128_loudness_momentary(state_.get(), &result.momentary);
            ebur128_loudness_global(state_.get(), &result.integrated);
        }
        if (frames_ >= 3ull * sampleRate_) {
            ebur128_loudness_shortterm(state_.get(), &result.shortTerm);
            ebur128_loudness_range(state_.get(), &result.range);
        }
        double peak = 0;
        for (unsigned channel = 0; channel < channels_; ++channel) {
            double channelPeak = 0;
            if (ebur128_true_peak(state_.get(), channel, &channelPeak) == EBUR128_SUCCESS) {
                peak = std::max(peak, channelPeak);
            }
        }
        if (frames_) {
            result.truePeak = peak > 0 ? 20 * std::log10(peak)
                                       : -std::numeric_limits<double>::infinity();
        }
        return result;
    }

private:
    struct Destroy {
        void operator()(ebur128_state* state) const noexcept { ebur128_destroy(&state); }
    };

    const unsigned channels_;
    const unsigned sampleRate_;
    std::unique_ptr<ebur128_state, Destroy> state_;
    std::uint64_t frames_ = 0;
};

} // namespace loudness
