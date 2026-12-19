#!/usr/bin/env python3
"""claude-hand-events: listens to accessibility (AT-SPI) events from all applications and records when each
process last changed something. From this file Claude Hand knows whether a window's tree can be served from
cache (no events means the window is unchanged) and when a window has gone quiet after an action, without
re-walking the tree.

File: $XDG_RUNTIME_DIR/claude-hand/events.json = {"t": now, "start": start time, "pids": {pid: time of last event}}.
Written at most 20 times per second, plus every 2 s as a heartbeat (readers use "t" to see the service is alive).
GTK, Qt and Gecko (Zen, Firefox) emit events; Chromium/Electron barely do, so Claude Hand still polls those.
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
APP_PID = {}                     # application bus name -> pid (so we don't ask on every event)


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
    """After Claude Desktop restarted, the service stopped receiving events (heartbeat kept going, zero events)
    and Claude Hand served a stale cached tree. Now the subscription is renewed whenever the set of applications
    on the bus changes, and cache users (live.py) distrust a file that has seen no events for a long time."""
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
        print("claude-hand-events: application set changed, resubscribing", file=sys.stderr, flush=True)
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
    print("claude-hand-events: listening", file=sys.stderr, flush=True)
    Atspi.event_main()


if __name__ == "__main__":
    main()
