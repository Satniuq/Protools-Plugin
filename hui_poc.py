"""One-fader HUI interoperability probe for a disposable Pro Tools session."""

import argparse
import ctypes
from ctypes import wintypes
import logging
from queue import Empty, SimpleQueue
import time

import msvcrt


MIDI_FROM_PRO_TOOLS = "HUI PT to App"
MIDI_TO_PRO_TOOLS = "HUI App to PT"
PING = (0x90, 0x00, 0x00)
PONG = (0x90, 0x00, 0x7F)
PING_TIMEOUT = 3.0
FADER_MAX = 0x3FFF
HUI_STRIPS = 8
LOG = logging.getLogger("hui")


class MidiInCaps(ctypes.Structure):
    _fields_ = [
        ("manufacturer", wintypes.WORD),
        ("product", wintypes.WORD),
        ("version", wintypes.UINT),
        ("name", wintypes.WCHAR * 32),
        ("support", wintypes.DWORD),
    ]


class MidiOutCaps(ctypes.Structure):
    _fields_ = MidiInCaps._fields_[:-1] + [
        ("technology", wintypes.WORD),
        ("voices", wintypes.WORD),
        ("notes", wintypes.WORD),
        ("channel_mask", wintypes.WORD),
        ("support", wintypes.DWORD),
    ]


DWORD_PTR = ctypes.c_size_t
MIDI_IN_CALLBACK = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.UINT, DWORD_PTR, DWORD_PTR, DWORD_PTR
)
WINMM = ctypes.WinDLL("winmm")
ESCAPE_DOWN = ctypes.WinDLL("user32").GetAsyncKeyState
ESCAPE_DOWN.argtypes = [ctypes.c_int]
ESCAPE_DOWN.restype = ctypes.c_short

for operation, argument_types in {
    "midiInGetNumDevs": [],
    "midiOutGetNumDevs": [],
    "midiInGetDevCapsW": [DWORD_PTR, ctypes.POINTER(MidiInCaps), wintypes.UINT],
    "midiOutGetDevCapsW": [DWORD_PTR, ctypes.POINTER(MidiOutCaps), wintypes.UINT],
    "midiInOpen": [
        ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, MIDI_IN_CALLBACK,
        DWORD_PTR, wintypes.DWORD,
    ],
    "midiOutOpen": [
        ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, DWORD_PTR,
        DWORD_PTR, wintypes.DWORD,
    ],
    "midiInStart": [wintypes.HANDLE],
    "midiInStop": [wintypes.HANDLE],
    "midiInClose": [wintypes.HANDLE],
    "midiOutClose": [wintypes.HANDLE],
    "midiOutShortMsg": [wintypes.HANDLE, wintypes.DWORD],
    "midiInGetErrorTextW": [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT],
    "midiOutGetErrorTextW": [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT],
}.items():
    function = getattr(WINMM, operation)
    function.argtypes = argument_types
    function.restype = wintypes.UINT


def midi_call(operation, *args):
    result = getattr(WINMM, operation)(*args)
    if result:
        message = ctypes.create_unicode_buffer(256)
        direction = "In" if operation.startswith("midiIn") else "Out"
        error_text = getattr(WINMM, f"midi{direction}GetErrorTextW")
        error_text(result, message, len(message))
        raise OSError(f"{operation} ({result}): {message.value}")


def midi_ports(direction):
    caps_type = MidiInCaps if direction == "In" else MidiOutCaps
    ports = []
    for index in range(getattr(WINMM, f"midi{direction}GetNumDevs")()):
        caps = caps_type()
        midi_call(f"midi{direction}GetDevCapsW", index, ctypes.byref(caps), ctypes.sizeof(caps))
        ports.append(caps.name)
    return ports


def port_index(direction, name):
    matches = [index for index, port in enumerate(midi_ports(direction)) if port == name]
    if len(matches) != 1:
        raise OSError(f"Expected one MIDI {direction} port named '{name}'. Use --list.")
    return matches[0]


class MidiConnection:
    def __init__(self, input_name, output_name):
        self.input_id = port_index("In", input_name)
        self.output_id = port_index("Out", output_name)
        self.input = wintypes.HANDLE()
        self.output = wintypes.HANDLE()
        self.messages = SimpleQueue()
        # Keep the callback alive until midiInClose finishes. WinMM forbids
        # calling other multimedia functions from inside this callback.
        self.callback = MIDI_IN_CALLBACK(self.receive)

    def receive(self, _handle, kind, _instance, packed, _timestamp):
        if kind in (0x3C3, 0x3C5):  # MIM_DATA, MIM_ERROR
            self.messages.put((kind, packed, time.monotonic()))

    def __enter__(self):
        midi_call("midiOutOpen", ctypes.byref(self.output), self.output_id, 0, 0, 0)
        try:
            midi_call("midiInOpen", ctypes.byref(self.input), self.input_id,
                      self.callback, 0, 0x00030000)  # CALLBACK_FUNCTION
            try:
                midi_call("midiInStart", self.input)
            except BaseException:
                midi_call("midiInClose", self.input)
                raise
        except BaseException:
            midi_call("midiOutClose", self.output)
            raise
        return self

    def __exit__(self, *_exception):
        try:
            try:
                midi_call("midiInStop", self.input)
            finally:
                midi_call("midiInClose", self.input)
        finally:
            midi_call("midiOutClose", self.output)

    def send(self, status, first, second):
        midi_call("midiOutShortMsg", self.output, status | first << 8 | second << 16)
        LOG.debug("TX %02X %02X %02X", status, first, second)


