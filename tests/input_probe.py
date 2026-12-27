"""Visible local Tk probe for verifying Win32 input without touching other apps."""
import json, sys, time
from pathlib import Path
import tkinter as tk

out = Path(sys.argv[1]).resolve()
out.parent.mkdir(parents=True, exist_ok=True)
events = out.with_suffix(".events.jsonl")
events.write_text("", encoding="utf-8")
root = tk.Tk()
root.title("Terra executor input probe")
root.geometry("560x170+260+260")
root.attributes("-topmost", True)
root.configure(bg="#18324a")
label = tk.Label(root, text="Local Terra input self-test — entry box", font=("Segoe UI", 13), fg="white", bg="#18324a")
label.pack(pady=(14, 6))
entry = tk.Entry(root, font=("Segoe UI", 16), width=36)
entry.pack(pady=8)

def log(kind, **kw):
    with events.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "time": time.time(), **kw}) + "\n")

def on_click(event):
    log("click", x=event.x_root, y=event.y_root, button=event.num, widget="entry")

def on_key(event):
    log("key", keysym=event.keysym, char=event.char, value=entry.get(), widget=str(event.widget))

entry.bind("<Button-1>", on_click)
entry.bind("<KeyRelease>", on_key)
root.bind("<Map>", lambda e: root.after(200, lambda: (root.lift(), entry.focus_force())))
root.after(12000, root.destroy)
root.update_idletasks()
root.update()
x = entry.winfo_rootx() + entry.winfo_width() // 2
y = entry.winfo_rooty() + entry.winfo_height() // 2
out.write_text(json.dumps({"entry_x": x, "entry_y": y, "pid": __import__("os").getpid(), "geometry": root.geometry()}), encoding="utf-8")
log("ready", x=x, y=y)
root.mainloop()
