"""Windows interface for the Pro Tools dialogue ride in a prepared test session."""

import argparse
import csv
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import shutil
import subprocess
from tempfile import mkdtemp
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import filedialog, ttk

import grpc
from ptsl import PTSL_pb2 as p, open_engine, ops
from ptsl.errors import CommandError

import closed_loop
from loudness import voice_ride
from loudness.read_meter import API, open_probe, read_meter


DEFAULT_CALIBRATION = Path(__file__).parent / "Teste Correcao LUFS" / "Calibracao HUI.json"
ERRORS = (OSError, RuntimeError, ValueError, CommandError, grpc.RpcError, subprocess.CalledProcessError)


def connect():
    return open_engine(company_name="HUI Test Project", application_name="Nivelar voz")


def pro_tools_pid():
    result = subprocess.run(
        ["tasklist.exe", "/NH", "/FO", "CSV", "/FI", "IMAGENAME eq ProTools.exe"],
        text=True, capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    pids = [int(row[1]) for row in csv.reader(result.stdout.splitlines())
            if len(row) > 1 and row[0].casefold() == "protools.exe"]
    if len(pids) != 1:
        raise ValueError("Abre uma instância do Pro Tools antes de continuar.")
    return pids[0]


def check_probe(pid):
    try:
        handle, address = open_probe(pid, 1)
    except FileNotFoundError as error:
        raise ValueError("Carrega o Loudness Probe no PatchWork do Master Fader.") from error
    try:
        state = read_meter(address)
        if not state or not state[5] or state[4] != voice_ride.SAMPLE_RATE:
            raise ValueError("O analisador pós-fader tem de estar ativo a 48 kHz.")
    finally:
        API.UnmapViewOfFile(address)
        API.CloseHandle(handle)


def export_mix(engine, folder, name, sample_count):
    engine.client.run(ops.CId_ExportMix(
        file_name=name, file_type=p.EM_WAV,
        mix_source_list=[p.EM_SourceInfo(source_type=p.EMSType_PhysicalOut, name=engine.get_monitor_output_path())],
        audio_info=p.EM_AudioInfo(export_format=p.EF_Interleaved, bit_depth=p.BitDepth.BDepth_24, sample_rate=p.SR_48000),
        location_info=p.EM_LocationInfo(file_destination=p.EM_FD_Directory, directory=str(folder)),
        offline_bounce=p.TB_True,
        start_time=p.TimelineLocation(location="0", time_type=p.TLType_Samples),
        end_time=p.TimelineLocation(location=str(sample_count), time_type=p.TLType_Samples),
    ))
    output = folder / f"{name}.wav"
    if not output.is_file():
        raise FileNotFoundError(f"O Pro Tools não exportou {output.name}.")
    return output


def run_voice_ride(session, track, target, calibration, stop, send):
    def check_stop():
        if stop.is_set():
            raise closed_loop.Cancelled("Operação interrompida.")

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise ValueError("Instala o FFmpeg e adiciona ffmpeg e ffprobe ao PATH.")
    try:
        scale = closed_loop.FaderScale(**json.loads(calibration.read_text(encoding="utf-8")))
    except (TypeError, ValueError) as error:
        raise ValueError("O ficheiro escolhido não contém uma calibração HUI válida.") from error
    pid = pro_tools_pid()
    check_probe(pid)

    with connect() as engine:
        closed_loop.validate_session(engine, session, track)
        first, last = engine.get_edit_selection(p.TLType_Samples)
        try:
            start_sample, sample_count = int(first), int(last)
        except ValueError as error:
            raise ValueError("Seleciona a duração da voz na janela Edit do Pro Tools.") from error
        if start_sample != 0 or sample_count < voice_ride.SAMPLE_RATE:
            raise ValueError("Seleciona a voz desde 0:00 na janela Edit, com pelo menos um segundo.")
        check_stop()
        folder = Path(mkdtemp(prefix="Nivelamento ", dir=session.parent))
        send("status", "A exportar a referência da voz…")
        source = export_mix(engine, folder, "Antes", sample_count)

    check_stop()
    send("status", "A calcular a curva para o alvo integrado…")
    reference = voice_ride.measure(source)
    preview = folder / "Previa.wav"
    limits = max(voice_ride.MIN_GAIN, scale.low_db), min(voice_ride.MAX_GAIN, scale.high_db)
    curve, _ = voice_ride.render_to_target(source, preview, voice_ride.audio_format(source), reference, target, limits)
    curve_path = folder / "Curva.csv"
    with curve_path.open("x", newline="", encoding="utf-8") as destination:
        voice_ride.write_gain_curve(destination, curve, sample_count)
    check_stop()

    duration = sample_count / voice_ride.SAMPLE_RATE
    send("duration", duration)
    send("status", "A gravar Volume no Pro Tools. Podes parar a qualquer momento.")
    last_message = ""
    last_update = 0.0

    def report(message):
        nonlocal last_message
        last_message = message

    def update(seconds, momentary, integrated, gain):
        nonlocal last_update
        now = time.monotonic()
        if now - last_update >= 0.1 or seconds >= duration:
            send("meter", (seconds, momentary, integrated, gain))
            last_update = now

    result = closed_loop.main([
        "run", str(pid), "--session", str(session), "--track", track,
        "--calibration", str(calibration), "--curve", str(curve_path),
        "--trace", str(folder / "Medicao em direto.csv"),
    ], stop_requested=stop.is_set, monitor=update, report=report)
    if result == 2:
        raise closed_loop.Cancelled("Passagem parada. Os pontos já escritos podem ser desfeitos no Pro Tools.")
    if result != 0:
        raise ValueError(last_message or "O Pro Tools não confirmou a escrita da curva.")

    send("status", "Curva guardada. A exportar o resultado…")
    with connect() as engine:
        if Path(engine.session_path()).resolve() != session or engine.transport_state() not in closed_loop.STOPPED:
            raise ValueError("A curva foi guardada. Volta à sessão e para a reprodução para exportar.")
        output = export_mix(engine, folder, "Depois", sample_count)
    _, integrated, peak = voice_ride.measure(output)
    return source, output, reference[1], integrated, peak


class VoiceRideApp:
    def __init__(self, root, calibration):
        self.root = root
        self.events = SimpleQueue()
        self.stop_event = Event()
        self.active = False
        self.cancellable = False
        self.closing = False
        self.session = None
        self.calibration = calibration
        self.files = ()
        self.track = tk.StringVar()
        self.target = tk.StringVar(value="-23")
        self.session_name = tk.StringVar(value="A ligar ao Pro Tools…")
        self.calibration_name = tk.StringVar(value=calibration.name if calibration else "Selecionar calibração HUI")
        self.status = tk.StringVar(value="")
        self.values = [tk.StringVar(value="—") for _ in range(3)]
        self.levels = [tk.DoubleVar() for _ in range(2)]
        self.elapsed = tk.DoubleVar()

        root.title("Nivelar voz · Pro Tools")
        root.minsize(580, 400)
        body = ttk.Frame(root, padding=18)
        body.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)

        ttk.Label(body, textvariable=self.session_name).grid(row=0, column=0, sticky="w")
        self.refresh_button = ttk.Button(body, text="Atualizar sessão", command=self.refresh)
        self.refresh_button.grid(row=0, column=1, sticky="e")
        ttk.Label(body, text="Pista de voz").grid(row=1, column=0, sticky="w", pady=(15, 3))
        ttk.Label(body, text="Alvo integrado (LUFS)").grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(15, 3))
        self.tracks = ttk.Combobox(body, textvariable=self.track, state="readonly")
        self.tracks.grid(row=2, column=0, sticky="ew")
        self.target_entry = ttk.Entry(body, textvariable=self.target, width=12)
        self.target_entry.grid(row=2, column=1, sticky="ew", padx=(12, 0))
        self.calibration_button = ttk.Button(body, textvariable=self.calibration_name, command=self.pick_calibration)
        self.calibration_button.grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Label(body, text="Usa uma cópia da sessão. Seleciona a voz desde 0:00 e põe a pista em Touch.",
                  wraplength=520).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 14))

        meters = ttk.Frame(body)
        meters.grid(row=5, column=0, columnspan=2, sticky="ew")
        for column, (label, value) in enumerate(zip(("Momentâneo", "Integrado", "Ganho"), self.values)):
            meters.columnconfigure(column, weight=1)
            ttk.Label(meters, text=label).grid(row=0, column=column, sticky="w")
            ttk.Label(meters, textvariable=value, font=("Segoe UI", 18)).grid(row=1, column=column, sticky="w")
        for column, level in enumerate(self.levels):
            ttk.Progressbar(meters, variable=level, maximum=60).grid(row=2, column=column, sticky="ew", padx=(0, 12))
        self.progress = ttk.Progressbar(body, variable=self.elapsed, maximum=1)
        self.progress.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 12))
        controls = ttk.Frame(body)
        controls.grid(row=7, column=0, columnspan=2, sticky="ew")
        self.start_button = ttk.Button(controls, text="Iniciar", command=self.start)
        self.stop_button = ttk.Button(controls, text="Parar", command=self.stop)
        self.before_button = ttk.Button(controls, text="Ouvir antes", command=lambda: self.play(0))
        self.after_button = ttk.Button(controls, text="Ouvir depois", command=lambda: self.play(1))
        for button in (self.start_button, self.stop_button, self.before_button, self.after_button):
            button.pack(side="left", padx=(0, 6))
        ttk.Label(body, textvariable=self.status, wraplength=520).grid(
            row=8, column=0, columnspan=2, sticky="w", pady=(12, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.stop())
        root.after(60, self.receive)
        self.refresh()

    def send(self, kind, value):
        self.events.put((kind, value))

    def enable_controls(self):
        self.refresh_button.configure(state="disabled" if self.active else "normal")
        self.calibration_button.configure(state="disabled" if self.active else "normal")
        self.target_entry.configure(state="disabled" if self.active else "normal")
        self.tracks.configure(state="disabled" if self.active else "readonly")
        self.start_button.configure(state="normal" if self.session and self.track.get() and not self.active else "disabled")
        can_stop = self.active and self.cancellable and not self.stop_event.is_set()
        self.stop_button.configure(state="normal" if can_stop else "disabled")
        for button in (self.before_button, self.after_button):
            button.configure(state="normal" if self.files and not self.active else "disabled")

    def worker(self, action, result_event, *, cancellable=False):
        self.stop_event.clear()
        self.active = True
        self.cancellable = cancellable
        self.enable_controls()

        def task():
            try:
                self.send(result_event, action())
            except subprocess.CalledProcessError as error:
                detail = error.stderr or ""
                if isinstance(detail, bytes):
                    detail = detail.decode(errors="replace")
                message = detail.strip().splitlines()[-1] if detail.strip() else f"código {error.returncode}"
                self.send("status", f"{Path(error.cmd[0]).stem}: {message}")
            except ERRORS as error:
                self.send("status", str(error))
            finally:
                self.send("idle", None)

        Thread(target=task).start()

    def refresh(self):
        self.session = None
        self.track.set("")
        self.tracks.configure(values=())
        self.status.set("A ler as pistas do Pro Tools…")

        def read_session():
            pro_tools_pid()
            with connect() as engine:
                path = Path(engine.session_path()).resolve()
                tracks = [track.name for track in sorted(engine.track_list(), key=lambda item: item.index)
                          if track.type == p.TT_Audio and track.track_attributes.contains_clips]
            return path, tracks

        self.worker(read_session, "session")

    def pick_calibration(self):
        name = filedialog.askopenfilename(parent=self.root, title="Escolher calibração HUI", filetypes=[("Calibração JSON", "*.json")])
        if name:
            self.calibration = Path(name)
            self.calibration_name.set(self.calibration.name)

    def start(self):
        try:
            target = float(self.target.get().strip().replace(",", ".").replace("−", "-"))
            if not math.isfinite(target):
                raise ValueError
        except ValueError:
            self.status.set("Indica um alvo integrado numérico, por exemplo −23.")
            return
        if not self.calibration or not self.calibration.is_file():
            self.status.set("Seleciona o ficheiro JSON da calibração HUI.")
            return
        session, track, calibration = self.session, self.track.get(), self.calibration
        self.files = ()
        self.elapsed.set(0)
        for value in self.values:
            value.set("—")
        for level in self.levels:
            level.set(0)
        self.status.set("A verificar a sessão e o medidor…")
        self.worker(lambda: run_voice_ride(session, track, target, calibration, self.stop_event, self.send),
                    "complete", cancellable=True)

    def stop(self):
        if self.active and self.cancellable:
            self.stop_event.set()
            self.status.set("A parar…")
            self.enable_controls()

    def play(self, index):
        try:
            os.startfile(self.files[index])
        except OSError as error:
            self.status.set(str(error))

    def close(self):
        if self.active:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()

    def receive(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == "session":
                self.session, tracks = value
                self.session_name.set(self.session.stem)
                self.tracks.configure(values=tracks)
                self.track.set(tracks[0] if tracks else "")
                self.status.set("Pronto a iniciar." if tracks else "A sessão não tem pistas de áudio com clips.")
            elif kind == "status":
                self.status.set(value)
            elif kind == "duration":
                self.progress.configure(maximum=value)
            elif kind == "meter":
                seconds, momentary, integrated, gain = value
                self.elapsed.set(seconds)
                for reading, display, level in zip((momentary, integrated), self.values, self.levels):
                    display.set(f"{reading:.1f} LUFS" if math.isfinite(reading) else "—")
                    level.set(max(0, min(60, reading + 60)) if math.isfinite(reading) else 0)
                self.values[2].set(f"{gain:+.1f} dB")
            elif kind == "complete":
                before, after, baseline, integrated, peak = value
                self.files = before, after
                self.status.set(f"Curva Volume guardada · {baseline:.2f} → {integrated:.2f} LUFS integrados · {peak:.2f} dBTP")
            elif kind == "idle":
                self.active = False
                if self.closing:
                    self.root.destroy()
                    return
                self.enable_controls()
        self.root.after(60, self.receive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibration", type=Path, default=DEFAULT_CALIBRATION if DEFAULT_CALIBRATION.is_file() else None)
    args = parser.parse_args()
    root = tk.Tk()
    VoiceRideApp(root, args.calibration)
    root.mainloop()


if __name__ == "__main__":
    main()
