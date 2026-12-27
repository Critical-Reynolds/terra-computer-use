"""Dictation: microphone -> GPT-6.3 Astra -> tasks for the agent.

Astra is used for audio only: it hears the user but never receives screenshots, and
nothing is spoken back. Recordings are sent through the same Codex sign-in as the agent
and deleted as soon as they have been understood.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np

from .codex_client import CodexAppServer, TurnCancelled

VOICE_MODEL = "gpt-6.3-astra"
SAMPLE_RATE = 16000
FRAME_SECONDS = 0.05
_FRAME_BYTES = int(SAMPLE_RATE * FRAME_SECONDS) * 2

VOICE_INSTRUCTIONS = """You turn a user's speech into instructions for an agent that sees and operates their Windows PC. You hear short recordings from the user's microphone. You cannot see the screen, and you never talk to the user.

For each recording, return JSON:
- heard: what the user said, word for word. Empty if there was no clear speech.
- kind: "stop" if they want the current task stopped; "ignore" for noise, silence, unfinished fragments, or speech clearly meant for someone else; otherwise "task", including for questions.
- task: for kind "task", what they asked for, staying close to their own words. Remove filler words and corrected mistakes, and use earlier recordings to fill in what "it" or "that" means. Never add steps or details they did not ask for. Otherwise empty.

