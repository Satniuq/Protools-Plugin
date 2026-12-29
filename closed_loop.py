"""Run the single-track loudness correction experiment in Pro Tools on Windows."""

import argparse
import csv
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from queue import Empty
import statistics
import sys
import time

import grpc
from ptsl import PTSL_pb2 as protocol, open_engine
from ptsl.errors import CommandError

from hui_poc import (ESCAPE_DOWN, FADER_MAX, HUI_STRIPS, MIDI_FROM_PRO_TOOLS, MIDI_TO_PRO_TOOLS,
                     FaderProbe, MidiConnection)
from loudness.read_meter import API, open_probe, read_meter, reset_meter


LAB = Path(__file__).resolve().parent / "Teste Correcao LUFS"
SESSION = LAB / "Teste Correcao LUFS.ptx"
STOPPED = {"TS_TransportStopped", "TState_TransportStopped"}
PLAYING = {"TS_TransportPlaying", "TState_TransportPlaying"}
MAX_GAIN = 6.0
TRUE_PEAK_CEILING = -1.0
PASS_SECONDS = 57


def clamp(value, lower, upper):
    return max(lower, min(upper, value))


class Cancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class FaderScale:
    centre: int
    lower: int
    upper: int
    low_db: float
    high_db: float

    def __post_init__(self):
        if not (0 <= self.lower < self.centre < self.upper <= FADER_MAX and
                -12 <= self.low_db <= -2 and 2 <= self.high_db <= 12):
            raise ValueError("Invalid HUI calibration measurements")

    def position(self, gain):
        gain = clamp(gain, self.low_db, self.high_db)
        if gain < 0:
            return self.centre + round(gain / self.low_db * (self.lower - self.centre))
        return self.centre + round(gain / self.high_db * (self.upper - self.centre))


class GainPilot:
    """Use a programme-wide gain estimate and a slow trim from measured integrated LUFS."""

    def __init__(self, target, reference_lufs, reference_peak, scale):
        self.target = target
        self.minimum = max(-MAX_GAIN, scale.low_db)
        # Reserve 0.3 dB for the measured HUI scale and peak-estimation error.
        self.maximum = min(MAX_GAIN, scale.high_db, TRUE_PEAK_CEILING - 0.3 - reference_peak)
        if self.maximum < 0 or self.minimum > 0:
            raise ValueError("Reference true peak leaves insufficient headroom for this test")
        self.nominal = clamp(target - reference_lufs, self.minimum, self.maximum)
        self.trim = 0.0
        self.gain = 0.0
        self.audible_seconds = 0.0

    def update(self, interval, momentary, short_term, integrated, true_peak):
        # Ignore silence and the first few blocks at each passage onset.
        audible = math.isfinite(momentary) and momentary > (-52 if self.audible_seconds else -48)
        self.audible_seconds = self.audible_seconds + interval if audible else 0.0
        if self.audible_seconds < 0.6:
            return self.gain, False

        if true_peak > TRUE_PEAK_CEILING:
            raise ValueError(f"Live true peak exceeded the ceiling ({true_peak:.2f} dBTP)")
        if (self.audible_seconds >= 3 and math.isfinite(short_term) and
                math.isfinite(integrated)):
            error = self.target - integrated
            adjusted_error = math.copysign(max(0.0, abs(error) - 0.25), error)
            target_trim = clamp(0.35 * adjusted_error, -0.5, 0.5)
            self.trim += (target_trim - self.trim) * -math.expm1(-interval / 5.0)

        desired = clamp(self.nominal + self.trim, self.minimum, self.maximum)
        # Smooth changes with a 2.4 s time constant and a hard 1 dB/s slew limit.
        smoothed = (desired - self.gain) * -math.expm1(-interval / 2.4)
        self.gain = clamp(self.gain + clamp(smoothed, -interval, interval), self.minimum, self.maximum)
        return self.gain, True


def pump_hui(probe, midi, stop_requested=None):
    if stop_requested and stop_requested():
        raise Cancelled("Stop requested")
    if ESCAPE_DOWN(0x1B) & 0x8000:
        raise Cancelled("Esc pressed")
    for _ in range(256):
        try:
            kind, packed, timestamp = midi.messages.get_nowait()
        except Empty:
            break
        if kind == 0x3C3:
            probe.receive(tuple((packed >> shift) & 0xFF for shift in (0, 8, 16)), timestamp)


