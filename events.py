#!/usr/bin/env python3
"""claude-hand-events — слушает события доступности (AT-SPI) всех приложений и пишет, когда у какого процесса
что-то менялось. Claude Hand по этому файлу понимает, можно ли взять дерево окна из памяти (событий не было —
окно то же) и когда окно после действия затихло — без повторных обходов (19.12, «как Skydive»).

Файл: $XDG_RUNTIME_DIR/claude-hand/events.json = {"t": сейчас, "start": запуск, "pids": {pid: время последнего события}}.
Пишется не чаще 20 раз в секунду и раз в 2 с как пульс (по "t" читатель видит, что служба жива).
GTK, Qt и Gecko (Zen, Firefox) события шлют; Chromium/Electron — почти нет, для них Claude Hand по-прежнему опрашивает.
"""
import json
import os
import sys
import time

import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib  # noqa: E402

RUN = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "claude-hand")
OUT = os.path.join(RUN, "events.json")
STATE = {"pids": {}, "dirty": True, "last_write": 0.0, "start": time.time(), "n": 0, "last": 0.0, "apps": None}
APP_PID = {}                     # имя шины приложения -> pid (чтобы не спрашивать на каждое событие)


def pid_of(ev):
    try:
        app = ev.source.get_application()
    except Exception:
        return None
    if app is None:
        return None
    key = id(app)
    pid = APP_PID.get(key)
    if pid is None:
        try:
            pid = app.get_process_id()
        except Exception:
            return None
        if len(APP_PID) > 500:
            APP_PID.clear()
        APP_PID[key] = pid
    return pid


def on_event(ev):
    pid = pid_of(ev)
    if pid is None:
        return
    STATE["pids"][str(pid)] = STATE["last"] = time.time()
    STATE["dirty"] = True
    STATE["n"] += 1


def flush():
    now = time.time()
    if STATE["dirty"] or now - STATE["last_write"] >= 2:
        tmp = OUT + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"t": now, "start": STATE["start"], "n": STATE["n"], "last": STATE["last"], "pids": STATE["pids"]}, f)
        os.replace(tmp, OUT)
        STATE["dirty"], STATE["last_write"] = False, now
    return True


TYPES = ("object:", "window:", "focus:", "document:")


def watch_apps(listener):
    """19.12: после перезапуска Claude Desktop служба перестала получать события (пульс шёл, событий — ноль) и
    Claude Hand отдавал устаревшее дерево из памяти. Теперь при смене набора приложений на шине подписка
    переоформляется, а держатели памяти (live.py) не верят файлу, где давно нет ни одного события."""
    try:
        d = Atspi.get_desktop(0)
        apps = tuple(sorted(str(d.get_child_at_index(i).get_process_id()) for i in range(d.get_child_count())
                            if d.get_child_at_index(i) is not None))
    except Exception:
        return True
    if STATE["apps"] is not None and apps != STATE["apps"]:
        for t in TYPES:
            try:
                listener.deregister(t)
            except Exception:
                pass
            listener.register(t)
        APP_PID.clear()
        print("claude-hand-events: набор приложений сменился — подписка заново", file=sys.stderr, flush=True)
    STATE["apps"] = apps
    return True


def main():
    os.makedirs(RUN, exist_ok=True)
    Atspi.init()
    listener = Atspi.EventListener.new(on_event)
    for t in TYPES:
        listener.register(t)
    GLib.timeout_add(50, flush)
    GLib.timeout_add(2000, watch_apps, listener)
    print("claude-hand-events: слушаю", file=sys.stderr, flush=True)
    Atspi.event_main()


if __name__ == "__main__":
    main()
