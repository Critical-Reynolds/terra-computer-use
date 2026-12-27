"""Structured action plans for the desktop agent.

The model may only request the actions defined here. Plans are validated and then
translated to ``computer.*`` commands, which executor.py carries out.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# Structured-output schema understood by Codex app-server's outputSchema.
# Each action variant lists every property as required, with no extra properties.
# Enough to click through a short button sequence (move + click each) in one turn.
MAX_ACTIONS = 12
ACTION_TYPES = ["inspect", "wait", "move", "click", "drag", "mouse_down", "mouse_up", "scroll", "zoom", "text", "press", "hold", "release", "stop"]
CLICK_BUTTONS = ("left", "right", "middle", "back", "forward")
DRAG_BUTTONS = ("left", "right", "middle")
MAX_DRAG_POINTS = 20


def _variant(kind: str, extra: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {
        "type": {"type": "string", "enum": [kind]},
        "reason": {"type": "string"},
    }
    props.update(extra)
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "actions": {
            "type": "array",
            "maxItems": MAX_ACTIONS,
            "items": {
                "anyOf": [
                    _variant("inspect", {}),
                    _variant("wait", {"seconds": {"type": "integer"}}),
                    _variant("move", {"x": {"type": "integer"}, "y": {"type": "integer"}}),
                    _variant("click", {"button": {"type": "string", "enum": list(CLICK_BUTTONS)}, "count": {"type": "integer"}}),
                    _variant("drag", {
                        "button": {"type": "string", "enum": list(DRAG_BUTTONS)},
                        "points": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": MAX_DRAG_POINTS,
                            "items": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"], "additionalProperties": False},
                        },
                    }),
                    _variant("mouse_down", {"button": {"type": "string", "enum": list(DRAG_BUTTONS)}}),
                    _variant("mouse_up", {"button": {"type": "string", "enum": list(DRAG_BUTTONS)}}),
                    _variant("zoom", {"direction": {"type": "string", "enum": ["in", "out"]}, "amount": {"type": "integer"}}),
                    _variant("scroll", {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]}, "amount": {"type": "integer"}}),
                    _variant("text", {"text": {"type": "string"}}),
                    _variant("press", {"character": {"type": "string"}}),
                    _variant("hold", {"key": {"type": "string"}}),
                    _variant("release", {}),
                    _variant("stop", {}),
                ]
            },
        },
    },
    "required": ["summary", "actions"],
    "additionalProperties": False,
}

DRIVER_PROMPT = """You are the action planner for a computer-use executor.
The attached images are chronological samples of the current desktop. Choose at most four short actions.
Use 'inspect' when you need a fresh observation and have no specific target. Use x/y in virtual-screen pixels only for a target you can actually locate; the executor moves the pointer there before clicking.
Prefer a small safe plan over a speculative one. For this calibration run, choose 'inspect' when unsure. Return the requested JSON only."""

_MODIFIERS = {"ctrl", "control", "shift", "alt", "win", "windows", "cmd", "super", "meta"}
_MOD_CANON = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt", "win": "win", "windows": "win", "cmd": "win", "super": "win", "meta": "win"}
_KEYS = {
    "ctrl", "control", "shift", "alt", "win", "windows", "cmd", "super", "meta",
    "enter", "return", "esc", "escape", "tab", "space", "backspace", "delete", "del",
    "insert", "ins", "up", "down", "left", "right", "home", "end", "pageup", "pgup", "pagedown", "pgdn",
    *{f"f{i}" for i in range(1, 25)},
}
_SAFE_TYPES = {"inspect", "stop"}


class ActionPlanError(ValueError):
    pass


@dataclass
class NativeAction:
    """Validated command ready for the native bridge, with its original request."""
    native: dict[str, Any]
    model_action: dict[str, Any] = field(default_factory=dict)


def parse_action_plan(text: str) -> dict[str, Any]:
    """Parse strict JSON returned by Terra; tolerate only a surrounding code fence."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ActionPlanError(f"Terra returned non-JSON action plan: {exc}") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("actions"), list):
        raise ActionPlanError("action plan must be an object with an actions array")
    return obj


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def translate_actions(plan: dict[str, Any], *, allowed: set[str] | None = None, width: int | None = None, height: int | None = None, x_min: int = 0, y_min: int = 0) -> list[NativeAction]:
    """Validate the model's high-level plan and translate it to native computer.* ops.

    ``width``/``height`` are virtual-screen bounds. Coordinates outside them are rejected.
    Click emits a native move followed by click because native click carries only a button.
    """
    # Only None means "everything"; an empty set must allow nothing.
    allowed = set(ACTION_TYPES) if allowed is None else allowed
    out: list[NativeAction] = []

    def point(value: Any, what: str) -> tuple[int, int]:
        x, y = (value.get("x"), value.get("y")) if isinstance(value, dict) else (None, None)
        if not _integer(x) or not _integer(y):
            raise ActionPlanError(f"{what} requires integer x and y")
        if (width is not None and not x_min <= x < x_min + width) or (height is not None and not y_min <= y < y_min + height):
            raise ActionPlanError(f"{what} ({x},{y}) is outside the virtual screen")
        return x, y

    actions = plan.get("actions")
    if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
        raise ActionPlanError(f"actions must be an array of at most {MAX_ACTIONS} items")
    for a in actions:
        if not isinstance(a, dict):
            raise ActionPlanError("each action must be an object")
        kind = str(a.get("type", "")).removeprefix("computer.")
        if kind not in allowed:
            raise ActionPlanError(f"action {kind!r} is not enabled")
        if kind in ("inspect", "stop", "release"):
            native = {"type": f"computer.{kind}"}
        elif kind == "wait":
            seconds = a.get("seconds")
            if not isinstance(seconds, int) or isinstance(seconds, bool) or not 1 <= seconds <= 15:
                raise ActionPlanError("wait requires integer seconds from 1 through 15")
            native = {"type": "computer.wait", "seconds": seconds}
        elif kind == "move":
            x, y = point(a, "move")
            native = {"type": "computer.move", "x": {"absolute": x}, "y": {"absolute": y}}
        elif kind == "click":
            button = a.get("button", "left")
            count = a.get("count", 1)
            if button not in CLICK_BUTTONS:
                raise ActionPlanError(f"click button must be one of {', '.join(CLICK_BUTTONS)}")
            if not _integer(count) or not 1 <= count <= 3:
                raise ActionPlanError("click count must be 1 (single), 2 (double) or 3 (triple)")
            native = {"type": "computer.click", "button": button, "count": count}
        elif kind == "drag":
            button, points = a.get("button", "left"), a.get("points")
            if button not in DRAG_BUTTONS:
                raise ActionPlanError(f"drag button must be one of {', '.join(DRAG_BUTTONS)}")
            if not isinstance(points, list) or not 2 <= len(points) <= MAX_DRAG_POINTS:
                raise ActionPlanError(f"drag requires 2 to {MAX_DRAG_POINTS} points, from start to end")
            native = {"type": "computer.drag", "button": button, "points": [list(point(p, "drag point")) for p in points]}
        elif kind in ("mouse_down", "mouse_up"):
            button = a.get("button", "left")
            if button not in DRAG_BUTTONS:
                raise ActionPlanError(f"{kind} button must be one of {', '.join(DRAG_BUTTONS)}")
            native = {"type": f"computer.{kind}", "button": button}
        elif kind == "zoom":
            direction, amount = a.get("direction"), a.get("amount", 1)
            if direction not in ("in", "out"):
                raise ActionPlanError("zoom direction must be in or out")
            if not _integer(amount) or not 1 <= amount <= 10:
                raise ActionPlanError("zoom amount must be an integer from 1 through 10")
            native = {"type": "computer.zoom", "direction": direction, "amount": amount}
        elif kind == "scroll":
            direction = a.get("direction")
            amount = a.get("amount", 3)
            if direction not in ("up", "down", "left", "right"):
                raise ActionPlanError("scroll direction must be up, down, left, or right")
            if not isinstance(amount, int) or isinstance(amount, bool) or not 1 <= amount <= 20:
                raise ActionPlanError("scroll amount must be an integer from 1 through 20")
            native = {"type": "computer.scroll", "direction": direction, "amount": amount}
        elif kind == "text":
            text = a.get("text")
            if not isinstance(text, str) or not text:
                raise ActionPlanError("text action requires non-empty text")
            native = {"type": "computer.text", "text": text}
        elif kind == "press":
            ch = a.get("character")
            if not isinstance(ch, str) or not ch:
                raise ActionPlanError("press requires one typed character or a named key")
            if len(ch) == 1:
                native = {"type": "computer.press", "character": ch}
            elif "+" in ch:
                # Models naturally write shortcuts as one token: Ctrl+L, Ctrl+Shift+T, Win+R.
                parts = [part.strip().lower() for part in ch.split("+")]
                if len(parts) < 2 or len(parts) > 4 or not all(p in _MODIFIERS for p in parts[:-1]):
                    raise ActionPlanError(f"invalid key chord {ch!r}; expected modifiers plus one key, e.g. Ctrl+L")
                primary = parts[-1]
                valid_primary = (len(primary) == 1 and primary.isascii() and primary.isalnum()) or (primary in _KEYS and primary not in _MODIFIERS)
                if not valid_primary:
                    raise ActionPlanError(f"invalid primary key in chord {ch!r}")
                native = {"type": "computer.press", "character": "+".join([_MOD_CANON[p] for p in parts[:-1]] + [primary])}
            elif ch.lower() in _KEYS:
                # Models naturally write keys such as WIN, ENTER, or TAB. Preserve the
                # original token for the audit trail but hand the executor canonical lower-case.
                native = {"type": "computer.press", "character": ch.lower()}
            else:
                raise ActionPlanError(f"press requires one typed character, a supported key name, or a modifier chord such as Ctrl+L; got {ch!r}")
        elif kind == "hold":
            key = str(a.get("key", "")).lower()
            if key not in _KEYS:
                raise ActionPlanError("hold requires a supported modifier/navigation key")
            native = {"type": "computer.hold", "key": key}
        else:
            raise ActionPlanError(f"unsupported action {kind!r}")
        out.append(NativeAction(native=native, model_action=a))
    return out
