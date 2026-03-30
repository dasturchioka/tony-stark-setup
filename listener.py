#!/usr/bin/env python3
import json
import math
import os
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

from vosk import KaldiRecognizer, Model


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "listener.log"
PID_PATH = BASE_DIR / "listener.pid"

DEFAULT_CONFIG = {
    "phrase": "Wake up, daddy's home",
    "phrase_cooldown_ms": 12000,
    "action_cooldown_ms": 15000,
    "clap_window_ms": 900,
    "clap_cooldown_ms": 12000,
    "clap_peak_threshold": 12000,
    "clap_rms_threshold": 1800,
    "sample_rate": 16000,
    "frame_ms": 50,
    "device": "default",
    "model_path": "/home/dasturchioka/wake-home-listener/model/vosk-model-small-en-us-0.15",
    "url": "https://youtu.be/KPeT0jTcWGU",
    "commands": [
        ["/bin/brave", "https://youtu.be/KPeT0jTcWGU"],
        ["/bin/ghostty"],
        ["/bin/code"],
    ],
}


def load_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
        return DEFAULT_CONFIG.copy()

    with CONFIG_PATH.open("r", encoding="utf-8") as handle:
        user_config = json.load(handle)
    config = DEFAULT_CONFIG.copy()
    config.update(user_config)
    return config


CONFIG = load_config()
FRAME_BYTES = int(CONFIG["sample_rate"] * CONFIG["frame_ms"] / 1000) * 2


def log(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {message}\n"
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line)
    print(line, end="", flush=True)


def normalize_phrase(text):
    filtered = []
    for char in text.lower():
        if char.isalnum() or char == "'":
            filtered.append(char)
        else:
            filtered.append(" ")
    return " ".join("".join(filtered).split())


def write_pid():
    PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")


def remove_pid():
    try:
        PID_PATH.unlink()
    except FileNotFoundError:
        pass


def build_capture_command():
    return [
        "/bin/ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "pulse",
        "-i",
        CONFIG["device"],
        "-ac",
        "1",
        "-ar",
        str(CONFIG["sample_rate"]),
        "-f",
        "s16le",
        "-",
    ]


def rms_and_peak(frame):
    sample_count = len(frame) // 2
    if sample_count == 0:
        return 0.0, 0
    samples = struct.unpack("<" + "h" * sample_count, frame)
    squares = 0
    peak = 0
    for sample in samples:
        absolute = abs(sample)
        if absolute > peak:
            peak = absolute
        squares += sample * sample
    rms = math.sqrt(squares / sample_count)
    return rms, peak


class TriggerState:
    def __init__(self):
        self.last_action_at = 0.0
        self.last_phrase_at = 0.0
        self.last_clap_at = 0.0
        self.clap_events = []

    def action_allowed(self):
        now = time.monotonic()
        return now - self.last_action_at >= CONFIG["action_cooldown_ms"] / 1000.0

    def note_action(self):
        self.last_action_at = time.monotonic()

    def phrase_allowed(self):
        now = time.monotonic()
        return now - self.last_phrase_at >= CONFIG["phrase_cooldown_ms"] / 1000.0

    def note_phrase(self):
        self.last_phrase_at = time.monotonic()

    def clap_allowed(self):
        now = time.monotonic()
        return now - self.last_clap_at >= CONFIG["clap_cooldown_ms"] / 1000.0

    def note_clap(self):
        self.last_clap_at = time.monotonic()


def launch_actions(trigger_name, details, state):
    if not state.action_allowed():
        log(f"ignored {trigger_name}: action cooldown active")
        return
    state.note_action()
    for command in CONFIG["commands"]:
        subprocess.Popen(
            command,
            cwd=str(Path.home()),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    log(f"triggered by {trigger_name}: {details}")


def maybe_fire_clap(frame, state):
    rms, peak = rms_and_peak(frame)
    if peak < CONFIG["clap_peak_threshold"] or rms < CONFIG["clap_rms_threshold"]:
        return

    now_ms = time.monotonic() * 1000
    if state.clap_events and now_ms - state.clap_events[-1] < 180:
        return

    state.clap_events.append(now_ms)
    state.clap_events = [stamp for stamp in state.clap_events if now_ms - stamp <= CONFIG["clap_window_ms"]]
    if len(state.clap_events) < 2:
        return
    if not state.clap_allowed():
        log("ignored claps: clap cooldown active")
        state.clap_events.clear()
        return

    state.note_clap()
    state.clap_events.clear()
    launch_actions("claps", {"peak": peak, "rms": round(rms, 2)}, state)


def maybe_fire_phrase(result_text, state):
    phrase = normalize_phrase(CONFIG["phrase"])
    spoken = normalize_phrase(result_text)
    if spoken != phrase:
        return
    if not state.phrase_allowed():
        log("ignored phrase: phrase cooldown active")
        return

    state.note_phrase()
    launch_actions("phrase", {"transcript": result_text}, state)


def main():
    model_path = Path(CONFIG["model_path"]).expanduser()
    if not model_path.exists():
        print(f"Missing Vosk model at {model_path}", file=sys.stderr)
        print("Update config.json or install the model there.", file=sys.stderr)
        return 2

    write_pid()
    signal.signal(signal.SIGTERM, lambda *_args: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_args: sys.exit(0))

    log(f"starting with model={model_path}")
    recognizer = KaldiRecognizer(Model(str(model_path)), CONFIG["sample_rate"])
    recognizer.SetWords(False)
    state = TriggerState()

    capture = subprocess.Popen(
        build_capture_command(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    try:
        while True:
            frame = capture.stdout.read(FRAME_BYTES)
            if not frame:
                stderr = capture.stderr.read().decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"audio capture stopped: {stderr or 'no data'}")

            maybe_fire_clap(frame, state)
            if recognizer.AcceptWaveform(frame):
                result = json.loads(recognizer.Result())
                text = result.get("text", "").strip()
                if text:
                    log(f"heard phrase candidate: {text}")
                    maybe_fire_phrase(text, state)
    finally:
        remove_pid()
        if capture.poll() is None:
            capture.terminate()
            try:
                capture.wait(timeout=2)
            except subprocess.TimeoutExpired:
                capture.kill()
        log("shutting down")


if __name__ == "__main__":
    raise SystemExit(main())