def validate_session(engine, session, track_name):
    if engine.session_name() != session.stem or Path(engine.session_path()).resolve() != session:
        raise ValueError(f"Open the disposable session {session.name}")
    if engine.transport_state() not in STOPPED:
        raise ValueError("Stop Pro Tools before arming the test")
    tracks = sorted(engine.track_list(), key=lambda track: track.index)
    if not 2 <= len(tracks) <= HUI_STRIPS:
        raise ValueError("The test tracks must fit in the first HUI bank")
    audio, master = tracks[:-1], tracks[-1]
    if (master.name != "Medicao pos-fader" or master.type != protocol.TT_Master or
            any(track.type != protocol.TT_Audio for track in audio)):
        raise ValueError("The lab needs audio tracks followed by the measurement master")
    if any(track.track_attributes.is_hidden != protocol.TAState_None or
           track.track_attributes.is_inactive != protocol.TAState_None for track in tracks):
        raise ValueError("The first HUI bank must contain visible, active tracks")
    matches = [(index, track) for index, track in enumerate(audio) if track.name == track_name]
    if len(matches) != 1:
        raise ValueError(f"Expected a unique audio track named {track_name!r}")
    strip, target = matches[0]
    track = target.track_attributes
    if (not track.contains_clips or track.contains_automation or track.is_muted or
            track.is_record_enabled or track.is_frozen or track.is_locked):
        raise ValueError("The test audio track must be audible and free of automation and record-arm")
    if any(other.id != target.id and (not other.track_attributes.is_muted or
           other.track_attributes.contains_automation or other.track_attributes.is_record_enabled)
           for other in audio):
        raise ValueError("Mute the other lab audio tracks and clear their automation and record-arm")
    return strip, target.id, {track.id: track.track_attributes.contains_automation for track in tracks}


def wait_for_automation(engine, track_id, starting_automation):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        # The automation playlist is committed asynchronously when playback stops.
        if engine.transport_state() in STOPPED:
            current = {track.id: track.track_attributes.contains_automation for track in engine.track_list()}
            if current.keys() != starting_automation.keys() or any(
                value != starting_automation[other_id] for other_id, value in current.items() if other_id != track_id
            ):
                raise ValueError("The track layout or another track's automation changed during the pass")
            if current[track_id]:
                return
        time.sleep(0.1)
    raise ValueError("Pro Tools did not commit automation. Check Touch and Volume enable.")


def samples(probe, midi, address, duration, stop_requested=None):
    """Yield fresh telemetry during a pass. Fail closed if either device goes stale."""
    previous = None
    start = last_update = time.monotonic()
    while True:
        pump_hui(probe, midi, stop_requested)
        now = time.monotonic()
        if not probe.online(now):
            raise ValueError("Lost the Pro Tools HUI heartbeat")
        if now - start > duration + 2 or now - last_update > 2.5:
            raise ValueError("Loudness telemetry stopped before the end of the pass")
        state = read_meter(address)
        if state and state[0] != previous:
            previous, version, frames, dropped, rate, active, momentary, short_term, integrated, peak, _ = state
            if not active or version != 1 or rate != 48000 or dropped:
                raise ValueError("Loudness probe became inactive or dropped audio frames")
            last_update = now
            yield frames / rate, momentary, short_term, integrated, peak
            if frames >= duration * rate:
                break
        time.sleep(0.01)


