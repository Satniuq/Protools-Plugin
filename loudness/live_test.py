"""Play the Teste LUFS tone in Pro Tools and save its VST3 telemetry as CSV."""

import argparse
import csv
import math
from pathlib import Path
import statistics
import sys
import time

import grpc
from ptsl import PTSL_pb2 as protocol, open_engine
from ptsl.errors import CommandError

from read_meter import API, open_probe, read_meter


HEADER = ["wall_seconds", "meter_seconds", "momentary_lufs", "short_term_lufs",
          "integrated_lufs", "true_peak_dbtp", "lra_lu", "dropped_frames"]
STOPPED = {"TS_TransportStopped", "TState_TransportStopped"}
PLAYING = {"TS_TransportPlaying", "TState_TransportPlaying"}


def capture(engine, address, writer):
    engine.set_timeline_selection(
        in_time="0", out_time="1440000", play_start_marker_time="0",
        pre_roll_enabled=protocol.TB_False, post_roll_enabled=protocol.TB_False,
        location_type=protocol.TLType_Samples,
    )
    previous_sequence = None
    rows = []
    writer.writerow(HEADER)
    elapsed_start = time.monotonic()
    engine.toggle_play_state()
    try:
        while (elapsed := time.monotonic() - elapsed_start) < 30.8:
            state = read_meter(address)
            if state and state[0] != previous_sequence:
                previous_sequence, _, frames, dropped, rate, _, *metrics = state
                if frames and rate:
                    rows.append((elapsed, frames / rate, *metrics, dropped))
                    writer.writerow([f"{elapsed:.3f}", f"{frames / rate:.3f}",
                                     *("" if math.isnan(value) else f"{value:.3f}"
                                       for value in metrics), dropped])
            time.sleep(0.018)
    finally:
        if engine.transport_state() in PLAYING:
            engine.toggle_play_state()
    return rows


def summarize(rows):
    baseline = [row[2] for row in rows if 5 <= row[0] < 12 and math.isfinite(row[2])]
    dips = [row[2] for row in rows if 13 <= row[0] < 21 and math.isfinite(row[2])]
    recovery = [row[2] for row in rows if 22 <= row[0] < 28 and math.isfinite(row[2])]
    if not baseline or not dips or not recovery:
        raise ValueError("Telemetry does not cover the baseline, automation and recovery windows")
    initial = statistics.median(baseline)
    low = min(dips)
    recovered = statistics.median(recovery)
    last = rows[-1]
    print(f"Readings: {len(rows)} | baseline: {initial:.2f} | minima: {low:.2f} | "
          f"recovery: {recovered:.2f} LUFS-M")
    print(f"Integrated: {last[4]:.2f} LUFS | true peak: {last[5]:.2f} dBTP | "
          f"LRA: {last[6]:.2f} LU | dropped frames: {last[7] - rows[0][7]}")
    if not (abs(initial - (-23.1)) <= 0.3 and abs(low - (-28.6)) <= 0.5 and
            abs(recovered - initial) <= 0.2 and last[7] == rows[0][7]):
        raise ValueError("Live readings differ from the calibrated post-fader reference")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int, help="PID of ProTools.exe")
    parser.add_argument("output", type=Path, help="new CSV path for the recorded readings")
    parser.add_argument("--wait", type=float, default=3, help="seconds to wait for the probe")
    args = parser.parse_args()
    try:
        handle, address = open_probe(args.pid, args.wait)
        try:
            with open_engine(company_name="HUI Test Project", application_name="LUFS Live Test") as engine:
                if engine.session_name() != "Teste LUFS" or engine.transport_state() not in STOPPED:
                    raise ValueError("Open Teste LUFS with its transport stopped")
                with args.output.open("x", newline="", encoding="utf-8") as output:
                    rows = capture(engine, address, csv.writer(output))
                summarize(rows)
                engine.save_session()
        finally:
            API.UnmapViewOfFile(address)
            API.CloseHandle(handle)
    except (OSError, ValueError, CommandError, grpc.RpcError) as error:
        print(f"Live test failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
