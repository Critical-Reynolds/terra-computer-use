"""Small synchronous client for the installed Codex app-server.

Authentication stays entirely inside Codex: this module never reads auth.json,
an OAuth token, or an API key. It launches the same installed `codex app-server`
that the native apps use and talks newline-delimited protocol messages over stdio.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


class CodexError(RuntimeError):
    """An error response or failed turn from Codex app-server."""


class TurnCancelled(Exception):
    """The caller cancelled a running turn."""


def find_codex_binary(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Locate the installed Codex CLI without touching its credential store."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get("TERRA_CODEX_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    which = shutil.which("codex") or shutil.which("codex.exe")
    if which:
        candidates.append(Path(which))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        root = Path(local) / "OpenAI" / "Codex" / "bin"
        if root.is_dir():
            # Version directories: prefer the newest executable by mtime.
            candidates.extend(sorted(root.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True))
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise FileNotFoundError(
        "Codex CLI was not found. Install/update the ChatGPT desktop app or set TERRA_CODEX_BIN."
    )


def _clean_diagnostic(text: str) -> str:
    """Avoid carrying credential-looking strings into logs."""
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", text)
    text = re.sub(r"(?i)((?:access_token|refresh_token|id_token|api[_-]?key)\s*[=:]\s*\"?)[^\s\",}]+", r"\1<redacted>", text)
    return text


@dataclass
class TurnResult:
    thread_id: str
    turn_id: str
    status: str
    text: str
    duration_s: float
    model: str | None = None
    usage: Any = None
    error: Any = None
    notifications: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self, include_events: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "status": self.status,
            "text": self.text,
            "duration_s": round(self.duration_s, 4),
        }
        for key in ("model", "usage", "error"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if include_events:
            out["notifications"] = self.notifications
        return out


class CodexAppServer:
    """Owns one `codex app-server` child process and a persistent Terra thread."""

    def __init__(
        self,
        binary: str | os.PathLike[str] | None = None,
        *,
        cwd: str | os.PathLike[str] | None = None,
        startup_timeout: float = 30.0,
        verbose: bool = False,
    ) -> None:
        self.binary = find_codex_binary(binary)
        self.cwd = str(Path(cwd or os.getcwd()).resolve())
        self.startup_timeout = startup_timeout
        self.verbose = verbose
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            [str(self.binary), "app-server", "--stdio"],
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        assert self.proc.stdin and self.proc.stdout and self.proc.stderr
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._notifications: queue.Queue[dict[str, Any]] = queue.Queue()
        self._next_id = 0
        self._recent_messages: deque[str] = deque(maxlen=120)
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._closed = False
        self._reader = threading.Thread(target=self._read_stdout, name="codex-app-server-stdout", daemon=True)
        self._err_reader = threading.Thread(target=self._read_stderr, name="codex-app-server-stderr", daemon=True)
        self._reader.start()
        self._err_reader.start()
        self.thread_id: str | None = None
        self.model: str | None = None
        self.server_info: Any = None

    # ---- low-level transport -------------------------------------------------
    def _send(self, message: dict[str, Any]) -> None:
        if self._closed or self.proc.poll() is not None:
            raise CodexError(f"codex app-server exited (code={self.proc.poll()}): {' | '.join(self._stderr_tail)[-800:]}")
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _read_stderr(self) -> None:
        assert self.proc.stderr
        for raw in self.proc.stderr:
            line = _clean_diagnostic(raw.rstrip("\r\n"))
            if line:
                self._stderr_tail.append(line)
                if self.verbose:
                    print(f"[codex stderr] {line}", flush=True)

    def _read_stdout(self) -> None:
        assert self.proc.stdout
        for raw in self.proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._recent_messages.append(_clean_diagnostic(line[:1000]))
                if self.verbose:
                    print(f"[codex non-json] {line[:300]}", flush=True)
                continue
            if not isinstance(msg, dict):
                continue
            self._recent_messages.append(_clean_diagnostic(line[:1000]))
            mid = msg.get("id")
            if "method" in msg and mid is not None:
                # Server-initiated request. This feed exposes no tools, so decline
                # anything unexpected instead of leaving the turn waiting.
                try:
                    self._send({"id": mid, "error": {"code": -32601, "message": "Client does not expose tools"}})
                except Exception:
                    pass
                continue
            if mid is not None and ("result" in msg or "error" in msg):
                with self._pending_lock:
                    waiter = self._pending.get(mid)
                if waiter is not None:
                    waiter.put(msg)
                continue
            if "method" in msg:
                self._notifications.put(msg)
        # Wake anyone waiting for a response.
        with self._pending_lock:
            waiters = list(self._pending.values())
        for waiter in waiters:
            waiter.put({"__eof__": True})

    def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
        with self._pending_lock:
            self._next_id += 1
            rid = self._next_id
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = waiter
        message: dict[str, Any] = {"id": rid, "method": method}
        if params is not None:
            message["params"] = params
        try:
            self._send(message)
            try:
                msg = waiter.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError(f"Timed out waiting for {method} after {timeout:.1f}s") from exc
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)
        if msg.get("__eof__"):
            raise CodexError(f"codex app-server closed while waiting for {method}: {' | '.join(self._stderr_tail)[-800:]}")
        if "error" in msg:
            err = msg["error"]
            raise CodexError(f"{method} failed: {err}")
        return msg.get("result")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    # ---- protocol operations -------------------------------------------------
    def start(self) -> Any:
        self.server_info = self.request(
            "initialize",
            {
                "capabilities": {"experimentalApi": True, "optOutNotificationMethods": []},
                "clientInfo": {"name": "terra-feed", "title": "Terra Feed", "version": "0.1.0"},
            },
            timeout=self.startup_timeout,
        )
        self.notify("initialized")
        return self.server_info

    def list_models(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        result = self.request("model/list", {"includeHidden": include_hidden, "limit": 200}, timeout=30.0)
        return list(result.get("data", []))

    def start_thread(
        self,
        *,
        model: str = "gpt-6.1-terra",
        base_instructions: str | None = None,
        developer_instructions: str | None = None,
        ephemeral: bool = True,
        service_tier: str | None = None,
    ) -> str:
        params: dict[str, Any] = {
            "model": model,
            "cwd": self.cwd,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "ephemeral": ephemeral,
        }
        if base_instructions is not None:
            params["baseInstructions"] = base_instructions
        if developer_instructions is not None:
            params["developerInstructions"] = developer_instructions
        if service_tier is not None:
            params["serviceTier"] = service_tier
        result = self.request("thread/start", params, timeout=45.0)
        thread = result.get("thread") or {}
        tid = thread.get("id") or result.get("threadId")
        if not tid:
            raise CodexError(f"thread/start returned no thread id: {str(result)[:500]}")
        self.thread_id = str(tid)
        self.model = str(result.get("model") or model)
        return self.thread_id

    def run_turn(
        self,
        inputs: Iterable[dict[str, Any]],
        *,
        effort: str | None = "low",
        output_schema: dict[str, Any] | None = None,
        timeout: float = 180.0,
        service_tier: str | None = None,
        cancel: threading.Event | None = None,
    ) -> TurnResult:
        if not self.thread_id:
            raise CodexError("start a thread before running a turn")
        params: dict[str, Any] = {"threadId": self.thread_id, "input": list(inputs)}
        if effort is not None:
            params["effort"] = effort
        if output_schema is not None:
            params["outputSchema"] = output_schema
        if service_tier is not None:
            params["serviceTierForTurn"] = service_tier
        started = time.monotonic()
        result = self.request("turn/start", params, timeout=45.0)
        turn = result.get("turn") or {}
        turn_id = str(turn.get("id") or "")
        if not turn_id:
            raise CodexError(f"turn/start returned no turn id: {str(result)[:500]}")

        deltas: list[str] = []
        completed_items: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        final_turn: dict[str, Any] | None = None
        notification_error: Any = None
        token_usage: Any = None
        deadline = started + timeout

        while True:
            if cancel is not None and cancel.is_set():
                try:
                    self.request("turn/interrupt", {"threadId": self.thread_id, "turnId": turn_id}, timeout=1.0)
                except Exception:
                    pass
                raise TurnCancelled(turn_id)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Best effort: stop spending tokens on a turn we no longer need.
                try:
                    self.request("turn/interrupt", {"threadId": self.thread_id, "turnId": turn_id}, timeout=5.0)
                except Exception:
                    pass
                recent = ", ".join(str(e.get("method")) for e in events[-12:])
                raise TimeoutError(f"Terra turn {turn_id} exceeded {timeout:.1f}s (recent events: {recent or 'none'})")
            try:
                note = self._notifications.get(timeout=remaining if cancel is None else min(remaining, 0.05))
            except queue.Empty:
                continue
            events.append(note)
            method = note.get("method")
            p = note.get("params") or {}
            if p.get("threadId") not in (None, self.thread_id):
                continue
            if p.get("turnId") not in (None, turn_id):
                continue
            if method == "item/agentMessage/delta":
                deltas.append(str(p.get("delta", "")))
            elif method == "item/completed":
                item = p.get("item") or {}
                if item.get("type") in ("agentMessage", "agent_message"):
                    completed_items.append(item)
            elif method == "thread/tokenUsage/updated":
                token_usage = p.get("tokenUsage", token_usage)
            elif method == "error":
                if p.get("turnId") in (None, turn_id):
                    notification_error = p.get("error", p)
            elif method == "turn/completed":
                t = p.get("turn") or {}
                if t.get("id") == turn_id:
                    final_turn = t
                    break

        assert final_turn is not None
        status = str(final_turn.get("status") or "unknown")
        error = final_turn.get("error") or notification_error
        # Final structured agent message is preferred; deltas are the fallback.
        text = ""
        for item in completed_items:
            candidate = item.get("text")
            if isinstance(candidate, str) and candidate:
                text = candidate
        if not text:
            text = "".join(deltas)
        return TurnResult(
            thread_id=self.thread_id,
            turn_id=turn_id,
            status=status,
            text=text,
            duration_s=time.monotonic() - started,
            model=self.model,
            usage=final_turn.get("usage") or token_usage,
            error=error,
            notifications=events,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

    def __enter__(self) -> "CodexAppServer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
