"""Friendly double-click launcher and interactive console for Terra Agent.

With command-line arguments this behaves like ``python -m terra_feed <args>``.
With none (double-clicking terra-agent.bat/.cmd) it shows the text and voice pill.
With --console, or if the pill cannot start, it prompts for tasks in the console and
keeps it open so errors are readable instead of the window vanishing.
"""
from __future__ import annotations

import sys
import time


def interactive() -> int:
    print("Terra Agent - OAuth desktop computer use")
    print("Describe a task in plain English. Use 'exit' or 'quit' to close.")
    print("Defaults: gpt-6.1-terra + priority Fast tier, low detail, 2 frames at 6 FPS; up to 80 turns / 15 minutes.")
    print("For lower latency on simple tasks use --model gpt-6-luna. All validated actions are enabled.")
    print("For a longer task, close with Ctrl+C then run from PowerShell, e.g.:")
    print('  .\\terra-agent.bat "your task" --turns 0 --duration 1800')
    while True:
        try:
            task = input("\nTask> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nClosing Terra Agent.")
            return 0
        if task.lower() in {"exit", "quit", "q", ":q"}:
            return 0
        if not task:
            print("Please enter a task, or 'quit' to exit.")
            continue
        from .__main__ import main
        started = time.monotonic()
        try:
            code = int(main(["agent", task]) or 0)
        except SystemExit as exc:
            code = int(exc.code or 0) if isinstance(exc.code, int) else 1
        except Exception as exc:  # keep the interactive window open with diagnostics
            print(f"\n[terra-agent] unexpected error: {type(exc).__name__}: {exc}", flush=True)
            code = 1
        elapsed = time.monotonic() - started
        print(f"\n[terra-agent] finished with exit code {code} after {elapsed:.1f}s.")
        if code == 3:
            print("SAFE LIMIT REACHED - this was NOT a crash. The task was still in progress when the turn/time budget ran out.")
            print("For long-running work, start from PowerShell with a larger budget:")
            print('  .\\terra-agent.bat "your task" --turns 0 --duration 1800')
        elif code == 4:
            print("You have control. Enter a new task whenever you are ready.")
        elif code != 0:
            print("The run stopped on an error. Check the printed error above and the latest runs folder.")
        print("The window stays open so you can start another task or type 'quit'.")


def cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--console"]:
        return interactive()
    from .__main__ import main
    if not args:
        if main(["pill"]) == 0:
            return 0
        print("The pill could not start, so you can type tasks here instead.")
        return interactive()
    # terra-agent is the desktop-agent launcher: the first positional argument is
    # the task, not a terra-feed subcommand. Allow an explicit "agent" too.
    if args[0] != "agent":
        args.insert(0, "agent")
    return int(main(args) or 0)


if __name__ == "__main__":
    raise SystemExit(cli())
