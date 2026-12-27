<p align="center">
  <img src="assets/banner.png" alt="Terra: say it or type it, and Terra does it on your PC. The illustration shows the Terra bar with a task and Terra's pointer clicking a calculator button." width="100%">
</p>

<h1 align="center">Terra: AI computer-use agent for Windows</h1>

<p align="center">
  <strong>Control your PC with voice or text</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-40D2B4?style=flat-square&labelColor=0C121E" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12-40D2B4?style=flat-square&labelColor=0C121E&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-40D2B4?style=flat-square&labelColor=0C121E" alt="Platform: Windows 10 and 11">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-0.1.0-40D2B4?style=flat-square&labelColor=0C121E" alt="Version 0.1.0"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#features">Features</a> ·
  <a href="#command-line">Command line</a> ·
  <a href="#safety-and-privacy">Safety and privacy</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#faq">FAQ</a>
</p>

Terra is an open-source AI agent that automates your Windows desktop. Say or type what you want done in plain English, and it looks at your screen and operates the mouse and keyboard to do it, in the apps you already use. It is written in Python and runs through your existing [OpenAI Codex](https://developers.openai.com/codex) sign-in, so no API key is needed.

> **Terra controls your real mouse and keyboard and sends screenshots of your desktop to OpenAI.** Read [Safety and privacy](#safety-and-privacy) before your first run.

## Features

- **Text or voice.** A small bar at the top of the main monitor takes typed tasks or dictation.
- **Works like a person.** Terra clicks the buttons, menus, and icons on screen, and types only where typing is needed.
- **Full mouse control.** Click, double-click, right-click, drag, scroll, zoom, and press-and-hold.
- **You stay in charge.** Move the mouse and Terra stops and hands back control.
- **Visible activity.** A branded pointer and click markers show what Terra is doing. The bar and click markers are hidden from the screenshots it takes.
- **Checked actions.** Every plan is validated before any input is sent, and Terra looks at the screen again after acting.

## Requirements

- Windows 10 or 11 (developed and tested on Windows 10)
- Python 3.12
- The Codex CLI or the ChatGPT desktop app, installed and signed in, with access to `gpt-6.1-terra`
- For voice: a microphone and access to `gpt-6.3-astra`

## Installation

Download or clone this repository, open PowerShell in the folder that contains this README, and run:

```powershell
python -m pip install -r requirements.txt
```

If you use the Codex CLI and have not signed in yet:

```powershell
codex login
```

Then check that `gpt-6.1-terra` is in the list for your account:

```powershell
python -m terra_feed models
```

If Codex is not found automatically, set the `TERRA_CODEX_BIN` environment variable to the full path of `codex.exe`.

## Quick start

Double-click `terra-agent.bat`, or run:

```powershell
.\terra-agent.bat
```

The Terra bar appears at the top of your main monitor. Type a task and press Enter, or click the microphone and say it:

- "Open Calculator and work out 17 times 23."
- "Zoom in on this page."
- "Move this window to the left side of the screen."

Keep the console window open while you use Terra. Click the **X** on the bar to close it.

### Keyboard shortcuts

These work in any program, unless another program already uses them:

| Shortcut | Action |
|---|---|
| Ctrl+Alt+T | Type a task |
| Ctrl+Alt+V | Turn the microphone on or off |
| Ctrl+Alt+S | Stop the current task |

### Voice

Voice is for dictation: Terra acts on what you say and does not speak back. Follow-ups such as "now multiply that by two" work, and saying "stop" ends the current task. A new task replaces the one in progress. The microphone stays on until you turn it off.

## Command line

Run a single task without the bar:

```powershell
.\terra-agent.bat "Open Notepad and write a short shopping list."
```

Plan a task without sending any mouse or keyboard input:

```powershell
.\terra-agent.bat "Open the Start menu." --dry-run
```

| Option | Purpose |
|---|---|
| `--dry-run` | Plan and validate only; send no input |
| `--allow move,click,stop` | Enable only the listed actions |
| `--turns N` | Maximum number of turns (default 80; 0 for no limit) |
| `--duration SECONDS` | Time limit (default 900) |
| `--clean-frames` | Delete the remaining screenshots after the run |
| `--ignore-user-mouse` | Keep going when you move the mouse |
| `--no-cursor-overlay` | Turn off the branded pointer and click markers |
| `--service-tier default` | Do not use the faster tier, which uses more of your allowance |

For every option, run `python -m terra_feed agent --help`. To enter tasks in the console instead of the bar, run `.\terra-agent.bat --console`.

| Exit code | Meaning |
|---:|---|
| 0 | Terra finished |
| 1 | An error occurred |
| 3 | The turn or time limit was reached |
| 4 | You took control |

## Safety and privacy

**What is sent to OpenAI**

- Screenshots of **all** connected monitors while a task is running. Close or hide anything you do not want to share.
- While the microphone is on, short recordings of anything it picks up as speech, including people nearby.

Both are sent through your Codex sign-in.

**What is stored on your computer**

- Each run writes a folder in `runs/` with its final screenshots and a log of its actions, including any text Terra typed. Older screenshots are deleted during the run. `runs/` is ignored by git; delete it whenever you like.
- Voice recordings are temporary files, deleted once they have been understood.

**Using Terra safely**

- Stay at the computer while it works. Move the mouse or press Ctrl+Alt+S to stop it.
- Terra does not ask for confirmation before it acts. Avoid tasks involving payments, passwords, or anything you cannot undo.
- Text on a web page or in a document could mislead the model into doing something you did not ask for. Be careful with content you do not trust.

## How it works

1. Terra captures the desktop several times a second.
2. The newest frames, your task, and the results of the previous actions go to `gpt-6.1-terra` through the local Codex app server.
3. The model returns a short plan as structured JSON. Terra checks every action and coordinate, and rejects the whole plan if any part is invalid.
4. Terra carries out the plan with standard Windows input, then captures fresh frames and repeats until the task is done.

Voice recordings go to `gpt-6.3-astra`, which turns them into tasks. It never receives screenshots.

| Path | Contents |
|---|---|
| `terra_feed/pill.py` | Text and voice bar, keyboard shortcuts |
| `terra_feed/voice.py` | Microphone recording and dictation |
| `terra_feed/agent.py` | Model instructions and the observe-plan-act loop |
| `terra_feed/actions.py` | Action schema and validation |
| `terra_feed/executor.py` | Mouse and keyboard input |
| `terra_feed/takeover.py` | Detects when you use the mouse |
| `terra_feed/overlay.py` | Branded pointer and click markers |
| `terra_feed/capture.py`, `feed.py` | Screen capture and model turns |
| `terra_feed/codex_client.py` | Connection to the Codex app server |
| `tests/input_probe.py` | Manual test window for mouse and keyboard input |

## Limitations

- Each step waits for a response from the model, so Terra is not suited to fast games or anything that needs instant reactions.
- Windows does not let Terra control programs running as administrator unless Terra is too.
- Zoom uses Ctrl + mouse wheel, which some programs ignore.
- The bar follows the Windows text size setting but has not been tested with screen readers.
- A run that recovers from an error and then reaches its limit exits with code 1 instead of 3.

## Troubleshooting

| Problem | What to try |
|---|---|
| "Codex CLI was not found" | Install Codex or the ChatGPT desktop app, or set `TERRA_CODEX_BIN` |
| The microphone does not start | Allow desktop apps to use the microphone in Windows privacy settings, and check the default input device |
| A shortcut does nothing | Another program may be using it; the console lists any that are unavailable |
| Terra stops straight away | The mouse may have moved; leave it still, or use `--ignore-user-mouse` on the command line |
| The pointer still looks branded after a task | Move the mouse or press a key; it changes back at your next input |

## FAQ

### What is a computer-use agent?

An AI program that operates a computer through its normal interface. Terra looks at screenshots, decides what to do next, and then clicks, drags, scrolls, and types like a person would, so apps need no special integration.

### Can I control my PC by voice?

Yes. Click the microphone on the Terra bar or press Ctrl+Alt+V, then say what you want done. You can also type every task.

### Do I need an OpenAI API key?

No. Terra uses the Codex sign-in already on your computer, and tasks count towards that account's usage limits.

### Does Terra work on macOS or Linux?

No. It relies on Windows features for screen capture, input, and the on-screen pointer.

### Does it run offline?

No. Terra itself runs on your computer, but the AI models run on OpenAI's servers. See [Safety and privacy](#safety-and-privacy) for what is sent.

### How do I stop it?

Move the mouse, press Ctrl+Alt+S, or say "stop" while the microphone is on.

## License

Terra is released under the [MIT License](LICENSE).

## Disclaimer

Terra is an independent project and is not affiliated with or endorsed by OpenAI. You are responsible for what it does on your computer and for following the terms of the services it uses.