class FaderProbe:
    def __init__(self, send, strip=0):
        if not 0 <= strip < HUI_STRIPS:
            raise ValueError("HUI strip is outside the controller bank")
        self.send = send
        self.strip = strip
        self.last_ping = None
        self.position = None
        self.position_msb = None
        self.start_at = None
        self.baseline = None
        self.touched = False
        self.next_move = 0.0

    def receive(self, message, timestamp):
        if message in (PING, (0x80, 0x00, 0x00)):
            self.send(*PONG)
            if self.last_ping is None:
                LOG.info("HUI ping received and answered. Waiting for fader %d feedback.", self.strip + 1)
            self.last_ping = timestamp
            return

        status, control, value = message
        if status != 0xB0:
            return
        if control == self.strip:
            self.position_msb = value
        elif control == 0x20 + self.strip and self.position_msb is not None:
            position = (self.position_msb << 7) | value
            self.position_msb = None
            if position != self.position:
                self.position = position
                LOG.info("RX fader %d = %d/%d", self.strip + 1, position, FADER_MAX)

    def touch(self, active):
        self.send(0xB0, 0x0F, self.strip)
        self.send(0xB0, 0x2F, 0x40 if active else 0x00)
        self.touched = active

    def move(self, position):
        self.send(0xB0, self.strip, position >> 7)
        self.send(0xB0, 0x20 + self.strip, position & 0x7F)
        LOG.debug("TX fader %d = %d/%d", self.strip + 1, position, FADER_MAX)

    def cancel(self):
        self.start_at = None
        if self.touched:
            self.touch(False)

    def online(self, now):
        return self.last_ping is not None and now - self.last_ping < PING_TIMEOUT

    def arm(self, now):
        if self.start_at is not None:
            return
        if not self.online(now) or self.position is None or self.position < 256:
            LOG.warning("Need a live HUI ping and fader %d feedback above minimum. "
                        "Move the fader manually and check RX.", self.strip + 1)
            return
        self.start_at = now + 5.0
        LOG.info("Demo starts in 5 s. For an automation pass, start playback now. Esc cancels.")

    def tick(self, now, escape):
        if self.last_ping is not None and not self.online(now):
            self.cancel()
            self.last_ping = self.position = self.position_msb = None
            LOG.warning("HUI heartbeat lost. Check the two MIDI assignments.")
        if self.start_at is None:
            return
        if escape:
            self.cancel()
            LOG.info("Demo cancelled.")
            return
        if now < self.start_at or now < self.next_move:
            return
        if not self.touched:
            if self.position < 256:
                self.cancel()
                LOG.warning("Fader %d is near minimum. Demo cancelled.", self.strip + 1)
                return
            self.baseline = self.position
            self.touch(True)
            LOG.info("Fader %d touched. Sending a 6 s down/up/down/up sequence.", self.strip + 1)

        elapsed = now - self.start_at
        if elapsed >= 6.0:
            self.move(self.baseline)
            self.cancel()
            LOG.info("Fader %d released. Verify the Volume lane in Pro Tools.", self.strip + 1)
            return

        # Two triangular dips. Keep positions at or below the observed baseline.
        phase = (elapsed / 3.0) % 1.0
        depth = 1.0 - abs(2.0 * phase - 1.0)
        self.move(self.baseline - round(depth * min(1800, self.baseline)))
        self.next_move = now + 0.05


def run_probe(midi):
    probe = FaderProbe(midi.send)
    LOG.info("Listening. D in this terminal arms the demo. Esc cancels. Q exits.")
    try:
        while True:
            # Bound work per iteration so pending feedback can't postpone Esc.
            for _ in range(256):
                try:
                    kind, packed, timestamp = midi.messages.get_nowait()
                except Empty:
                    break
                message = (packed & 0xFF, (packed >> 8) & 0xFF, (packed >> 16) & 0xFF)
                if kind == 0x3C5:
                    LOG.warning("WinMM rejected incoming MIDI: %02X %02X %02X", *message)
                else:
                    LOG.debug("RX %02X %02X %02X", *message)
                    probe.receive(message, timestamp)

            now = time.monotonic()
            escape = bool(ESCAPE_DOWN(0x1B) & 0x8000)
            if msvcrt.kbhit():
                key = msvcrt.getwch().lower()
                if key == "q":
                    break
                if key == "d":
                    probe.arm(now)
                escape = escape or key == "\x1b"
            probe.tick(now, escape)
            time.sleep(0.01)
    finally:
        probe.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="list WinMM MIDI ports and exit")
    parser.add_argument("--input", default=MIDI_FROM_PRO_TOOLS, help="MIDI input from Pro Tools")
    parser.add_argument("--output", default=MIDI_TO_PRO_TOOLS, help="MIDI output to Pro Tools")
    parser.add_argument("--trace", action="store_true", help="log MIDI bytes at DEBUG level")
    parser.add_argument("--log", help="also save diagnostics to this file")
    args = parser.parse_args()
    handlers = [logging.StreamHandler()]
    if args.log:
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if args.trace else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)

    try:
        if args.list:
            for direction in ("In", "Out"):
                print(f"MIDI {direction}: {', '.join(midi_ports(direction)) or '(none)'}")
            return 0
        if args.input == args.output:
            parser.error("--input and --output must use different MIDI ports")
        with MidiConnection(args.input, args.output) as midi:
            run_probe(midi)
    except KeyboardInterrupt:
        LOG.info("Stopped.")
    except OSError as error:
        LOG.error("MIDI error: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
