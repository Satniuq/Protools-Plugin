#include "telemetry.h"

#include "pluginterfaces/vst/ivstaudioprocessor.h"
#include "public.sdk/source/vst/hosting/hostclasses.h"
#include "public.sdk/source/vst/hosting/module.h"

#include <array>
#include <chrono>
#include <cstring>
#include <iostream>
#include <thread>

namespace {

using namespace Steinberg;
using namespace Steinberg::Vst;

constexpr int block = 960;
constexpr int rate = 48000;

void require(bool condition, const char* message) {
    if (!condition) {
        throw std::runtime_error(message);
    }
}

struct Reader {
    explicit Reader(DWORD pid) : handle(OpenFileMappingW(FILE_MAP_READ, FALSE,
                                    (L"Local\\ProToolsLoudnessProbe-v1-" + std::to_wstring(pid)).c_str())) {
        if (handle) {
            data = static_cast<const loudness::Telemetry*>(MapViewOfFile(
                handle, FILE_MAP_READ, 0, 0, sizeof(loudness::Telemetry)));
        }
    }
    ~Reader() {
        if (data) {
            UnmapViewOfFile(data);
        }
        if (handle) {
            CloseHandle(handle);
        }
    }

    loudness::Telemetry waitForFrames(std::uint64_t minimum, std::uint64_t maximum) const {
        require(data != nullptr, "VST3 did not open the telemetry channel");
        for (int attempt = 0; attempt < 100; ++attempt) {
            const auto before = data->sequence;
            MemoryBarrier();
            loudness::Telemetry value{};
            std::memcpy(&value, data, sizeof(value));
            MemoryBarrier();
            if (!(before & 1) && before == data->sequence &&
                value.frames >= minimum && value.frames <= maximum) {
                return value;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        throw std::runtime_error("Meter did not process all test samples");
    }

    loudness::Telemetry atLeast(std::uint64_t frames) const {
        return waitForFrames(frames, std::numeric_limits<std::uint64_t>::max());
    }

    HANDLE handle;
    const loudness::Telemetry* data = nullptr;
};

void playTone(IAudioProcessor& processor, int seconds, float amplitude) {
    std::array<float, block> input{};
    std::array<float, block> output{};
    for (int n = 0; n < block; ++n) {
        input[n] = amplitude * static_cast<float>(std::sin(6.283185307179586 * n / 48));
    }
    float* source = input.data();
    float* target = output.data();
    AudioBusBuffers in{};
    in.numChannels = 1;
    in.channelBuffers32 = &source;
    AudioBusBuffers out{};
    out.numChannels = 1;
    out.channelBuffers32 = &target;
    ProcessData data{};
    data.symbolicSampleSize = kSample32;
    data.processMode = kRealtime;
    data.numSamples = block;
    data.numInputs = data.numOutputs = 1;
    data.inputs = &in;
    data.outputs = &out;
    for (int i = 0; i < seconds * rate / block; ++i) {
        require(processor.process(data) == kResultOk, "VST3 processing failed");
        require(input == output, "VST3 changed the input samples");
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
}

} // namespace

int main(int argc, char** argv) {
    try {
        require(argc == 2, "Usage: probe_smoke <VST3 bundle>");
        std::string error;
        const auto module = VST3::Hosting::Module::create(argv[1], error);
        require(module != nullptr, error.c_str());
        const auto& factory = module->getFactory();
        const auto types = factory.classInfos();
        const auto effect = std::find_if(types.begin(), types.end(), [](const auto& entry) {
            return entry.category() == kVstAudioEffectClass;
        });
        require(effect != types.end(), "VST3 effect class not found");
        auto host = owned(new HostApplication);
        factory.setHostContext(host);
        const auto component = factory.createInstance<IComponent>(effect->ID());
        require(component && component->initialize(host) == kResultOk, "VST3 init failed");
        FUnknownPtr<IAudioProcessor> processor(component);
        require(processor != nullptr, "VST3 has no audio processor");
        SpeakerArrangement format = SpeakerArr::kMono;
        require(processor->setBusArrangements(&format, 1, &format, 1) == kResultOk,
                "VST3 cannot process a mono bus");
        ProcessSetup setup{kRealtime, kSample32, block, rate};
        require(processor->setupProcessing(setup) == kResultOk, "VST3 setup failed");
        require(component->setActive(true) == kResultOk, "VST3 activation failed");
        processor->setProcessing(true);
        Reader reader(GetCurrentProcessId());

        playTone(*processor, 4, 0.1f);
        const auto baseline = reader.atLeast(4 * rate);
        playTone(*processor, 4, 0.05f);
        const auto reduced = reader.atLeast(8 * rate);
        const HANDLE reset = OpenEventW(EVENT_MODIFY_STATE, FALSE, loudness::resetEventName().c_str());
        require(reset != nullptr, "VST3 did not open the reset event");
        const bool signalled = SetEvent(reset) != FALSE;
        CloseHandle(reset);
        require(signalled, "Unable to request a measurement reset");
        require(reader.waitForFrames(0, 0).active, "Reset did not preserve the active meter");
        playTone(*processor, 1, 0.05f);
        const auto afterReset = reader.atLeast(rate);
        processor->setProcessing(false);
        component->setActive(false);
        component->terminate();

        require(baseline.version == loudness::telemetryVersion && baseline.sampleRate == rate,
                "Telemetry format mismatch");
        require(std::abs(baseline.metrics.integrated - (-23.0)) < 0.1, "Wrong baseline LUFS");
        require(std::abs(baseline.metrics.truePeak - (-20.0)) < 0.1, "Wrong true peak");
        require(std::abs(baseline.metrics.momentary - reduced.metrics.momentary - 6.0206) < 0.1,
                "Meter failed to track the 6 dB level change");
        require(!reduced.droppedFrames, "VST3 dropped test samples");
        require(std::abs(afterReset.metrics.integrated - reduced.metrics.momentary) < 0.1,
                "Integrated measurement retained data from before the reset");
        std::cout << "Sample-exact pass-through, " << baseline.metrics.integrated << " LUFS, "
                  << baseline.metrics.truePeak << " dBTP, reduced to "
                  << reduced.metrics.momentary << " LUFS-M, zero dropped frames, reset verified\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
