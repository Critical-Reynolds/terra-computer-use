# Changelog

## v0.1.0

The first public release of Terra, a computer-use agent for Windows that works from typed or spoken instructions.

### Highlights

- **Text and voice bar** at the top of the main monitor, with keyboard shortcuts that work in any program.
- **Dictation** powered by `gpt-6.3-astra`, including follow-ups and saying "stop".
- **Full mouse control:** left, right, middle, and side buttons, double and triple click, drag, scroll, zoom, and press-and-hold.
- **Instant handover:** move the mouse and Terra stops. An unfinished drag goes back to where it began.
- **Branded pointer** with click markers, so you can always see what Terra is doing.
- **Validated plans:** if any action in a plan is invalid, none of it runs.
- **No API key:** Terra uses your existing Codex sign-in.

### Good to know

- Terra sends screenshots of all connected monitors to OpenAI while a task runs, and does not ask for confirmation before it acts. Read [Safety and privacy](README.md#safety-and-privacy) first.
- This is an early release, developed and tested on Windows 10 with Python 3.12.
