"""Read Windows shared-memory snapshots published by the VST3 probe."""

import argparse
import csv
import ctypes
from ctypes import wintypes
import math
import struct
import sys
import time


SNAPSHOT = struct.Struct("<IIQQII5d")
FILE_MAP_READ = 0x0004
EVENT_MODIFY_STATE = 0x0002
API = ctypes.WinDLL("kernel32", use_last_error=True)
API.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
API.OpenFileMappingW.restype = wintypes.HANDLE
API.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                            wintypes.DWORD, ctypes.c_size_t]
API.MapViewOfFile.restype = ctypes.c_void_p
API.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
API.CloseHandle.argtypes = [wintypes.HANDLE]
API.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
API.OpenEventW.restype = wintypes.HANDLE
API.SetEvent.argtypes = [wintypes.HANDLE]
API.SetEvent.restype = wintypes.BOOL


def open_probe(pid, timeout):
    name = f"Local\\ProToolsLoudnessProbe-v1-{pid}"
    deadline = time.monotonic() + timeout
    while True:
        handle = API.OpenFileMappingW(FILE_MAP_READ, False, name)
        if handle:
            address = API.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, SNAPSHOT.size)
            if address:
                return handle, address
            error = ctypes.WinError(ctypes.get_last_error())
            API.CloseHandle(handle)
            raise error
        error = ctypes.get_last_error()
        if error != 2 or time.monotonic() >= deadline:
            raise ctypes.WinError(error)
        time.sleep(0.1)


def read_meter(address):
    # Windows x64 preserves read ordering. Retry snapshots that overlap a write.
    seq_before = ctypes.c_uint32.from_address(address).value
    if seq_before & 1:
        return None
    fields = SNAPSHOT.unpack(ctypes.string_at(address, SNAPSHOT.size))
    seq_after = ctypes.c_uint32.from_address(address).value
    if seq_before != fields[0] or seq_after != seq_before or fields[1] != 1:
        return None
    return fields


def reset_meter(pid, address):
    state = read_meter(address)
    if not state or not state[5]:
        raise ValueError("The loudness probe is not active")
    event = API.OpenEventW(EVENT_MODIFY_STATE, False, f"Local\\ProToolsLoudnessProbe-reset-v1-{pid}")
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not API.SetEvent(event):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        API.CloseHandle(event)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        current = read_meter(address)
        if current and current[0] != state[0] and current[2] == 0 and current[5]:
            return
        time.sleep(0.005)
    raise ValueError("Loudness probe did not acknowledge the measurement reset")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int, help="PID of the process hosting the VST3")
    parser.add_argument("--seconds", type=float, default=30, help="duration of the read")
    parser.add_argument("--wait", type=float, default=10, help="seconds to wait for the probe")
    args = parser.parse_args()
    if args.pid <= 0 or args.seconds <= 0 or args.wait < 0:
        parser.error("pid and --seconds must be positive, and --wait must be nonnegative")

    try:
        handle, address = open_probe(args.pid, args.wait)
    except OSError as error:
        print(f"Cannot open the VST3 meter for PID {args.pid}: {error}", file=sys.stderr)
        return 1
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["seconds", "momentary_lufs", "short_term_lufs", "integrated_lufs",
                     "true_peak_dbtp", "lra_lu", "dropped_frames"])
    deadline = time.monotonic() + args.seconds
    last_sequence = None
    received = False
    try:
        while time.monotonic() < deadline:
            fields = read_meter(address)
            if fields and fields[0] != last_sequence:
                sequence, _, frames, dropped, rate, active, *values = fields
                last_sequence = sequence
                if frames and rate:
                    writer.writerow([f"{frames / rate:.3f}",
                                     *("" if math.isnan(value) else f"{value:.3f}" for value in values),
                                     dropped])
                    sys.stdout.flush()
                    received = True
                if not active and received:
                    break
            time.sleep(0.025)
    except KeyboardInterrupt:
        pass
    finally:
        API.UnmapViewOfFile(address)
        API.CloseHandle(handle)
    return 0 if received else 1


if __name__ == "__main__":
    raise SystemExit(main())
