"""Command line interface for Terra Feed."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .actions import ACTION_TYPES
from .agent import ActionAgent
from .capture import FrameRecorder, compute_stats
from .codex_client import CodexAppServer
from .executor import Win32Executor
from .overlay import CursorOverlay
from .takeover import UserTakeover
from .feed import (
    DEFAULT_PROMPT,
    TERRA_MODEL,
    FeedConfig,
    FeedRunner,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNS = PROJECT_ROOT / "runs"


def _load_schema(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("response schema file must contain a JSON object")
    return value


def _load_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        text = Path(prompt_file).read_text(encoding="utf-8-sig").strip()
        if not text:
            raise ValueError("prompt file is empty")
        return text
    return prompt if prompt is not None else DEFAULT_PROMPT


def _add_codex_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--codex-bin", help="Path to codex.exe (default: auto-detect installed CLI)")
    parser.add_argument("--model", default=TERRA_MODEL, help=f"Model slug (default: {TERRA_MODEL})")
    parser.add_argument("--effort", default="low", choices=["low", "medium", "high", "xhigh", "max", "ultra"], help="Terra reasoning effort")
    parser.add_argument("--detail", default="auto", choices=["auto", "low", "high", "original"], help="Image detail sent to Terra")
    parser.add_argument("--service-tier", default=None, help="Optional Codex service tier (for example priority/Fast if available)")
    parser.add_argument("--schema-file", help="Optional JSON Schema file for structured Terra output")


def _add_run_options(parser: argparse.ArgumentParser, *, synthetic: bool) -> None:
    parser.add_argument("--fps", type=float, default=4.0, help="Capture frames per second (default: 4)")
    parser.add_argument("--turns", type=int, default=1, help="Number of Terra turns; 0 runs until --duration or Ctrl+C (default: 1)")
    parser.add_argument("--duration", type=float, default=None, help="Optional wall-clock runtime limit in seconds")
    parser.add_argument("--interval", type=float, default=0.0, help="Minimum spacing between turn starts in seconds (default: 0: next turn immediately after inference)")
    parser.add_argument("--window-seconds", type=float, default=1.0, help="Trailing capture window per Terra turn (default: 1.0)")
    parser.add_argument("--max-frames", type=int, default=6, help="Maximum newest frames per Terra turn (default: 6)")
    parser.add_argument("--min-frames", type=int, default=2, help="Wait for at least this many frames before a turn (default: 2)")
    parser.add_argument("--warmup-seconds", type=float, default=0.55, help="Capture warmup before first turn")
    parser.add_argument("--turn-timeout", type=float, default=120.0, help="Per-turn inference timeout in seconds")
    parser.add_argument("--jpeg-quality", type=int, default=82, help="JPEG quality for captured frames (default: 82)")
    parser.add_argument("--scale", type=float, default=0.5, help="Resize factor before JPEG encoding (default: 0.5)")
    parser.add_argument("--max-width", type=int, default=None, help="Alternatively cap frame width in pixels")
    parser.add_argument("--history-seconds", type=float, default=15.0, help="Rolling in-memory frame buffer duration")
    parser.add_argument("--runs-dir", default=str(DEFAULT_RUNS), help="Directory for run outputs (default: project runs/)")
    parser.add_argument("--prompt", default=None, help="Standing instruction sent with each frame batch")
    parser.add_argument("--prompt-file", default=None, help="Read standing instruction from a UTF-8 text file")
    parser.add_argument("--clean-frames", action="store_true", help="Delete captured JPEGs after the run (logs and metrics remain)")
    _add_codex_options(parser)
    if not synthetic:
        parser.add_argument("--backend", default="mss", choices=["mss", "dxcam", "auto"], help="Desktop capture backend (default: mss)")
        parser.add_argument("--monitor", type=int, default=0, help="mss/dxcam display index; 0 is the virtual desktop of all monitors, 1 is usually primary")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="terra-feed",
        description="Capture desktop frames at multiple FPS and send chronological bursts to GPT-6.1 Terra via your installed Codex OAuth login.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_models = sub.add_parser("models", help="List vision models visible to the installed Codex OAuth session")
    p_models.add_argument("--codex-bin", help="Path to codex.exe")
    p_models.add_argument("--all", action="store_true", help="Include non-Terra models")

    p_run = sub.add_parser("run", help="Run the live desktop → Terra feed")
    _add_run_options(p_run, synthetic=False)

    p_self = sub.add_parser("selftest", help="End-to-end OAuth/Terra test using generated frames (no desktop capture)")
    _add_run_options(p_self, synthetic=True)
    p_self.add_argument("--keep-frames", action="store_true", help="Keep every generated JPEG (default: only the most recent ones)")

    p_probe = sub.add_parser("probe", help="Send one or more existing image files to Terra")
    _add_codex_options(p_probe)
    p_probe.add_argument("images", nargs="+", help="Local image paths (PNG/JPEG)")
    p_probe.add_argument("--prompt", default="Describe these chronological frames and any changes across them concisely.")
    p_probe.add_argument("--prompt-file")
    p_probe.add_argument("--cwd", default=str(PROJECT_ROOT))
    p_probe.add_argument("--out", help="Optional path to write the JSON result")

    p_bench = sub.add_parser("benchmark", help="Benchmark local desktop capture without contacting any model")
    p_bench.add_argument("--seconds", type=float, default=3.0, help="Capture duration (default: 3)")
    p_bench.add_argument("--fps", type=float, default=4.0, help="Target FPS (default: 4)")
    p_bench.add_argument("--backend", default="mss", choices=["mss", "dxcam", "auto", "synthetic"])
    p_bench.add_argument("--monitor", type=int, default=0)
    p_bench.add_argument("--scale", type=float, default=0.5)
    p_bench.add_argument("--max-width", type=int, default=None)
    p_bench.add_argument("--jpeg-quality", type=int, default=82)
    p_bench.add_argument("--out", help="Output directory (default: runs/benchmark-<timestamp>)")
    p_bench.add_argument("--keep-frames", action="store_true", help="Keep captured JPEGs (default: delete them)")
    p_agent = sub.add_parser("agent", help="Closed-loop Terra computer-use agent using your Codex OAuth session")
    p_agent.add_argument("task", help="The desktop task for Terra to perform")
    p_agent.add_argument("--turns", type=int, default=80, help="Maximum observe/plan/act turns; 0 means no turn cap (default: 80)")
    p_agent.add_argument("--duration", type=float, default=900.0, help="Wall-clock safety limit in seconds (default: 900 = 15 min)")
    p_agent.add_argument("--fps", type=float, default=6.0, help="Capture frames per second (default: 6 for fresher observations)")
    p_agent.add_argument("--max-frames", type=int, default=2, help="Newest frames per inference turn (default: 2; fewer images cuts latency)")
    p_agent.add_argument("--min-frames", type=int, default=2, help="Minimum captured frames before a turn (default: 2)")
    p_agent.add_argument("--window-seconds", type=float, default=0.6, help="Trailing capture window per turn")
    p_agent.add_argument("--scale", type=float, default=0.5, help="JPEG downscale factor; action coordinates stay in virtual-screen pixels")
    p_agent.add_argument("--backend", default="mss", choices=["mss", "dxcam", "auto", "synthetic"], help="Frame capture backend (default: mss)")
    p_agent.add_argument("--monitor", type=int, default=0, help="Display index; 0 captures all monitors (default: 0)")
    p_agent.add_argument("--detail", default="low", choices=["auto", "low", "high", "original"], help="Image detail (default: low for latency)")
    p_agent.add_argument("--effort", default="low", choices=["low", "medium", "high", "xhigh", "max", "ultra"])
    p_agent.add_argument("--model", default="gpt-6.1-terra", help="OAuth vision model (default: gpt-6.1-terra; use gpt-6-luna for lower-latency easier tasks)")
    p_agent.add_argument("--service-tier", default="priority", help="Codex speed tier; priority=Fast uses more allowance, 'default' disables (default: priority)")
    p_agent.add_argument("--fallback-model", default="gpt-6.1-terra", help="Stronger OAuth vision model used automatically after an invalid/failed plan (default: gpt-6.1-terra; empty disables)")
    p_agent.add_argument("--max-recoveries", type=int, default=3, help="Consecutive failed turns allowed before stopping; each gets corrective feedback (default: 3)")
    p_agent.add_argument("--allow", default=",".join(ACTION_TYPES), help="Comma-separated enabled actions (default: all)")
    p_agent.add_argument("--dry-run", action="store_true", help="Plan normally but do not send any mouse/keyboard input")
    p_agent.add_argument("--clean-frames", action="store_true", help="Delete captured JPEGs after the run")
    p_agent.add_argument("--ignore-user-mouse", action="store_true", help="Keep running when you use the mouse (default: stop and hand control back)")
    p_agent.add_argument("--no-cursor-overlay", action="store_true", help="Do not show the branded on-screen cursor")
    p_agent.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    p_agent.add_argument("--codex-bin", help="Path to codex.exe (default: auto-detect installed CLI)")
    sub.add_parser("pill", help="Show the text and voice bar at the top of the main monitor")
    return parser


def cmd_models(args: argparse.Namespace) -> int:
    client = CodexAppServer(args.codex_bin, cwd=str(PROJECT_ROOT))
    try:
        client.start()
        models = client.list_models()
        shown = 0
        for item in models:
            mid = str(item.get("id") or item.get("model") or "")
            if not args.all and "terra" not in mid.lower():
                continue
            mods = item.get("inputModalities") or []
            mods_text = ",".join(str(x.get("name", x) if isinstance(x, dict) else x) for x in mods)
            print(f"{mid:24s} {str(item.get('displayName') or ''):20s} modalities={mods_text}")
            shown += 1
        print(f"OAuth-backed Codex CLI {client.server_info.get('userAgent', '') if isinstance(client.server_info, dict) else ''}".rstrip())
        if shown == 0:
            print("No matching models were returned for this OAuth session.")
            return 1
        return 0
    finally:
        client.close()


def cmd_probe(args: argparse.Namespace) -> int:
    images = [str(Path(p).expanduser().resolve()) for p in args.images]
    missing = [p for p in images if not Path(p).is_file()]
    if missing:
        raise FileNotFoundError(f"image not found: {missing[0]}")
    prompt = _load_prompt(args.prompt, args.prompt_file)
    schema = _load_schema(args.schema_file)
    client = CodexAppServer(args.codex_bin, cwd=args.cwd)
    try:
        client.start()
        client.start_thread(model=args.model, base_instructions=None, ephemeral=True)
        inputs: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        inputs.extend({"type": "localImage", "path": image, "detail": args.detail} for image in images)
        result = client.run_turn(inputs, effort=args.effort, output_schema=schema, service_tier=args.service_tier)
        payload = {"model": client.model, **result.as_dict(include_events=False)}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        if args.out:
            Path(args.out).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return 0 if result.status == "completed" else 1
    finally:
        client.close()


def _remove_only_frames(path: Path) -> None:
    frames = (path / "frames").resolve()
    if frames.parent != path.resolve() or frames.name != "frames":
        raise RuntimeError(f"unexpected frames path {frames}")
    if not frames.is_dir():
        return
    for child in frames.iterdir():
        if not child.is_file() or child.suffix.lower() != ".jpg":
            raise RuntimeError(f"refusing to remove unexpected entry {child}")
    for child in frames.iterdir():
        child.unlink()
    frames.rmdir()


def cmd_benchmark(args: argparse.Namespace) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out).resolve() if args.out else DEFAULT_RUNS / f"benchmark-{stamp}-{os.getpid()}"
    out.mkdir(parents=True, exist_ok=False)
    recorder = FrameRecorder(
        out,
        fps=args.fps,
        backend=args.backend,
        monitor=args.monitor,
        scale=args.scale,
        max_width=args.max_width,
        jpeg_quality=args.jpeg_quality,
        log=lambda s: print(f"[capture] {s}", flush=True),
    )
    started = time.monotonic()
    recorder.start()
    if not recorder.wait_ready(timeout=10.0):
        err = recorder._first_error
        recorder.stop()
        raise RuntimeError(f"capture could not start: {err}")
    time.sleep(max(0.0, args.seconds))
    recorder.stop()
    elapsed = time.monotonic() - started
    frames = recorder.all_frames
    if not frames:
        raise RuntimeError(f"no frames captured: {recorder._first_error}")
    stats = compute_stats(frames, args.fps, elapsed).as_dict()
    summary = {
        "kind": "local-capture-benchmark",
        "sent_to_model": False,
        "elapsed_s": round(elapsed, 4),
        "capture": stats,
        "frames_kept": bool(args.keep_frames),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    if not args.keep_frames:
        _remove_only_frames(out)
    reminder = "Frames kept locally; nothing was sent to Terra." if args.keep_frames else "Screenshot JPEGs deleted; nothing was sent to Terra."
    print(f"[benchmark] {reminder} Metrics: {out / 'summary.json'}")
    return 0


SELFTEST_PROMPT = (
    "The attached images are sequential synthetic screen frames from a live capture. "
    "Read the large yellow LOCAL FRAME number in each image. Return JSON containing frame_numbers "
    "(those integers in chronological order), orb_color, and motion of the pink orb across the batch."
)
SELFTEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "frame_numbers": {"type": "array", "items": {"type": "integer"}},
        "orb_color": {"type": "string"},
        "motion": {"type": "string"},
    },
    "required": ["frame_numbers", "orb_color", "motion"],
    "additionalProperties": False,
}


def _config_from_args(args: argparse.Namespace, *, source: str, prompt: str, schema: dict[str, Any] | None) -> FeedConfig:
    return FeedConfig(
        source=source,
        backend="synthetic" if source == "synthetic" else args.backend,
        monitor=getattr(args, "monitor", 0),
        fps=args.fps,
        scale=args.scale,
        max_width=args.max_width,
        jpeg_quality=args.jpeg_quality,
        history_seconds=args.history_seconds,
        window_seconds=args.window_seconds,
        max_frames=args.max_frames,
        min_frames=args.min_frames,
        model=args.model,
        effort=args.effort,
        detail=args.detail,
        prompt=prompt,
        turns=args.turns,
        duration=args.duration,
        interval=args.interval,
        warmup_seconds=args.warmup_seconds,
        turn_timeout=args.turn_timeout,
        service_tier=args.service_tier,
        output_schema=schema,
        codex_binary=args.codex_bin,
        cwd=str(PROJECT_ROOT),
        runs_dir=args.runs_dir,
        clean_frames=bool(args.clean_frames),
        keep_all_frames=bool(getattr(args, "keep_frames", False)),
    )


def cmd_run(args: argparse.Namespace) -> int:
    prompt = _load_prompt(args.prompt, args.prompt_file)
    schema = _load_schema(args.schema_file)
    cfg = _config_from_args(args, source="desktop", prompt=prompt, schema=schema)
    summary = FeedRunner(cfg).run()
    return 0 if summary["status"] == "ok" else (130 if summary["status"] == "interrupted" else 1)


def cmd_selftest(args: argparse.Namespace) -> int:
    if args.turns == 0 and args.duration is None:
        args.duration = 20.0
    cfg = _config_from_args(args, source="synthetic", prompt=SELFTEST_PROMPT, schema=SELFTEST_SCHEMA)
    # Synthetic scene defaults to 720p background, then follows the same resize/JPEG path.
    cfg.backend = "synthetic"
    summary = FeedRunner(cfg).run()
    responses = Path(summary["responses_log"])
    passed = 0
    failed = 0
    if responses.exists():
        for line in responses.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            expected = [f["seq"] for f in rec["frames"]]
            try:
                parsed = json.loads(rec["result"].get("text", ""))
            except Exception:
                parsed = None
            ok = (
                rec["result"].get("status") == "completed"
                and isinstance(parsed, dict)
                and parsed.get("frame_numbers") == expected
                and "pink" in str(parsed.get("orb_color", "")).lower()
            )
            if ok:
                passed += 1
            else:
                failed += 1
            print(
                f"[selftest] turn {rec['index']}: {'PASS' if ok else 'FAIL'} "
                f"expected_frames={expected} got={parsed} latency={rec['result'].get('duration_s')}s "
                f"effective_fps={rec['effective_fps']}"
            )
    ok_all = summary["status"] == "ok" and passed > 0 and failed == 0 and passed == summary["turns_completed"]
    summary["selftest"] = {"passed": ok_all, "verified_turns": passed, "failed_turns": failed}
    summary_path = Path(summary["responses_log"]).parent / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[selftest] {'PASS' if ok_all else 'FAIL'} — verified {passed}/{summary['turns_completed']} completed turns; model={summary.get('model_thread')}; OAuth via Codex app-server")
    return 0 if ok_all else 1


def _run_agent(agent: ActionAgent, args: argparse.Namespace, source: str) -> dict[str, Any]:
    summary, _history = agent.run(
        source=source, backend=args.backend, fps=args.fps, turns=args.turns, duration=args.duration,
        max_frames=args.max_frames, min_frames=args.min_frames, window_seconds=args.window_seconds,
        model=args.model, scale=args.scale, monitor=args.monitor, detail=args.detail, effort=args.effort,
        service_tier=None if str(args.service_tier).lower() in ("default", "standard", "none", "off") else args.service_tier,
        clean_frames=bool(args.clean_frames), runs_dir=args.runs_dir, codex_binary=args.codex_bin,
        cwd=str(PROJECT_ROOT), interval=0.0, warmup_seconds=0.35,
    )
    return summary


def cmd_agent(args: argparse.Namespace, *, stop: threading.Event | None = None, on_summary: Callable[[str], None] | None = None) -> int:
    # `stop` ends the run promptly from outside; taking the mouse sets the same event.
    stop = stop or threading.Event()
    allowed = {part.strip().removeprefix("computer.") for part in args.allow.split(",") if part.strip()}
    if not allowed:
        raise ValueError("--allow must list at least one action")
    executor = Win32Executor(dry_run=bool(args.dry_run))
    agent = ActionAgent(args.task, executor=executor, allowed=allowed, fallback_model=args.fallback_model or None, max_failures=args.max_recoveries)
    source = "synthetic" if args.backend == "synthetic" else "desktop"
    if not args.no_cursor_overlay:
        try:
            executor.overlay = CursorOverlay(follow_pointer=not args.dry_run).start()
        except Exception as exc:
            print(f"[agent] cursor overlay unavailable, continuing without it: {exc}")
    executor.interrupt = agent.interrupt = stop
    agent.on_summary = on_summary
    takeover: UserTakeover | None = None
    if not args.dry_run and not args.ignore_user_mouse:
        # Give the real pointer back at once; the run itself ends moments later.
        monitor = UserTakeover(on_takeover=executor.overlay.dismiss if executor.overlay is not None else None, event=stop)
        try:
            takeover = monitor.start()
        except Exception as exc:
            print(f"[agent] WARNING: moving the mouse will NOT stop the agent ({exc}). Use Ctrl+C in this window.")
    linger = False
    try:
        summary = _run_agent(agent, args, source)
        # Finished by itself: leave the branded pointer until the user touches something.
        linger = summary["status"] != "interrupted" and not summary["agent"]["stopped_by_user"]
    finally:
        if takeover is not None:
            takeover.stop()
        if executor.overlay is not None:
            executor.overlay.stop(linger=linger)
    print(f"[agent] completed={agent.completed} turns={len(agent.history)} actions_log={agent.actions_path}")
    if summary["agent"]["stopped_by_user"]:
        print("[agent] You took control, so the agent stopped.")
        return 4
    if summary["status"] != "ok":
        return 1
    if agent.completed:
        return 0
    failed = any(record.get("error") or any(not entry.get("result", {}).get("ok") for entry in record.get("executed", [])) for record in agent.history)
    if failed:
        return 1
    print(f"[agent] SAFE LIMIT REACHED: the task was still in progress at the configured budget ({args.turns} turns / {args.duration:g}s). This is not a crash or a completed task. Increase --turns (0 = unlimited) or --duration to continue working longer.")
    return 3


def cmd_pill(_args: argparse.Namespace) -> int:
    from .pill import HOTKEYS, Pill

    def run_task(task: str, stop: threading.Event, on_summary: Callable[[str], None]) -> int:
        return cmd_agent(build_parser().parse_args(["agent", "--", task]), stop=stop, on_summary=on_summary)

    pill = Pill(run_task)
    keys = {action: label for action, _key, label in HOTKEYS.values()}
    print("Terra is at the top of your main monitor. Type a task, or click the microphone and say it.")
    print(f"Shortcuts: {keys['type']} = type, {keys['voice']} = microphone on/off, {keys['stop']} = stop the agent.")
    print("Moving the mouse also stops the agent. Keep this window open; close Terra with the X on the pill.")
    pill.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "models":
            return cmd_models(args)
        if args.command == "probe":
            return cmd_probe(args)
        if args.command == "benchmark":
            return cmd_benchmark(args)
        if args.command == "run":
            return cmd_run(args)
        if args.command == "selftest":
            return cmd_selftest(args)
        if args.command == "pill":
            return cmd_pill(args)
        if args.command == "agent":
            return cmd_agent(args)
        parser.error("unknown command")
        return 2
    except KeyboardInterrupt:
        print("\n[terra-feed] interrupted", flush=True)
        return 130
    except Exception as exc:
        print(f"[terra-feed] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
