#include "telemetry.h"

#include "pluginterfaces/base/ibstream.h"
#include "public.sdk/source/main/pluginfactory.h"
#include "public.sdk/source/vst/vstaudioeffect.h"
#include "public.sdk/source/vst/vsteditcontroller.h"

#include <array>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <thread>

namespace {

using namespace Steinberg;
using namespace Steinberg::Vst;

const FUID processorId(0x216E8AC5, 0x5DAB4339, 0x91E205BF, 0x7087A494);
const FUID controllerId(0xC95BC8BA, 0xBB194591, 0x9FE839B8, 0xB34FB138);

constexpr std::size_t packetFrames = 1024;
constexpr std::size_t packetCount = 128;

struct Packet {
    std::size_t frames = 0;
    std::array<float, packetFrames * 2> samples;
};

std::atomic_flag publisherInUse = ATOMIC_FLAG_INIT;

class Publisher {
public:
    Publisher() = default;
    Publisher(const Publisher&) = delete;
    Publisher& operator=(const Publisher&) = delete;
    ~Publisher() { close(); }

    bool open() {
        if (publisherInUse.test_and_set(std::memory_order_acq_rel)) {
            return false;
        }
        ownsSlot_ = true;
        const auto name = loudness::telemetryName();
        mapping_ = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
                                      0, sizeof(loudness::Telemetry), name.c_str());
        if (mapping_) {
            data_ = static_cast<loudness::Telemetry*>(MapViewOfFile(
                mapping_, FILE_MAP_WRITE, 0, 0, sizeof(loudness::Telemetry)));
        }
        const auto resetName = loudness::resetEventName();
        reset_ = CreateEventW(nullptr, FALSE, FALSE, resetName.c_str());
        if (!data_ || !reset_) {
            close();
        }
        return data_ != nullptr;
    }

    bool takeReset() const noexcept { return WaitForSingleObject(reset_, 0) == WAIT_OBJECT_0; }

    void write(std::uint64_t frames, std::uint64_t dropped, std::uint32_t rate,
               bool active, const loudness::Metrics& metrics) noexcept {
        // Single writer, with both interlocked increments acting as full barriers.
        const LONG sequence = data_->sequence;
        if (sequence & 1) {
            InterlockedIncrement(&data_->sequence);
        }
        InterlockedIncrement(&data_->sequence);
        data_->version = loudness::telemetryVersion;
        data_->frames = frames;
        data_->droppedFrames = dropped;
        data_->sampleRate = rate;
        data_->active = active;
        data_->metrics = metrics;
        InterlockedIncrement(&data_->sequence);
    }

    void close() noexcept {
        if (data_) {
            write(data_->frames, data_->droppedFrames, data_->sampleRate, false, data_->metrics);
            UnmapViewOfFile(data_);
            data_ = nullptr;
        }
        if (mapping_) {
            CloseHandle(mapping_);
            mapping_ = nullptr;
        }
        if (reset_) {
            CloseHandle(reset_);
            reset_ = nullptr;
        }
        if (ownsSlot_) {
            publisherInUse.clear(std::memory_order_release);
            ownsSlot_ = false;
        }
    }

private:
    HANDLE mapping_ = nullptr;
    HANDLE reset_ = nullptr;
    loudness::Telemetry* data_ = nullptr;
    bool ownsSlot_ = false;
};

class Probe final : public AudioEffect {
public:
    Probe() { setControllerClass(controllerId); }
    ~Probe() override { stopMeter(); }

    static FUnknown* create(void*) { return static_cast<IAudioProcessor*>(new Probe); }

    tresult PLUGIN_API initialize(FUnknown* context) override {
        const auto result = AudioEffect::initialize(context);
        if (result == kResultOk) {
            addAudioInput(STR16("Input"), SpeakerArr::kStereo);
            addAudioOutput(STR16("Output"), SpeakerArr::kStereo);
        }
        return result;
    }

    tresult PLUGIN_API setBusArrangements(SpeakerArrangement* inputs, int32 inputCount,
                                         SpeakerArrangement* outputs, int32 outputCount) override {
        if (inputCount != 1 || outputCount != 1 || inputs[0] != outputs[0] ||
            (inputs[0] != SpeakerArr::kMono && inputs[0] != SpeakerArr::kStereo)) {
            return kResultFalse;
        }
        return AudioEffect::setBusArrangements(inputs, inputCount, outputs, outputCount);
    }

    tresult PLUGIN_API canProcessSampleSize(int32 size) override {
        return size == kSample32 || size == kSample64 ? kResultTrue : kResultFalse;
    }

    tresult PLUGIN_API getState(IBStream* stream) override {
        uint32 version = 1;
        return stream ? stream->write(&version, sizeof(version)) : kInvalidArgument;
    }

    tresult PLUGIN_API setState(IBStream* stream) override {
        // The meter starts fresh on activation. No settings need restoration.
        return stream ? kResultOk : kInvalidArgument;
    }

    tresult PLUGIN_API setActive(TBool active) override {
        stopMeter();
        const auto result = AudioEffect::setActive(active);
        if (active && result == kResultOk && processSetup.sampleRate > 0) {
            try {
                const auto channels = SpeakerArr::getChannelCount(getAudioInput(0)->getArrangement());
                const auto rate = static_cast<unsigned>(processSetup.sampleRate);
                if (publisher_.open()) {
                    head_.store(0, std::memory_order_relaxed);
                    tail_.store(0, std::memory_order_relaxed);
                    dropped_.store(0, std::memory_order_relaxed);
                    running_.store(true, std::memory_order_release);
                    thread_ = std::thread([this, channels, rate] { measure(channels, rate); });
                }
            } catch (...) {
                stopMeter();
            }
        }
        return result;
    }