def calibrate(readings, probe):
    centre = probe.position
    if centre is None or not 10000 <= centre <= 14000:
        raise ValueError("No valid HUI position for an approximately unity fader")
    # Keep every position in the measured interval when subsequently controlling gain.
    lower, upper = centre - 1728, min(centre + 1728, FADER_MAX)
    stages = ((0.0, centre), (3.0, lower), (6.0, upper), (9.0, centre))
    measurements = [[], [], []]
    stage_index = -1
    probe.touch(True)
    try:
        for seconds, momentary, *_ in readings:
            stage = min(3, int(seconds // 3))
            if stage != stage_index:
                stage_index = stage
                probe.move(stages[stage][1])
            if stage < 3 and seconds - stages[stage][0] >= 1.4 and math.isfinite(momentary):
                measurements[stage].append(momentary)
    finally:
        probe.move(centre)
    if any(len(window) < 7 for window in measurements):
        raise ValueError("A calibrated fader position did not receive enough measurements")
    baseline, low, high = map(statistics.median, measurements)
    scale = FaderScale(centre, lower, upper, low - baseline, high - baseline)
    print(f"HUI centre {centre}: {baseline:.2f} LUFS-M, gain range {scale.low_db:+.2f} to {scale.high_db:+.2f} dB")
    return scale


def automate(readings, probe, scale, policy, output):
    writer = csv.writer(output)
    writer.writerow(["seconds", "momentary_lufs", "short_term_lufs", "integrated_lufs",
                     "true_peak_dbtp", "gain_db", "hui_position", "active_audio"])
    previous_time = 0.0
    previous_position = None
    last_sent_at = -1.0
    next_report = 1.0
    moves = 0
    for seconds, momentary, short_term, integrated, peak in readings:
        interval = clamp(seconds - previous_time, 0.0, 0.25)
        previous_time = seconds
        gain, audible = policy.update(interval, momentary, short_term, integrated, peak)
        position = scale.position(gain)
        if audible and not probe.touched:
            probe.touch(True)
        if probe.touched and (position != previous_position or seconds - last_sent_at >= 0.25):
            probe.move(position)
            if previous_position is not None and position != previous_position:
                moves += 1
            previous_position = position
            last_sent_at = seconds
        writer.writerow([f"{seconds:.3f}", f"{momentary:.3f}", f"{short_term:.3f}",
                         f"{integrated:.3f}", f"{peak:.3f}", f"{gain:.3f}",
                         position, int(audible)])
        if seconds >= next_report:
            print(f"{seconds:5.1f}s | {integrated:6.2f} LUFS-I | {gain:+.2f} dB | "
                  f"{'updating' if audible else 'holding'}")
            next_report += 2.0
    if moves == 0:
        raise ValueError("This pass produced no responsive fader moves")


def load_gain_curve(path, scale):
    with path.open(newline="", encoding="utf-8-sig") as source:
        try:
            curve = [(float(row["seconds"]), float(row["gain_db"])) for row in csv.DictReader(source)]
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Use a gain CSV with numeric seconds and gain_db columns") from error
    if len(curve) < 2 or curve[0][0] != 0:
        raise ValueError("The gain curve needs at least two points starting at zero")
    if any(not math.isfinite(seconds) or not scale.low_db <= gain <= scale.high_db
           for seconds, gain in curve):
        raise ValueError("The gain curve exceeds the measured fader range or has invalid times")
    if any(end[0] <= start[0] for start, end in zip(curve, curve[1:])):
        raise ValueError("Gain curve times must increase strictly")
    return curve


def replay_curve(readings, probe, scale, curve, output, report=print, monitor=None):
    writer = csv.writer(output)
    writer.writerow(["seconds", "gain_db", "hui_position", "integrated_lufs", "true_peak_dbtp"])
    index = 0
    previous_position = None
    next_report = 1.0
    for seconds, momentary, _, integrated, peak in readings:
        if peak > TRUE_PEAK_CEILING:
            raise ValueError(f"Live true peak exceeded the ceiling ({peak:.2f} dBTP)")
        while index < len(curve) - 2 and curve[index + 1][0] < seconds:
            index += 1
        start, start_gain = curve[index]
        end, end_gain = curve[index + 1]
        fraction = clamp((seconds - start) / (end - start), 0.0, 1.0)
        gain = start_gain + fraction * (end_gain - start_gain)
        position = scale.position(gain)
        if position != previous_position:
            probe.move(position)
            previous_position = position
        writer.writerow([f"{seconds:.3f}", f"{gain:.3f}", position, f"{integrated:.3f}", f"{peak:.3f}"])
        if monitor is not None:
            monitor(seconds, momentary, integrated, gain)
        if seconds >= next_report:
            report(f"{seconds:5.1f}s | {gain:+.2f} dB | {integrated:6.2f} LUFS-I")
            next_report += 5.0


def main(argv=None, *, stop_requested=None, monitor=None, report=None):
    announce = report or print

    def report_error(message):
        if report is None:
            print(message, file=sys.stderr)
        else:
            report(message)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("calibrate", "run"))
    parser.add_argument("pid", type=int, help="PID of ProTools.exe")
    parser.add_argument("--session", type=Path, default=SESSION, help="prepared disposable .ptx")
    parser.add_argument("--track", default="Sinal de teste", help="audio track name in the first HUI bank")
    parser.add_argument("--duration", type=float, help="programme duration in seconds")
    parser.add_argument("--calibration", type=Path, help="measured scale JSON for this HUI fader")
    parser.add_argument("--curve", type=Path, help="play a prepared seconds,gain_db CSV through HUI")
    parser.add_argument("--trace", type=Path, help="write telemetry to a new CSV at this path")
    parser.add_argument("--target", type=float, default=-23.0)
    parser.add_argument("--before", type=float, help="reference integrated LUFS")
    parser.add_argument("--before-peak", type=float, help="reference dBTP")
    parser.add_argument("--unity-position", type=int, help="observed HUI position of the unity fader")
    args = parser.parse_args(argv)
    if args.curve and args.mode != "run":
        parser.error("--curve requires run mode")
    if args.mode == "run" and not args.curve and not all(
        value is not None and math.isfinite(value) for value in (args.target, args.before, args.before_peak)
    ):
        parser.error("run requires finite --before and --before-peak values")
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        parser.error("--duration must be positive and finite")
    session = args.session.resolve()
    if session.suffix.lower() != ".ptx" or not session.is_file():
        parser.error("--session must be an existing .ptx file")
    calibration = args.calibration or session.with_name("Calibracao HUI.json")
    trace = args.trace or session.with_name("Correcao em direto.csv")

    try:
        with MidiConnection(MIDI_FROM_PRO_TOOLS, MIDI_TO_PRO_TOOLS) as midi, open_engine(
            company_name="HUI Test Project", application_name="Closed Loop Lab",
        ) as engine:
            strip, track_id, starting_automation = validate_session(engine, session, args.track)
            probe = FaderProbe(midi.send, strip)
            if args.mode == "calibrate":
                if calibration.exists():
                    raise ValueError("The HUI calibration file already exists")
            else:
                scale = FaderScale(**json.loads(calibration.read_text(encoding="utf-8")))
                if trace.exists():
                    raise ValueError("The closed-loop telemetry CSV already exists")
            curve = None
            duration = 10.5 if args.mode == "calibrate" else args.duration or PASS_SECONDS
            if args.curve:
                curve = load_gain_curve(args.curve, scale)
                duration = curve[-1][0]
                if args.duration is not None and abs(args.duration - duration) > 1 / 48000:
                    raise ValueError("The programme duration does not match the gain curve")
            elif args.mode == "run":
                policy = GainPilot(args.target, args.before, args.before_peak, scale)

            handle, address = open_probe(args.pid, 5)
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    pump_hui(probe, midi, stop_requested)
                    if probe.online(time.monotonic()) and (args.mode == "run" or
                            probe.position is not None or args.unity_position is not None):
                        break
                    time.sleep(0.02)
                if not probe.online(time.monotonic()):
                    raise ValueError("Pro Tools did not send a HUI heartbeat")
                if args.mode == "calibrate" and probe.position is None:
                    probe.position = args.unity_position
                    if probe.position is None:
                        raise ValueError("Pro Tools did not report the selected HUI fader position")
                if args.mode == "run" and probe.position is not None and abs(probe.position - scale.centre) > 96:
                    raise ValueError("The selected fader has moved since calibration")

                # Leave a short silent tail for packetisation or brief host gaps.
                selection_end = round((duration + 1.0) * 48000)
                engine.set_timeline_selection(
                    in_time="0", out_time=str(selection_end), play_start_marker_time="0",
                    pre_roll_enabled=protocol.TB_False, post_roll_enabled=protocol.TB_False,
                    location_type=protocol.TLType_Samples,
                )
                reset_meter(args.pid, address)
                announce(f"Playing {args.track!r} on HUI fader {strip + 1}. Press Esc to interrupt.")
                try:
                    pump_hui(probe, midi, stop_requested)
                    if curve is not None:
                        probe.touch(True)
                        probe.move(scale.position(curve[0][1]))
                    engine.toggle_play_state()
                    readings = samples(probe, midi, address, duration, stop_requested)
                    if args.mode == "calibrate":
                        scale = calibrate(readings, probe)
                        with calibration.open("x", encoding="utf-8") as destination:
                            json.dump(asdict(scale), destination, indent=2)
                            destination.write("\n")
                    else:
                        with trace.open("x", newline="", encoding="utf-8") as output:
                            if curve is None:
                                automate(readings, probe, scale, policy, output)
                            else:
                                replay_curve(readings, probe, scale, curve, output, announce, monitor)
                finally:
                    try:
                        probe.cancel()
                    finally:
                        if engine.transport_state() in PLAYING:
                            engine.toggle_play_state()
                if args.mode == "run":
                    wait_for_automation(engine, track_id, starting_automation)
                    engine.save_session()
                    announce("Native automation written and the lab session saved.")
            finally:
                API.UnmapViewOfFile(address)
                API.CloseHandle(handle)
    except Cancelled as error:
        report_error(f"Pass cancelled: {error}")
        return 2
    except (OSError, RuntimeError, ValueError, CommandError, grpc.RpcError) as error:
        report_error(f"Closed-loop test failed: {error}")
        return 1
    except KeyboardInterrupt:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
