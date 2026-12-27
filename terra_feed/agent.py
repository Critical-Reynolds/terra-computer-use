"""Closed-loop Terra desktop agent: observe → plan → validate → act → observe."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .actions import ACTION_SCHEMA, ACTION_TYPES, MAX_ACTIONS, ActionPlanError, NativeAction, parse_action_plan, translate_actions
from .executor import ActionExecutor, Win32Executor
from .feed import FeedConfig, FeedRunner, TERRA_MODEL
from .takeover import UserTookControl

# What the agent is for; the detailed operating rules follow below.
OPERATIONAL_GOAL = """Operational goal: Help the user operate their computer through a live multimodal session.
Understand the screen and the user's requested outcome, then either guide the user or carry out the task directly. Act promptly using the latest observation and latest user intent. Verify changes from fresh visual feedback rather than assuming success. Respect user control by stopping or yielding when instructed. End cleanly when the task is complete, blocked, or the user asks to stop."""

AGENT_BASE_INSTRUCTIONS = OPERATIONAL_GOAL + """

You are the visual planner and computer-use controller for this local desktop agent. You receive chronologically ordered screenshots captured several times per second from the live desktop, plus execution feedback for the actions you chose previously. Decide a short, concrete next action plan toward the user's task.

Supported ways to help:
- To guide the user, you may move the pointer to the relevant control and explain what you found in `summary`.
- To perform work, use only the listed structured actions. `click` acts at the current pointer position, `scroll` acts there too, and `wait` lets a timed operation or animation progress.
- Operate the computer the way a person with a mouse would. Click the visible buttons, icons, menus, tabs, links, and fields for everything that can be clicked: for example, press a calculator's on-screen buttons and open apps by clicking their icon, the taskbar, or the Start button. Do not replace visible controls with typing, keyboard shortcuts, or named keys, even when that would be faster.
- Use the whole mouse as a person would. `click` takes a button and a count: count 1 for buttons, links, and menus; count 2 to open desktop icons and files or select a word; count 3 to select a line or paragraph. The right button opens context menus; `back` and `forward` are the side buttons for browser and folder history.
- `drag` presses at its first point, moves through the rest, and lets go at the last one. Use it for sliders, scrollbars, moving or resizing windows, moving files, selecting text or areas, panning, and drawing (add points for curves). It needs no `move` first.
- `zoom` zooms in or out at the pointer (Ctrl + mouse wheel) in browsers, maps, documents, and images; move over the content first.
- `mouse_down` and `mouse_up` are only for pressing and holding, or for a drag you must watch midway; otherwise prefer `click` and `drag`. To Ctrl- or Shift-click, `hold` the key, click, then `release`.
- Use the keyboard only to enter text into a text field you have clicked, when the user asks for keys, or when nothing on screen can be clicked to do the job (including games controlled by keys).
- Prefer beginning with a useful, low-risk action as soon as the latest frame supports it. Use `inspect` or `wait` only when you genuinely need a newer view or time to pass.
- After an action, compare the fresh frame with the expected effect. Correct mistakes instead of assuming the action succeeded.
- If the executor rejects a plan, read the exact corrective feedback and return a valid plan. Never claim an action happened until executor feedback confirms it.
- Do not control the agent's own terminal or settings. This is a desktop assistant acting for the user. Continue until the task is complete or genuinely blocked, then emit a stop action."""

AGENT_DEVELOPER_INSTRUCTIONS = """Each user message contains an image batch from one continuous capture. Newer frames are later. Coordinates are in original virtual-screen pixels, not downscaled image pixels; the image may be smaller than the screen. Move only to coordinates you can justify from the screenshot. click, zoom, scroll, and mouse_down use the current pointer position, so emit move immediately before them when targeting something. inspect is a harmless no-op that requests a fresh screenshot. When the screen is loading, animating, or a game is performing a timed action, use wait with 1–15 seconds instead of polling with several immediate inspect turns; the next observation happens after the wait. When several targets are already visible and will not move or change (such as calculator or keypad buttons), send the whole move, click, move, click sequence in one plan. Otherwise keep plans short: if an action will open, close, or move something, end the plan there and look again. Check the feedback after every turn. Output only the requested JSON."""