Never use tools or run commands."""

VOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "heard": {"type": "string"},
        "kind": {"type": "string", "enum": ["task", "stop", "ignore"]},
        "task": {"type": "string"},
    },
    "required": ["heard", "kind", "task"],
    "additionalProperties": False,
}


class AstraListener:
    """A persistent GPT-6.3 Astra conversation that takes recordings."""

    def __init__(self, codex_binary: str | None = None) -> None:
        self._client = CodexAppServer(codex_binary)
        try:
            self._client.start()
            self._client.start_thread(model=VOICE_MODEL, base_instructions=VOICE_INSTRUCTIONS, ephemeral=True, service_tier="priority")
        except BaseException:
            self._client.close()
            raise

    def hear(self, pcm: bytes, note: str, cancel: threading.Event | None = None) -> dict[str, str]:
        with tempfile.TemporaryDirectory(prefix="terra-voice-") as folder:
            path = Path(folder) / "speech.wav"
            with wave.open(str(path), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SAMPLE_RATE)
                out.writeframes(pcm)
            result = self._client.run_turn(
                [{"type": "text", "text": note}, {"type": "localAudio", "path": str(path)}],
                effort="low", output_schema=VOICE_SCHEMA, timeout=45.0, service_tier="priority", cancel=cancel,
            )
        if result.status != "completed":
            raise RuntimeError(f"Astra did not answer: {result.error or result.status}")
        answer = json.loads(result.text)
        return {key: str(answer.get(key, "")).strip() for key in VOICE_SCHEMA["required"]}

    def close(self) -> None:
        self._client.close()


class SpeechSegmenter:
    """Cuts a stream of audio frames into utterances by loudness."""

    START_FRAMES, END_FRAMES, PREROLL_FRAMES = 3, 16, 7  # 0.15 s, 0.8 s, 0.35 s
    MAX_FRAMES = 600  # 30 s
    MIN_LEVEL = 250.0

    def __init__(self) -> None:
        self.noise = 100.0
        self.level = 0.0  # 0..1, for the microphone animation
        self.reset()

    def reset(self) -> None:
        self._preroll: deque[bytes] = deque(maxlen=self.PREROLL_FRAMES)
        self._speech: list[bytes] = []
        self._loud = self._quiet = 0

    def feed(self, frame: bytes) -> bytes | None:
        """Add one frame; returns the recording when the user has finished speaking."""
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
        threshold = max(self.MIN_LEVEL, self.noise * 3)
        self.level = min(1.0, rms / (threshold * 6))
        loud = rms > threshold
        if not self._speech:
            self._preroll.append(frame)
            self._loud = self._loud + 1 if loud else 0
            # Follow the room quickly downwards and slowly upwards.
            self.noise += (rms - self.noise) * (0.2 if rms < self.noise else 0.02)
            if self._loud >= self.START_FRAMES:
                self._speech, self._quiet = list(self._preroll), 0
            return None
        self._speech.append(frame)
        self._quiet = 0 if loud else self._quiet + 1
        if self._quiet >= self.END_FRAMES or len(self._speech) >= self.MAX_FRAMES:
            recording = b"".join(self._speech)
            self.reset()
            return recording
        return None


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD), ("nChannels", wt.WORD), ("nSamplesPerSec", wt.DWORD), ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD), ("cbSize", wt.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p), ("dwBufferLength", wt.DWORD), ("dwBytesRecorded", wt.DWORD), ("dwUser", ctypes.c_size_t),
        ("dwFlags", wt.DWORD), ("dwLoops", wt.DWORD), ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t),
    ]


class Microphone:
    """Reads a Windows microphone (the default one unless told otherwise); no extra package needed."""

    def __init__(self, device: int = 0xFFFFFFFF) -> None:
        self._device = device

    def __enter__(self) -> "Microphone":
        self._winmm = ctypes.WinDLL("winmm")
        self._winmm.waveInOpen.argtypes = [ctypes.POINTER(wt.HANDLE), wt.UINT, ctypes.POINTER(_WAVEFORMATEX), ctypes.c_size_t, ctypes.c_size_t, wt.DWORD]
        for name in ("waveInPrepareHeader", "waveInUnprepareHeader", "waveInAddBuffer"):
            getattr(self._winmm, name).argtypes = [wt.HANDLE, ctypes.POINTER(_WAVEHDR), wt.UINT]
        for name in ("waveInStart", "waveInReset", "waveInClose"):
            getattr(self._winmm, name).argtypes = [wt.HANDLE]
        self._handle = wt.HANDLE()
        fmt = _WAVEFORMATEX(1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, 0)
        code = self._winmm.waveInOpen(ctypes.byref(self._handle), self._device, ctypes.byref(fmt), 0, 0, 0)
        if code:
            raise RuntimeError("no microphone is available, or Windows privacy settings block it" if code in (1, 2, 6) else f"microphone error {code}")
        self._buffers = []
        for _ in range(10):
            data = ctypes.create_string_buffer(_FRAME_BYTES)
            header = _WAVEHDR(lpData=ctypes.addressof(data), dwBufferLength=_FRAME_BYTES)
            self._winmm.waveInPrepareHeader(self._handle, ctypes.byref(header), ctypes.sizeof(header))
            self._winmm.waveInAddBuffer(self._handle, ctypes.byref(header), ctypes.sizeof(header))
            self._buffers.append((header, data))
        self._winmm.waveInStart(self._handle)
        return self

    def frames(self, stop: threading.Event) -> Iterator[bytes]:
        index, last = 0, time.monotonic()
        while not stop.is_set():
            header, data = self._buffers[index]
            if not header.dwFlags & 1:  # WHDR_DONE
                if time.monotonic() - last > 3.0:
                    raise RuntimeError("the microphone stopped responding")
                time.sleep(0.01)
                continue
            last = time.monotonic()
            frame = data.raw[: header.dwBytesRecorded]
            header.dwFlags &= ~1
            self._winmm.waveInAddBuffer(self._handle, ctypes.byref(header), ctypes.sizeof(header))
            index = (index + 1) % len(self._buffers)
            yield frame

    def __exit__(self, *exc: Any) -> None:
        self._winmm.waveInReset(self._handle)
        for header, _data in self._buffers:
            self._winmm.waveInUnprepareHeader(self._handle, ctypes.byref(header), ctypes.sizeof(header))
        self._winmm.waveInClose(self._handle)


class Dictation:
    """Listens and passes on what the user asks for, until stopped."""

    def __init__(
        self,
        *,
        on_state: Callable[[str, str], None],
        on_task: Callable[[str], None],
        on_stop_task: Callable[[], None],
        current_task: Callable[[], str],
        microphone: Callable[[], Any] = Microphone,
        listener: Callable[[], Any] = AstraListener,
    ) -> None:
        self._on_state, self._on_task, self._on_stop_task, self._current_task = on_state, on_task, on_stop_task, current_task
        self._microphone, self._listener = microphone, listener
        self._stop = threading.Event()
        self._news: deque[str] = deque(maxlen=3)
        self.segmenter = SpeechSegmenter()
        self._thread = threading.Thread(target=self._run, name="terra-voice", daemon=True)

    def start(self) -> "Dictation":
        self._thread.start()
        return self

    @property
    def active(self) -> bool:
        return self._thread.is_alive() and not self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()

    def task_finished(self, result: str) -> None:
        """Let Astra know the outcome with the next recording, so follow-ups make sense."""
        self._news.append(result)

    def _run(self) -> None:
        astra = None
        try:
            self._on_state("connecting", "")
            astra = self._listener()
            with self._microphone() as mic:
                self._on_state("listening", "")
                for frame in mic.frames(self._stop):
                    recording = self.segmenter.feed(frame)
                    if recording is not None:
                        self._act_on(astra, recording)
                        self.segmenter.reset()
        except TurnCancelled:
            pass
        except Exception as exc:
            if not self._stop.is_set():
                self._on_state("error", str(exc))
        finally:
            self._stop.set()
            if astra is not None:
                astra.close()
            self._on_state("off", "")

    def _act_on(self, astra: Any, recording: bytes) -> None:
        self._on_state("thinking", "")
        running = self._current_task()
        note = f"The agent is currently working on: {running}" if running else "The agent is idle."
        while self._news:
            note += f"\nAgent's last result: {self._news.popleft()}"
        answer = astra.hear(recording, note, self._stop)
        if self._stop.is_set():
            return
        kind = answer["kind"]
        if kind == "ignore" or not answer["heard"]:
            self._on_state("listening", "")
            return
        self._on_state("heard", answer["heard"])
        if kind == "stop":
            self._on_stop_task()
        elif kind == "task" and answer["task"]:
            self._on_task(answer["task"])
        self._on_state("listening", "")