    tresult PLUGIN_API process(ProcessData& data) override {
        if (data.numSamples <= 0 || data.numInputs != 1 || data.numOutputs != 1) {
            return kResultOk;
        }
        const auto& input = data.inputs[0];
        auto& output = data.outputs[0];
        if (input.numChannels != output.numChannels || input.numChannels < 1 ||
            input.numChannels > 2) {
            return kResultFalse;
        }
        output.silenceFlags = input.silenceFlags;
        if (data.symbolicSampleSize == kSample64) {
            passThrough(input.channelBuffers64, output.channelBuffers64, input, data.numSamples);
        } else {
            passThrough(input.channelBuffers32, output.channelBuffers32, input, data.numSamples);
        }
        return kResultOk;
    }

private:
    template <class Sample>
    void passThrough(Sample** source, Sample** target, const AudioBusBuffers& input,
                     std::size_t frames) noexcept {
        const auto channels = static_cast<unsigned>(input.numChannels);
        for (unsigned channel = 0; channel < channels; ++channel) {
            if (target[channel] != source[channel]) {
                if (input.silenceFlags & (1ull << channel)) {
                    std::fill_n(target[channel], frames, Sample{0});
                } else {
                    std::copy_n(source[channel], frames, target[channel]);
                }
            }
        }
        if (!running_.load(std::memory_order_relaxed)) {
            return;
        }
        for (std::size_t offset = 0; offset < frames;) {
            const auto head = head_.load(std::memory_order_relaxed);
            const auto next = (head + 1) % packetCount;
            if (next == tail_.load(std::memory_order_acquire)) {
                dropped_.fetch_add(frames - offset, std::memory_order_relaxed);
                return;
            }
            auto& packet = queue_[head];
            packet.frames = std::min(frames - offset, packetFrames);
            for (unsigned channel = 0; channel < channels; ++channel) {
                const bool silent = input.silenceFlags & (1ull << channel);
                for (std::size_t frame = 0; frame < packet.frames; ++frame) {
                    packet.samples[frame * channels + channel] = silent ? 0.0f :
                        static_cast<float>(source[channel][offset + frame]);
                }
            }
            offset += packet.frames;
            head_.store(next, std::memory_order_release);
        }
    }

    void measure(unsigned channels, unsigned rate) noexcept {
        try {
            auto meter = std::make_unique<loudness::Meter>(channels, rate);
            publisher_.write(0, 0, rate, true, {});
            const auto interval = std::max(1u, rate / 10);
            std::uint64_t nextReport = interval;
            for (;;) {
                if (publisher_.takeReset()) {
                    meter = std::make_unique<loudness::Meter>(channels, rate);
                    dropped_.store(0, std::memory_order_relaxed);
                    nextReport = interval;
                    publisher_.write(0, 0, rate, true, {});
                }
                const auto tail = tail_.load(std::memory_order_relaxed);
                if (tail == head_.load(std::memory_order_acquire)) {
                    if (!running_.load(std::memory_order_acquire)) {
                        break;
                    }
                    std::this_thread::sleep_for(std::chrono::milliseconds(4));
                    continue;
                }
                const auto& packet = queue_[tail];
                const bool added = meter->add(packet.samples.data(), packet.frames);
                if (!added) {
                    dropped_.fetch_add(packet.frames, std::memory_order_relaxed);
                }
                tail_.store((tail + 1) % packetCount, std::memory_order_release);
                if (meter->frames() >= nextReport) {
                    publisher_.write(meter->frames(), dropped_.load(std::memory_order_relaxed),
                                     rate, true, meter->read());
                    nextReport = (meter->frames() / interval + 1) * interval;
                }
            }
            publisher_.write(meter->frames(), dropped_.load(std::memory_order_relaxed),
                             rate, false, meter->read());
        } catch (...) {
            running_.store(false, std::memory_order_release);
        }
    }

    void stopMeter() noexcept {
        running_.store(false, std::memory_order_release);
        if (thread_.joinable()) {
            thread_.join();
        }
        publisher_.close();
    }

    std::array<Packet, packetCount> queue_;
    std::atomic<std::size_t> head_{0};
    std::atomic<std::size_t> tail_{0};
    std::atomic<std::uint64_t> dropped_{0};
    std::atomic<bool> running_{false};
    Publisher publisher_;
    std::thread thread_;
};

class Controller final : public EditController {
public:
    static FUnknown* create(void*) { return static_cast<IEditController*>(new Controller); }
};

} // namespace

BEGIN_FACTORY_DEF("Pro Tools Loudness Project", "", "")
    DEF_CLASS2(INLINE_UID_FROM_FUID(processorId), PClassInfo::kManyInstances,
               kVstAudioEffectClass, "Loudness Probe", kDistributable,
               "Fx|Analyzer", "0.1.0", kVstVersionString, Probe::create)
    DEF_CLASS2(INLINE_UID_FROM_FUID(controllerId), PClassInfo::kManyInstances,
               kVstComponentControllerClass, "Loudness Probe Controller", 0,
               "", "0.1.0", kVstVersionString, Controller::create)
END_FACTORY