class ActionAgent:
    """Executes Terra's validated plan synchronously between inference turns."""

    def __init__(
        self,
        task: str,
        *,
        executor: ActionExecutor | None = None,
        allowed: set[str] | None = None,
        run_dir: Path | None = None,
        echo: Callable[[str], None] = print,
        fallback_model: str | None = "gpt-6.1-terra",
        max_failures: int = 3,
        interrupt: threading.Event | None = None,
    ) -> None:
        if not task.strip():
            raise ValueError("task must be non-empty")
        self.task = task.strip()
        self.executor = executor or Win32Executor()
        self.allowed = set(ACTION_TYPES) if allowed is None else set(allowed)
        unknown = self.allowed - set(ACTION_TYPES)
        if unknown:
            raise ValueError(f"unknown actions requested: {sorted(unknown)}")
        self.run_dir = run_dir
        self.echo = echo
        self.last_feedback = ""
        self.actions_path: Path | None = None
        self.history: list[dict[str, Any]] = []
        self.completed = False
        self.fresh_after = 0.0
        self.fallback_model = fallback_model or None
        self.max_failures = max(1, int(max_failures))
        self.current_model = "gpt-6.1-terra"
        self.consecutive_failures = 0
        self.on_summary: Callable[[str], None] | None = None  # receives each plan's one-line summary
        self.interrupt = interrupt  # set when the user takes the mouse

    def _recover_or_stop(self, record: dict[str, Any], feedback: str) -> bool:
        """Return True when another corrective turn is allowed."""
        self.consecutive_failures += 1
        record["retry_number"] = self.consecutive_failures
        self.last_feedback = feedback
        if self.fallback_model and self.current_model != self.fallback_model:
            self.echo(f"[agent] escalating planner from {self.current_model} to {self.fallback_model} after a failed turn")
            self.current_model = self.fallback_model
            record["fallback_to"] = self.fallback_model
        return self.consecutive_failures < self.max_failures

    def make_config(self, **overrides: Any) -> FeedConfig:
        vx, vy, vw, vh = self.executor.bounds
        prompt = (
            f"User task: {self.task}\n\n"
            f"Virtual desktop: x={vx}..{vx + vw - 1}, y={vy}..{vy + vh - 1} ({vw}×{vh} pixels). "
            "The screenshots may be downscaled versions of this entire desktop. "
            f"Return at most {MAX_ACTIONS} actions for this turn. Use stop when the task is complete."
        )
        cfg = FeedConfig(
            source="synthetic",
            model="gpt-6.1-terra",
            fps=6.0,
            scale=0.5,
            max_frames=2,
            min_frames=2,
            window_seconds=0.6,
            turns=80,
            duration=900.0,
            detail="low",
            effort="low",
            service_tier="priority",  # Codex Fast tier for Terra (1.5x speed when available)
            output_schema=ACTION_SCHEMA,
            base_instructions=AGENT_BASE_INSTRUCTIONS,
            developer_instructions=AGENT_DEVELOPER_INSTRUCTIONS,
            prompt=prompt,
            clean_frames=False,
        )
        cfg = replace(cfg, **overrides)
        # Output schema and prompt are always controlled by the action agent.
        cfg.output_schema = ACTION_SCHEMA
        cfg.prompt = prompt
        return cfg

    def context(self) -> str:
        if not self.last_feedback:
            return "No actions have been executed yet. This is the first observation."
        return "Executor feedback from the previous turn:\n" + self.last_feedback

    def on_response(self, turn: int, text: str) -> bool:
        record: dict[str, Any] = {"turn": turn, "time": time.time(), "model": self.current_model, "plan": None, "executed": []}
        stop = True
        try:
            plan = parse_action_plan(text)
            record["plan"] = plan
            if self.on_summary is not None:
                self.on_summary(str(plan.get("summary") or ""))
            vx, vy, vw, vh = self.executor.bounds
            native_actions = translate_actions(plan, allowed=self.allowed, width=vw, height=vh, x_min=vx, y_min=vy)
            if not native_actions:
                raise ActionPlanError("plan contained no actions; emit at least one inspect, wait, input action, or stop")
        except ActionPlanError as exc:
            # Atomic validation: no action from this plan ran. Tell the planner exactly
            # what was wrong and give it a chance to correct itself, rather than aborting
            # the whole task on a harmless schema/key-name mismatch.
            record["error"] = str(exc)
            record["error_kind"] = "plan_validation"
            feedback = (
                f"Your previous plan was rejected BEFORE execution: {exc}. "
                "Use only the allowed action types and fields. For keys use one character, a named key like ENTER/WIN/TAB, "
                "or a chord like Ctrl+L. Return a corrected plan that advances the task."
            )
            self.echo(f"[agent] {feedback}")
            stop = not self._recover_or_stop(record, feedback)
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["error_kind"] = "internal"
            self.last_feedback = f"Agent error: {record['error']}"
            self.echo(f"[agent] {self.last_feedback}")
            stop = True
        else:
            execution_failed = user_took_control = False
            for action in native_actions:
                native = action.native
                try:
                    result = self.executor.perform(native)
                except UserTookControl as exc:
                    user_took_control = True
                    result = {"ok": False, "type": native.get("type"), "error": str(exc)}
                except Exception as exc:
                    result = {"ok": False, "type": native.get("type"), "error": f"{type(exc).__name__}: {exc}"}
                entry = {"native": native, "model_action": action.model_action, "result": result}
                record["executed"].append(entry)
                self.echo(f"[action {len(self.history) + 1}.{len(record['executed'])}] {json.dumps(entry, ensure_ascii=False)}")
                if user_took_control:
                    break
                if not result.get("ok"):
                    execution_failed = True
                    break
                if native.get("type") == "computer.stop":
                    self.completed = True
                    break
            if user_took_control:
                record["stopped_by"] = "user"
                stop = True
            elif execution_failed:
                record["error"] = "native executor reported a failed action"
                record["error_kind"] = "execution"
                feedback = (
                    "Executor feedback:\n" + json.dumps(record["executed"], ensure_ascii=False) +
                    "\nThe last action failed and any held keys were released. Re-observe the fresh screen and choose a different, valid recovery action; do not assume the failed action took effect."
                )
                self.echo("[agent] action failed; requesting a corrective plan from a fresh observation")
                stop = not self._recover_or_stop(record, feedback)
            else:
                self.consecutive_failures = 0
                self.last_feedback = json.dumps(record["executed"], ensure_ascii=False)
                stop = self.completed
        self.history.append(record)
        if self.actions_path is not None:
            with self.actions_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        # The next inference may only use frames captured after these actions finished,
        # so the model sees their real effect rather than the pre-action screen.
        # Must be perf_counter, the clock Frame.captured_mono uses: on Windows it can
        # differ from time.monotonic() by hundreds of milliseconds.
        self.fresh_after = time.perf_counter()
        return not stop

    def run(self, **overrides: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cfg = self.make_config(**overrides)
        self.current_model = cfg.model
        runner = FeedRunner(cfg, echo=self.echo, on_response=self.on_response, context_provider=self.context, fresh_after_provider=lambda: self.fresh_after, model_provider=lambda: self.current_model, cancel=self.interrupt)
        # FeedRunner creates its run directory inside run(); set by a small wrapper after creation.
        original_new = runner._new_run_dir

        def new_dir() -> Path:
            path = original_new()
            self.run_dir = path
            self.actions_path = path / "actions.jsonl"
            return path

        runner._new_run_dir = new_dir  # type: ignore[method-assign]
        try:
            summary = runner.run()
        finally:
            close = getattr(self.executor, "close", None)
            if callable(close):
                close()
        summary["agent"] = {"task": self.task, "completed": self.completed, "stopped_by_user": bool(self.interrupt and self.interrupt.is_set() and not self.completed), "turns": len(self.history), "final_planner": self.current_model, "fallback_model": self.fallback_model, "actions_log": str(self.actions_path) if self.actions_path else None}
        if self.run_dir is not None:
            (self.run_dir / "agent.json").write_text(json.dumps({"task": self.task, "completed": self.completed, "turns": self.history}, indent=2, ensure_ascii=False), encoding="utf-8")
            (self.run_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        return summary, self.history
