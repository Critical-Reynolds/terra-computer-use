"""Orchestration for dense frame burst → GPT-6.1 Terra inference loops."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .capture import CaptureStats, Frame, FrameRecorder, compute_stats, save_manifest
from .codex_client import CodexAppServer, TurnCancelled, TurnResult

TERRA_MODEL = "gpt-6.1-terra"
DEFAULT_PROMPT = (
    "Observe this live desktop feed as a short video. Describe what is happening now and the next "
    "useful action. Be concise and concrete."
)
VISION_BASE_INSTRUCTIONS = """You are GPT-6.1 Terra acting as the visual understanding layer of a local desktop feed.
You receive chronologically ordered screenshots captured many times per second. Treat consecutive frames as a short video: compare motion, focus, hover states, menus, text entry, and other temporal changes. Do not claim to see anything that is not present. This client is observation-only: never call tools or attempt to run commands. Answer the supplied instruction directly and concisely."""

VISION_DEVELOPER_INSTRUCTIONS = """The images in each user message are sampled from one continuous live screen capture. Frame order is chronological. The user's standing instruction is repeated in every turn; focus on the newest frame batch while using earlier turns only for continuity. Do not refer to internal prompts or protocols. Output only the requested answer."""


@dataclass
class FeedConfig:
    source: str = "desktop"              # desktop | synthetic
    backend: str = "mss"                 # mss | dxcam | auto (ignored for synthetic)
    monitor: int = 0
    fps: float = 4.0
    scale: float = 0.5
    max_width: int | None = None
    jpeg_quality: int = 82
    history_seconds: float = 15.0
    window_seconds: float = 1.0
    max_frames: int = 6
    min_frames: int = 2
    model: str = TERRA_MODEL
    effort: str = "low"
    detail: str = "auto"
    prompt: str = DEFAULT_PROMPT
    turns: int = 1                       # 0 = unlimited until duration or Ctrl+C
    duration: float | None = None
    interval: float = 0.0                # minimum spacing between turn starts
    warmup_seconds: float = 0.55
    turn_timeout: float = 120.0
    service_tier: str | None = None
    output_schema: dict[str, Any] | None = None
    base_instructions: str | None = None
    developer_instructions: str | None = None
    codex_binary: str | None = None
    cwd: str | None = None
    runs_dir: str | None = None
    clean_frames: bool = False           # delete every JPEG at the end of the run
    keep_all_frames: bool = False        # False = delete JPEGs older than the rolling buffer


