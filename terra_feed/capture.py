"""Dense screenshot capture into a thread-safe sliding frame buffer.

Default backend is mss (GDI BitBlt on Windows), which is broadly available and
fast enough for several full-desktop frames per second. dxcam (Desktop
Duplication) is optional and falls back to mss if initialization fails.
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Literal

from PIL import Image, ImageDraw


@dataclass(frozen=True)
class Frame:
    seq: int
    captured_at: float
    captured_mono: float
    path: str
    width: int
    height: int
    bytes: int
    backend: str

    def as_dict(self) -> dict:
        return asdict(self)


class FrameRecorder:
    """Continuously captures frames in a background thread into JPEG files."""

    def __init__(
        self,
        out_dir: str | Path,
        *,
        fps: float = 4.0,
        backend: Literal["mss", "dxcam", "auto", "synthetic"] = "mss",
        monitor: int = 0,
        scale: float = 0.5,
        max_width: int | None = None,
        jpeg_quality: int = 82,
        history_seconds: float = 12.0,
        prune: bool = False,
        log: Callable[[str], None] | None = None,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        if not (0.05 <= scale <= 1.0):
            raise ValueError("scale must be between 0.05 and 1.0")
        self.out_dir = Path(out_dir)
        self.frames_dir = self.out_dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.fps = float(fps)
        self.backend = backend
        self.monitor = monitor
        self.scale = scale
        self.max_width = max_width
        self.jpeg_quality = int(jpeg_quality)
        self.history_seconds = history_seconds
        self.log = log or (lambda _s: None)
        self._frames: deque[Frame] = deque(maxlen=max(16, int(math.ceil(fps * history_seconds)) + 4))
        self._all_frames: list[Frame] = []
        # With prune, JPEGs are deleted once they leave the rolling buffer.
        self.prune = prune
        self._in_use: set[str] = set()
        self._expired: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._stopped = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._first_error: BaseException | None = None
        self.grab_error: Exception | None = None  # set while grabs are failing, cleared on recovery
        self._seq = 0
        self._scheduled_intervals = 0
        self._actual_backend = backend

    # ---- public API ----------------------------------------------------------
    def start(self) -> "FrameRecorder":
        self._thread = threading.Thread(target=self._run, name="terra-frame-capture", daemon=True)
        self._thread.start()
        self._stopped.wait(timeout=0.01)
        return self

    def wait_ready(self, timeout: float = 10.0) -> bool:
        return self._ready.wait(timeout)

    @property
    def frames(self) -> list[Frame]:
        """Recent rolling window retained for model lookback."""
        with self._lock:
            return list(self._frames)

    @property
    def all_frames(self) -> list[Frame]:
        """All frame metadata captured in this run (no image bytes)."""
        with self._lock:
            return list(self._all_frames)

    def latest(self, count: int | None = None, window_seconds: float | None = None) -> list[Frame]:
        """Chronological selection from the buffer.

        If window_seconds is supplied, only frames captured within that trailing
        interval ending at the newest buffered frame are eligible. `count` then
        caps the result, keeping the newest ones.
        """
        frames = self.frames
        if not frames:
            return []
        if window_seconds is not None:
            cutoff = frames[-1].captured_mono - float(window_seconds)
            frames = [f for f in frames if f.captured_mono >= cutoff]
        if count is not None:
            frames = frames[-max(1, int(count)):]
        return frames

    def set_in_use(self, frames: list[Frame]) -> None:
        """Protect the JPEGs of an in-flight model turn from pruning (replaces the previous set)."""
        with self._lock:
            self._in_use = {f.path for f in frames}

    def _prune_expired(self) -> None:
        with self._lock:
            ready = [p for p in self._expired if p not in self._in_use]
            self._expired = [p for p in self._expired if p in self._in_use]
        failed: list[str] = []
        for path in ready:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                failed.append(path)  # e.g. briefly open elsewhere; retry with the next frame
        if failed:
            with self._lock:
                self._expired.extend(failed)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._stopped.set()

    # ---- capture loop --------------------------------------------------------
    def _run(self) -> None:
        try:
            if self.backend == "synthetic":
                self._run_backend(lambda: self._synthetic_image(), "synthetic")
            elif self.backend == "mss":
                self._run_mss()
            elif self.backend == "dxcam":
                try:
                    self._run_dxcam()
                except Exception as exc:
                    self.log(f"dxcam unavailable ({type(exc).__name__}: {exc}); falling back to mss")
                    self._run_mss()
            elif self.backend == "auto":
                try:
                    self._run_dxcam()
                except Exception as exc:
                    self.log(f"dxcam unavailable ({type(exc).__name__}: {exc}); using mss")
                    self._run_mss()
            else:
                raise ValueError(f"unknown capture backend {self.backend!r}")
        except BaseException as exc:  # surfaced to the caller via first_error
            self._first_error = exc
            self.log(f"capture failed: {type(exc).__name__}: {exc}")
        finally:
            self._stopped.set()

    def _run_mss(self) -> None:
        import mss  # imported lazily so synthetic mode does not need a desktop

        sct = None
        rect = None

        def close() -> None:
            nonlocal sct
            old, sct = sct, None
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass

        def connect() -> None:
            nonlocal sct, rect
            sct = mss.mss()
            monitors = list(sct.monitors)
            if not (0 <= self.monitor < len(monitors)):
                raise ValueError(f"monitor {self.monitor} unavailable; detected {len(monitors)-1} display(s)")
            rect = monitors[self.monitor]

        def grab() -> Image.Image:
            try:
                if sct is None:
                    connect()
                raw = sct.grab(rect)
                return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            except Exception:
                close()  # reconnect on the next tick; old handles may be stale
                raise

        try:
            connect()  # a bad monitor index or missing desktop fails here, not in the retry loop
            self._run_backend(grab, "mss")
        finally:
            close()

    def _run_dxcam(self) -> None:
        import dxcam  # type: ignore

        camera = dxcam.create(output_idx=self.monitor, output_color="RGB")
        if camera is None:
            raise RuntimeError("dxcam.create returned None")
        try:
            self._run_backend(lambda: camera.grab(), "dxcam")
        finally:
            try:
                camera.release()
            except Exception:
                pass

    def _run_backend(self, grab, backend_name: str) -> None:
        # `grab` returns an image, or None when the backend has no new frame.
        self._actual_backend = backend_name
        period = 1.0 / self.fps
        next_tick = time.perf_counter()
        while not self._stop.is_set():
            now = time.perf_counter()
            if now < next_tick:
                if self._stop.wait(min(next_tick - now, 0.05)):
                    break
                continue
            # Timestamp before grabbing: a grab that began before an action finished
            # must not count as showing that action's result.
            captured_mono = time.perf_counter()
            captured_at = time.time()
            try:
                image = grab()
                self.grab_error = None
            except Exception as exc:
                # Transient grab failure (e.g. secure desktop transition) is retried.
                if self.grab_error is None:  # log once per outage, not once per tick
                    self.log(f"{backend_name} grab failed, retrying: {type(exc).__name__}: {exc}")
                self.grab_error = exc
                image = None
            if image is not None:
                self._store_frame(image, captured_at, captured_mono, backend_name)
            self._scheduled_intervals += 1
            next_tick += period
            finished = time.perf_counter()
            if finished - next_tick > period:
                # Fell behind by more than one interval: resynchronize instead of bursting stale work.
                next_tick = finished + period

    def _prepare_image(self, image: Image.Image) -> Image.Image:
        if not isinstance(image, Image.Image):
            # dxcam returns a numpy RGB array; Pillow accepts it through fromarray.
            image = Image.fromarray(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
        w, h = image.size
        if self.max_width is not None:
            target_w = min(int(self.max_width), w)
        else:
            target_w = max(1, int(round(w * self.scale)))
        if target_w < w:
            target_h = max(1, int(round(h * target_w / w)))
            image = image.resize((target_w, target_h), Image.Resampling.BILINEAR)
        return image

    def _store_frame(self, image: Image.Image, captured_at: float, captured_mono: float, backend_name: str) -> None:
        self._seq += 1
        seq = self._seq
        image = self._prepare_image(image)
        path = self.frames_dir / f"frame_{seq:06d}_{int(captured_at*1000)}.jpg"
        image.save(path, format="JPEG", quality=self.jpeg_quality, optimize=False, progressive=False)
        frame = Frame(
            seq=seq,
            captured_at=captured_at,
            captured_mono=captured_mono,
            path=str(path.resolve()),
            width=image.width,
            height=image.height,
            bytes=path.stat().st_size,
            backend=backend_name,
        )
        with self._lock:
            if self.prune and len(self._frames) == self._frames.maxlen:
                self._expired.append(self._frames[0].path)
            self._frames.append(frame)
            self._all_frames.append(frame)
        if self.prune:
            self._prune_expired()
        self._ready.set()

    def _synthetic_image(self) -> Image.Image:
        """Animated self-test scene; contains no user desktop content."""
        now = time.monotonic()
        w, h = 1280, 720
        phase = (now * 0.65) % 1.0
        img = Image.new("RGB", (w, h), (12, 18, 30))
        d = ImageDraw.Draw(img)
        # Moving orb and clock make temporal ordering visually verifiable.
        x = int(110 + phase * (w - 220))
        y = int(h * 0.56 + math.sin(now * 4.2) * 70)
        d.rounded_rectangle((40, 40, w - 40, h - 40), radius=28, outline=(64, 210, 180), width=5)
        d.text((85, 85), "TERRA FEED / SYNTHETIC SELF-TEST", fill=(235, 245, 255), font_size=48)
        d.text((85, 165), f"LOCAL FRAME {self._seq + 1:04d}", fill=(255, 214, 96), font_size=56)
        d.text((85, 250), f"wall-clock sample t = {now:10.3f}", fill=(165, 195, 220), font_size=34)
        d.text((85, 305), "This is a generated test pattern, not the desktop.", fill=(165, 195, 220), font_size=30)
        d.ellipse((x - 58, y - 58, x + 58, y + 58), fill=(255, 92, 122))
        d.rectangle((w - 390, 105, w - 105, 245), fill=(26, 74, 92))
        d.text((w - 350, 132), "MARKER:", fill=(170, 230, 245), font_size=30)
        d.text((w - 350, 177), f"ORB-{int(phase*9)+1:02d}", fill=(255, 255, 255), font_size=42)
        return img


@dataclass
class CaptureStats:
    target_fps: float
    frames: int
    elapsed_s: float
    achieved_fps: float
    first_to_last_s: float
    min_gap_ms: float
    median_gap_ms: float
    max_gap_ms: float
    width: int
    height: int
    avg_bytes: int
    backend: str

    def as_dict(self) -> dict:
        return asdict(self)


def compute_stats(frames: list[Frame], target_fps: float, elapsed_s: float) -> CaptureStats:
    gaps = [(b.captured_mono - a.captured_mono) * 1000.0 for a, b in zip(frames, frames[1:])]
    gaps_sorted = sorted(gaps)
    median = gaps_sorted[len(gaps_sorted) // 2] if gaps_sorted else 0.0
    span = (frames[-1].captured_mono - frames[0].captured_mono) if len(frames) > 1 else 0.0
    return CaptureStats(
        target_fps=target_fps,
        frames=len(frames),
        elapsed_s=round(elapsed_s, 4),
        achieved_fps=round(len(frames) / elapsed_s, 3) if elapsed_s > 0 else 0.0,
        first_to_last_s=round(span, 4),
        min_gap_ms=round(min(gaps), 2) if gaps else 0.0,
        median_gap_ms=round(median, 2),
        max_gap_ms=round(max(gaps), 2) if gaps else 0.0,
        width=frames[-1].width if frames else 0,
        height=frames[-1].height if frames else 0,
        avg_bytes=int(sum(f.bytes for f in frames) / len(frames)) if frames else 0,
        backend=frames[-1].backend if frames else "none",
    )


def save_manifest(path: str | Path, frames: list[Frame], **extra) -> None:
    Path(path).write_text(
        json.dumps({"frames": [f.as_dict() for f in frames], **extra}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
