"""Preview smooth dialogue gain changes at an integrated loudness target."""

import argparse
from array import array
import csv
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
from tempfile import TemporaryDirectory


SAMPLE_RATE = 48000
STEP = 0.1
STEP_SAMPLES = round(STEP * SAMPLE_RATE)
WINDOW_STEPS = 4
MIN_GAIN = -6.0
MAX_GAIN = 6.0
RISE_PER_STEP = 1.0 * STEP
FALL_PER_STEP = 2.0 * STEP
VOICE_GATE = -43.0
INTEGRATED_TOLERANCE = 0.05
TRUE_PEAK_CEILING = -1.0
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def audio_format(source):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=channels,sample_rate", "-of", "json", str(source)],
        capture_output=True, check=True, creationflags=NO_CONSOLE,
    )
    streams = json.loads(result.stdout)["streams"]
    if not streams or streams[0]["channels"] not in (1, 2):
        raise ValueError("Use a mono or stereo voice track")
    if int(streams[0]["sample_rate"]) != SAMPLE_RATE:
        raise ValueError("Use a voice track at 48 kHz")
    return streams[0]["channels"]


def measure(source):
    filters = "ebur128=metadata=1:peak=true,ametadata=print:file=-"
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-af", filters, "-f", "null", "-"],
        capture_output=True, check=True, text=True, creationflags=NO_CONSOLE,
    )
    readings = {}
    for metric in ("M", "I", "true_peak"):
        readings[metric] = [float(value) for value in re.findall(
            rf"^lavfi\.r128\.{metric}=(-?[\d.]+)$", result.stdout, re.MULTILINE,
        )]
    if len(readings["M"]) < WINDOW_STEPS or not readings["I"] or not readings["true_peak"]:
        raise ValueError("At least 400 ms of measurable audio is required")
    peak = max(readings["true_peak"])
    return readings["M"], readings["I"][-1], 20 * math.log10(peak) if peak else -math.inf


def plan_gain(momentary):
    voiced = [level for level in momentary if level > VOICE_GATE]
    if not voiced:
        raise ValueError("No dialogue above the analysis gate")
    reference = statistics.median(voiced)

    desired = [0.0]
    gain = 0.0
    for index, level in enumerate(momentary):
        if level > VOICE_GATE:
            # Use nearby speech with a short lookahead to approach changes early.
            neighbours = momentary[max(0, index - 2):index + 7]
            local = statistics.median(value for value in neighbours if value > VOICE_GATE)
            error = reference - local
            # Keep most of the difference between phrases and ignore small changes.
            correction = 0.35 * math.copysign(max(0.0, abs(error) - 1.0), error)
            target = max(-2.0, min(2.0, correction))
            change = 0.22 * (target - gain)
            gain += max(-FALL_PER_STEP, min(RISE_PER_STEP, change))
        desired.append(gain)

    return desired


def render(source, destination, channels, curve):
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-f", "f32le", "-"],
        capture_output=True, check=True, creationflags=NO_CONSOLE,
    )
    samples = array("f")
    samples.frombytes(decoded.stdout)
    del decoded
    stride = STEP_SAMPLES * channels
    for block, first in enumerate(range(0, len(samples), stride)):
        start = curve[min(block, len(curve) - 1)]
        end = curve[min(block + 1, len(curve) - 1)]
        gain = 10 ** (start / 20)
        step_gain = 10 ** ((end - start) / (20 * STEP_SAMPLES))
        for frame in range(first, min(first + stride, len(samples)), channels):
            for channel in range(channels):
                samples[frame + channel] *= gain
            gain *= step_gain

    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "f32le", "-ar", str(SAMPLE_RATE),
         "-ac", str(channels), "-i", "-", "-c:a", "pcm_s24le", str(destination)],
        input=samples.tobytes(), check=True, capture_output=True, creationflags=NO_CONSOLE,
    )


def render_to_target(source, preview, channels, input_report, target, gain_limits=(MIN_GAIN, MAX_GAIN)):
    moments, integrated, _ = input_report
    ride = plan_gain(moments)
    minimum_gain, maximum_gain = gain_limits
    minimum_trim = minimum_gain - max(ride)
    maximum_trim = maximum_gain - min(ride)
    trim = target - integrated

    # Re-measure after riding the fader because gain changes affect the loudness gate.
    for _ in range(6):
        trim = max(minimum_trim, min(maximum_trim, trim))
        curve = [max(minimum_gain, min(maximum_gain, gain + trim)) for gain in ride]
        preview.unlink(missing_ok=True)
        render(source, preview, channels, curve)
        report = measure(preview)
        rendered_moments, measured, peak = report
        if len(rendered_moments) != len(moments):
            raise ValueError("The preview changed the length of the input")
        error = target - measured
        if abs(error) <= INTEGRATED_TOLERANCE:
            if peak > TRUE_PEAK_CEILING:
                raise ValueError(f"Integrated target reached, but true peak exceeds {TRUE_PEAK_CEILING:g} dBTP ({peak:.2f} dBTP)")
            return curve, report
        updated_trim = max(minimum_trim, min(maximum_trim, trim + error))
        if updated_trim == trim:
            break
        trim = updated_trim

    raise ValueError(f"Cannot reach {target:g} LUFS-I within the gain limits ({measured:.2f} LUFS-I measured)")


def write_gain_curve(destination, curve, sample_count=None):
    if sample_count is None:
        sample_count = (len(curve) - 1) * STEP_SAMPLES
    writer = csv.writer(destination)
    writer.writerow(["seconds", "gain_db"])
    for frame in range(0, sample_count, STEP_SAMPLES):
        index = min(frame // STEP_SAMPLES, len(curve) - 1)
        writer.writerow([f"{frame / SAMPLE_RATE:.9f}", f"{curve[index]:.3f}"])
    index, remainder = divmod(sample_count, STEP_SAMPLES)
    first = curve[min(index, len(curve) - 1)]
    last = curve[min(index + 1, len(curve) - 1)]
    final = first + (last - first) * remainder / STEP_SAMPLES
    writer.writerow([f"{sample_count / SAMPLE_RATE:.9f}", f"{final:.3f}"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--target", type=float, default=-23.0, help="integrated LUFS target")
    args = parser.parse_args()
    curve_path = args.output.with_suffix(".csv")
    if args.output.suffix.lower() != ".wav" or args.output.exists() or curve_path.exists():
        parser.error("provide a new .wav path with no existing .csv companion")
    if not math.isfinite(args.target):
        parser.error("the target must be finite")

    try:
        channels = audio_format(args.source)
        input_report = measure(args.source)
        with TemporaryDirectory(dir=args.output.parent) as scratch:
            preview = Path(scratch) / "preview.wav"
            curve, output_report = render_to_target(args.source, preview, channels, input_report, args.target)
            with curve_path.open("x", newline="", encoding="utf-8") as destination:
                try:
                    write_gain_curve(destination, curve)
                    destination.flush()
                except OSError:
                    destination.close()
                    curve_path.unlink()
                    raise
            try:
                preview.rename(args.output)
            except OSError:
                curve_path.unlink()
                raise
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")

    for label, (momentary, integrated, peak) in (("Before", input_report), ("After", output_report)):
        print(f"{label}: {integrated:.2f} LUFS-I, {max(momentary):.2f} LUFS-M max, {peak:.2f} dBTP")
    print(f"Gain: {min(curve):+.2f} to {max(curve):+.2f} dB")


if __name__ == "__main__":
    main()