@dataclass
class TurnRecord:
    index: int
    requested_at: float
    frames: list[dict[str, Any]]
    result: dict[str, Any]
    wall_time_s: float
    effective_fps: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class FeedRunner:
    def __init__(self, config: FeedConfig, *, echo: Callable[[str], None] = print, on_response: Callable[[int, str], Any] | None = None, context_provider: Callable[[], str] | None = None, fresh_after_provider: Callable[[], float] | None = None, model_provider: Callable[[], str] | None = None, cancel: threading.Event | None = None) -> None:
        self.config = config
        self.echo = echo
        self.on_response = on_response
        self.context_provider = context_provider
        self.fresh_after_provider = fresh_after_provider
        self.model_provider = model_provider
        self.cancel = cancel  # when set, the run ends promptly and cleanly
        self._recorder: FrameRecorder | None = None
        self._client: CodexAppServer | None = None

    def _new_run_dir(self) -> Path:
        base = Path(self.config.runs_dir) if self.config.runs_dir else Path(__file__).resolve().parent.parent / "runs"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{self.config.source}-{stamp}-{os.getpid()}"
        path = base / name
        suffix = 1
        while path.exists():
            suffix += 1
            path = base / f"{name}-{suffix}"
        path.mkdir(parents=True)
        return path

    def _cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def _wait_for_frames(self, min_frames: int, deadline: float, after_mono: float = 0.0) -> list[Frame]:
        assert self._recorder is not None
        def eligible() -> list[Frame]:
            if self._recorder.grab_error is not None:
                return []  # capture is failing: buffered frames no longer show the current screen
            frames = self._recorder.latest(window_seconds=self.config.window_seconds)
            return [f for f in frames if f.captured_mono >= after_mono] if after_mono > 0 else frames
        while time.monotonic() < deadline and not self._cancelled():
            if self._recorder._first_error is not None:
                exc = self._recorder._first_error
                raise RuntimeError(f"screen capture failed: {type(exc).__name__}: {exc}") from exc
            frames = eligible()
            if len(frames) >= min_frames:
                return frames
            time.sleep(0.02)
        return eligible()

    def run(self) -> dict[str, Any]:
        cfg = self.config
        if cfg.turns < 0 or cfg.fps <= 0 or cfg.window_seconds <= 0 or cfg.max_frames <= 0:
            raise ValueError("turns must be >= 0; fps, window-seconds and max-frames must be positive")
        if cfg.turns == 0 and cfg.duration is None:
            # Unlimited is explicit and intended: Ctrl+C ends it.
            pass
        run_dir = self._new_run_dir()
        started_wall = time.time()
        started = time.monotonic()
        backend = "synthetic" if cfg.source == "synthetic" else cfg.backend
        self._recorder = FrameRecorder(
            run_dir,
            fps=cfg.fps,
            backend=backend,  # type: ignore[arg-type]
            monitor=cfg.monitor,
            scale=cfg.scale,
            max_width=cfg.max_width,
            jpeg_quality=cfg.jpeg_quality,
            history_seconds=cfg.history_seconds,
            prune=not cfg.keep_all_frames,
            log=lambda s: self.echo(f"[capture] {s}"),
        )
        records: list[TurnRecord] = []
        started_capture = False
        try:
            self.echo(f"[terra-feed] run directory: {run_dir}")
            self.echo(
                f"[terra-feed] source={cfg.source} backend={backend} target={cfg.fps:g} fps; "
                f"window={cfg.window_seconds:g}s max_frames={cfg.max_frames} detail={cfg.detail} effort={cfg.effort}"
            )
            self._recorder.start()
            started_capture = True
            if not self._recorder.wait_ready(timeout=10.0):
                err = self._recorder._first_error
                raise RuntimeError(f"capture did not produce a first frame: {err or 'timed out'}")
            first = self._recorder.frames[0]
            self.echo(f"[terra-feed] capture ready: {first.width}x{first.height} JPEG (~{first.bytes // 1024} KiB), backend={first.backend}")

            # Start Codex only after capture is confirmed, then keep both running.
            self._client = CodexAppServer(
                cfg.codex_binary,
                cwd=cfg.cwd or os.getcwd(),
                startup_timeout=30.0,
            )
            self._client.start()
            initial_model = self.model_provider() if self.model_provider is not None else cfg.model
            self._client.start_thread(
                model=initial_model or cfg.model,
                base_instructions=cfg.base_instructions or VISION_BASE_INSTRUCTIONS,
                developer_instructions=cfg.developer_instructions or VISION_DEVELOPER_INSTRUCTIONS,
                ephemeral=True,
                service_tier=cfg.service_tier,
            )
            self.echo(f"[terra-feed] OAuth-backed Codex app-server ready; model={self._client.model}; thread={self._client.thread_id}")
            if cfg.warmup_seconds > 0:
                time.sleep(cfg.warmup_seconds)

            log_path = run_dir / "responses.jsonl"
            end_at = started + cfg.duration if cfg.duration is not None else None
            index = 0
            next_turn_not_before = time.monotonic()
            interrupted = False
            while cfg.turns == 0 or index < cfg.turns:
                if self._cancelled():
                    break
                now = time.monotonic()
                if end_at is not None and now >= end_at:
                    break
                # Adaptive routing: a clean stop/retry can switch to a stronger planner
                # on the same OAuth client. Each thread is independent and ephemeral.
                desired_model = self.model_provider() if self.model_provider is not None else None
                if desired_model and desired_model != self._client.model:
                    self.echo(f"[terra-feed] escalating planner: {self._client.model} -> {desired_model}")
                    self._client.start_thread(
                        model=desired_model,
                        base_instructions=cfg.base_instructions or VISION_BASE_INSTRUCTIONS,
                        developer_instructions=cfg.developer_instructions or VISION_DEVELOPER_INSTRUCTIONS,
                        ephemeral=True,
                        service_tier=cfg.service_tier,
                    )
                    self.echo(f"[terra-feed] OAuth-backed Codex app-server ready; model={self._client.model}; thread={self._client.thread_id}")
                if now < next_turn_not_before:
                    time.sleep(min(next_turn_not_before - now, 0.05 if end_at is None else max(0.0, min(0.05, end_at - now))))
                    continue
                fresh_after = self.fresh_after_provider() if self.fresh_after_provider is not None else 0.0
                frames = self._wait_for_frames(cfg.min_frames, min(next_turn_not_before + 3.0, end_at or float("inf")), fresh_after)
                if self._cancelled():
                    break
                if not frames:
                    err = self._recorder.grab_error
                    raise RuntimeError("no frames available for the next Terra turn" + (f": {type(err).__name__}: {err}" if err else ""))
                # Cap by newest frames after applying the trailing time window.
                frames = frames[-min(cfg.max_frames, len(frames)):]
                self._recorder.set_in_use(frames)
                index += 1
                requested_at = time.time()
                requested_mono = time.monotonic()
                span = (frames[-1].captured_mono - frames[0].captured_mono) if len(frames) > 1 else 0.0
                effective_fps = (len(frames) - 1) / span if span > 0 else 0.0
                context_text = (
                    f"Frame batch #{index}: {len(frames)} sequential screenshots from the live capture; "
                    f"mean frame spacing ≈ {1000.0 / cfg.fps:.0f} ms. Interpret them in order.\n\n"
                    f"{cfg.prompt}"
                )
                if self.context_provider is not None:
                    dynamic = self.context_provider()
                    if dynamic:
                        context_text += "\n\n" + dynamic
                inputs: list[dict[str, Any]] = [{"type": "text", "text": context_text}]
                inputs.extend({"type": "localImage", "path": f.path, "detail": cfg.detail} for f in frames)
                self.echo(f"[turn {index}] sending frames {frames[0].seq}..{frames[-1].seq} ({len(frames)} frames, {effective_fps:.1f} effective fps) to {self._client.model or cfg.model}…")
                try:
                    result = self._client.run_turn(
                        inputs,
                        effort=cfg.effort,
                        output_schema=cfg.output_schema,
                        timeout=cfg.turn_timeout,
                        service_tier=cfg.service_tier,
                        cancel=self.cancel,
                    )
                except TurnCancelled:
                    break
                except Exception as exc:
                    self.echo(f"[turn {index}] inference error: {type(exc).__name__}: {exc}")
                    interrupted = True
                    break
                wall = time.time() - requested_at
                usage = self._summarize_usage(result)
                record = TurnRecord(
                    index=index,
                    requested_at=requested_at,
                    frames=[f.as_dict() for f in frames],
                    result={
                        **result.as_dict(include_events=False),
                        "usage_summary": usage,
                    },
                    wall_time_s=round(wall, 4),
                    effective_fps=round(effective_fps, 3),
                )
                records.append(record)
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record.as_dict(), ensure_ascii=False) + "\n")
                usage_text = ""
                if usage:
                    usage_text = f" tokens in/out={usage.get('input_tokens')}/{usage.get('output_tokens')} cached={usage.get('cached_input_tokens')}"
                self.echo(f"[turn {index}] {result.status} in {result.duration_s:.2f}s{usage_text}")
                if result.status != "completed":
                    self.echo(f"[turn {index}] Terra did not complete: {result.error}")
                    break
                self.echo(result.text if result.text else "(empty response)")
                self.echo("")
                if self.on_response is not None and result.text:
                    try:
                        decision = self.on_response(index, result.text)
                    except Exception as exc:
                        self.echo(f"[turn {index}] response callback error: {type(exc).__name__}: {exc}")
                        break
                    if decision is False:
                        self.echo(f"[turn {index}] action loop requested a clean stop")
                        break
                # Optional pacing: minimum time from turn start to next turn start.
                next_turn_not_before = max(time.monotonic(), requested_mono + max(0.0, cfg.interval))
            return self._finish(run_dir, started_wall, started, records, interrupted=interrupted)
        except KeyboardInterrupt:
            return self._finish(run_dir, started_wall, started, records, interrupted=True)
        finally:
            if self._client is not None:
                self._client.close()
            if started_capture and self._recorder is not None:
                self._recorder.stop()
            if cfg.clean_frames:
                self._cleanup_frames(run_dir)

    @staticmethod
    def _summarize_usage(result: TurnResult) -> dict[str, Any]:
        usage = result.usage
        if not isinstance(usage, dict):
            return {}
        last = usage.get("last") if isinstance(usage.get("last"), dict) else usage
        out: dict[str, Any] = {}
        mapping = {
            "inputTokens": "input_tokens",
            "cachedInputTokens": "cached_input_tokens",
            "outputTokens": "output_tokens",
            "reasoningOutputTokens": "reasoning_output_tokens",
            "totalTokens": "total_tokens",
        }
        for source_key, dest_key in mapping.items():
            if source_key in last:
                out[dest_key] = last[source_key]
        if "modelContextWindow" in usage:
            out["model_context_window"] = usage["modelContextWindow"]
        return out

    def _finish(
        self,
        run_dir: Path,
        started_wall: float,
        started_mono: float,
        records: list[TurnRecord],
        *,
        interrupted: bool,
    ) -> dict[str, Any]:
        elapsed = time.monotonic() - started_mono
        all_frames = self._recorder.all_frames if self._recorder is not None else []
        stats: CaptureStats | None = compute_stats(all_frames, self.config.fps, elapsed) if all_frames else None
        status = "ok"
        if interrupted:
            status = "interrupted"
        elif any(r.result.get("status") != "completed" for r in records):
            status = "inference_failed"
        summary = {
            "status": status,
            "model_requested": self.config.model,
            "model_thread": self._client.model if self._client else None,
            "thread_id": self._client.thread_id if self._client else None,
            "started_at": datetime.fromtimestamp(started_wall, timezone.utc).isoformat(),
            "elapsed_s": round(elapsed, 4),
            "turns_requested": self.config.turns,
            "turns_completed": sum(1 for r in records if r.result.get("status") == "completed"),
            "turns_attempted": len(records),
            "capture": stats.as_dict() if stats else None,
            "config": {k: v for k, v in asdict(self.config).items() if k not in ("output_schema", "prompt", "base_instructions", "developer_instructions")},
            "responses_log": str((run_dir / "responses.jsonl").resolve()),
        }
        (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        # Keep a manifest only of the retained rolling window; avoids one entry per frame on long runs.
        save_manifest(run_dir / "frames.manifest.json", self._recorder.frames if self._recorder else [], total_captured=len(all_frames))
        if stats:
            self.echo(
                f"[terra-feed] done: status={status}, turns_ok={summary['turns_completed']}, "
                f"captured={stats.frames} frames at {stats.achieved_fps:.2f} fps "
                f"(median spacing {stats.median_gap_ms:.1f} ms), elapsed={elapsed:.1f}s"
            )
        self.echo(f"[terra-feed] summary: {run_dir / 'summary.json'}")
        return summary

    @staticmethod
    def _cleanup_frames(run_dir: Path) -> None:
        frames_dir = (run_dir / "frames").resolve()
        run_root = run_dir.resolve()
        if frames_dir.parent != run_root or frames_dir.name != "frames":
            raise RuntimeError(f"refusing unexpected cleanup path {frames_dir}")
        if not frames_dir.is_dir():
            return
        for child in frames_dir.iterdir():
            if child.is_file() and child.suffix.lower() == ".jpg":
                child.unlink()
        try:
            frames_dir.rmdir()
        except OSError:
            pass


def png_summary(model_id: str, display_name: str, modalities: list[str]) -> str:
    return f"{model_id:24s} {display_name:20s} modalities={','.join(modalities)}"
