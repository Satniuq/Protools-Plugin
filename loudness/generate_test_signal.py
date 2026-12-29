"""Generate the 57-second synthetic signal for the single-track correction lab."""

import argparse
from array import array
import math
from pathlib import Path
import wave


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new mono WAV file")
    args = parser.parse_args()

    rate = 48000
    duration = 57
    segments = ((0.2, 12, 0.075), (16, 29, 0.052), (29.25, 41, 0.092), (44, 56, 0.062))
    samples = array("h", [0]) * (duration * rate)
    cycle = [math.sin(math.tau * phase / 48) for phase in range(48)]
    fade = round(0.04 * rate)
    for start, stop, amplitude in segments:
        first, end = round(start * rate), round(stop * rate)
        for frame in range(first, end):
            envelope = min(1.0, (frame - first) / fade, (end - 1 - frame) / fade)
            samples[frame] = round(amplitude * 32767 * envelope * cycle[frame % 48])

    with args.output.open("xb") as output, wave.open(output, "wb") as target:
        target.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        target.writeframes(samples.tobytes())


if __name__ == "__main__":
    main()
