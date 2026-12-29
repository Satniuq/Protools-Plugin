"""Preview smooth dialogue gain changes against a momentary LUFS ceiling."""

import argparse
from array import array
from concurrent.futures import ThreadPoolExecutor
import csv
from itertools import repeat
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
RISE_PER_STEP = 2.0 * STEP
FALL_PER_STEP = 4.0 * STEP
VOICE_GATE = -43.0
CEILING_MARGIN = 1.0
TRUE_PEAK_CEILING = -1.0


def audio_format(source):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=channels,sample_rate", "-of", "json", str(source)],
        capture_output=True, check=True,
    )
    streams = json.loads(result.stdout)["streams"]
    if not streams or streams[0]["channels"] not in (1, 2):
        raise ValueError("Use a mono or stereo voice track")
    if int(streams[0]["sample_rate"]) != SAMPLE_RATE:
        raise ValueError("Use a voice track at 48 kHz")
    return streams[0]["channels"]


def measure(source, delay_ms=0):
    # Stagger the meter's 100 ms reports to inspect intermediate windows.
    filters = f"adelay={delay_ms}:all=1,ebur128=metadata=1:peak=true,ametadata=print:file=-"
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-af", filters, "-f", "null", "-"],
        capture_output=True, check=True, text=True,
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


def finer_peaks(source, first_report):
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = [first_report, *pool.map(measure, repeat(source), range(10, 100, 10))]
    return max(max(levels) for levels, _, _ in reports), max(peak for _, _, peak in reports)


def plan_gain(momentary, ceiling):
    if not any(level > VOICE_GATE for level in momentary):
        raise ValueError("No dialogue above the analysis gate")

    desired = [0.0]
    gain = 0.0
    for index, level in enumerate(momentary):
        if level > VOICE_GATE:
            neighbours = momentary[max(0, index - 3):index + 4]
            local = statistics.median(value for value in neighbours if value > VOICE_GATE)
            error = ceiling - 4.0 - local
            # Keep some of the difference between phrases and ignore small changes.
            correction = 0.7 * math.copysign(max(0.0, abs(error) - 0.75), error)
            target = max(MIN_GAIN, min(MAX_GAIN, correction))
            change = 0.22 * (target - gain)
            gain += max(-FALL_PER_STEP, min(RISE_PER_STEP, change))
        desired.append(gain)

    # Cap every gain point that contributes to each measured 400 ms window.
    upper = [MAX_GAIN] * len(desired)
    for index, level in enumerate(momentary):
        cap = ceiling - CEILING_MARGIN - level
        for point in range(max(0, index - WINDOW_STEPS + 1), index + 2):
            upper[point] = min(upper[point], cap)

    # Anticipate reductions, then allow the gain to recover gradually.
    for point in range(len(upper) - 2, -1, -1):
        upper[point] = min(upper[point], upper[point + 1] + FALL_PER_STEP)
    for point in range(1, len(upper)):
        upper[point] = min(upper[point], upper[point - 1] + RISE_PER_STEP)
    if min(upper) < MIN_GAIN:
        raise ValueError("This ceiling needs more than 6 dB of attenuation")
    return [min(wanted, allowed) for wanted, allowed in zip(desired, upper)]


def render(source, destination, channels, curve):
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-f", "f32le", "-"],
        capture_output=True, check=True,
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
        input=samples.tobytes(), check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ceiling", type=float, default=-23.0, help="momentary LUFS ceiling")
    args = parser.parse_args()
    curve_path = args.output.with_suffix(".csv")
    if args.output.suffix.lower() != ".wav" or args.output.exists() or curve_path.exists():
        parser.error("provide a new .wav path with no existing .csv companion")
    if not math.isfinite(args.ceiling):
        parser.error("the ceiling must be finite")

    try:
        channels = audio_format(args.source)
        input_report = measure(args.source)
        curve = plan_gain(input_report[0], args.ceiling)
        before_max, before_peak = finer_peaks(args.source, input_report)
        with TemporaryDirectory(dir=args.output.parent) as scratch:
            preview = Path(scratch) / "preview.wav"
            render(args.source, preview, channels, curve)
            output_report = measure(preview)
            if len(output_report[0]) != len(input_report[0]):
                raise ValueError("The preview changed the length of the input")
            after_max, after_peak = finer_peaks(preview, output_report)
            if after_max > args.ceiling or after_peak > TRUE_PEAK_CEILING:
                raise ValueError(f"Render exceeded a ceiling ({after_max:.2f} LUFS-M, {after_peak:.2f} dBTP)")
            with curve_path.open("x", newline="", encoding="utf-8") as destination:
                try:
                    writer = csv.writer(destination)
                    writer.writerow(["seconds", "gain_db"])
                    writer.writerows((f"{index * STEP:.1f}", f"{gain:.3f}") for index, gain in enumerate(curve))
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

    print("Maximum momentary loudness checked every 10 ms")
    print(f"Before: {before_max:.2f} LUFS-M max, {input_report[1]:.2f} LUFS-I, {before_peak:.2f} dBTP")
    print(f"After:  {after_max:.2f} LUFS-M max, {output_report[1]:.2f} LUFS-I, {after_peak:.2f} dBTP")
    print(f"Gain: {min(curve):+.2f} to {max(curve):+.2f} dB")


if __name__ == "__main__":
    main()
