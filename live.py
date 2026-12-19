"""Live tree: a window's tree is served from cache as long as the application has sent no accessibility events,
and "the window went quiet" is detected from events rather than by re-walking. Events are collected by the
claude-hand-events service (events.py) into $XDG_RUNTIME_DIR/claude-hand/events.json.

GTK, Qt and Gecko (Zen/Firefox) emit events reliably. Chromium/Electron (Claude Desktop, Antigravity) barely do:
for them the cache is not used and everything falls back to walking and polling.
"""
import json
import os
import time

import ax

EV_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "claude-hand", "events.json")
EMITTERS = ("gtk", "gail", "gecko", "qt")
MAX_AGE = 30.0                   # never serve a cached tree older than this, even without events
SILENT = 30.0                    # service saw no events at all for longer: its subscription has probably died
_EV = {"mtime": None, "data": None}
_ROOTS = {}                      # window address -> (root, toolkit, title)
_WALKS = {}                      # (address, params) -> (walk start time, origin, result)
LAST_ACT = {"t": 0.0}            # when the hand last acted (its own events must have time to arrive)


def acted():
    LAST_ACT["t"] = time.time()


def events():
    try:
        m = os.stat(EV_FILE).st_mtime
    except OSError:
        return None
    if m != _EV["mtime"]:
        try:
            _EV["data"] = json.load(open(EV_FILE))
            _EV["mtime"] = m
        except (OSError, ValueError):
            return None
    d = _EV["data"]
    if not d or time.time() - d.get("t", 0) > 5:      # no heartbeat from the service: don't trust it
        return None
    if time.time() - max(d.get("last", 0), d.get("start", 0)) > SILENT:   # heartbeat present, but no events for a long time
        return None
    return d


def emits(toolkit):
    return events() is not None and any(k in (toolkit or "").lower() for k in EMITTERS)


def last_event(pid):
    d = events()
    if d is None:
        return None
    return d["pids"].get(str(pid), 0.0)


def root(c):
    """Root of the window tree; reuses the earlier one if it is still alive and the title is unchanged."""
    hit = _ROOTS.get(c["address"])
    if hit and hit[2] == c.get("title") and hit[0] is not None and ax.alive(hit[0]):
        return hit[0], hit[1]
    r, tk = ax.find_root(c)
    if r is not None:
        _ROOTS[c["address"]] = (r, tk, c.get("title"))
    return r, tk


def walk(c, r, toolkit, origin, **kw):
    """ax.walk with a cache. Returns (lines, nodes, stats); stats["cached"] = True when served from cache."""
    key = (c["address"], tuple(sorted((k, str(v)) for k, v in kw.items())))
    now = time.time()
    hit = _WALKS.get(key)
    if hit and emits(toolkit):
        t0, org, res = hit
        # our own actions must have time to reach the events file (the service writes every 50 ms)
        wait = 0.15 - (now - LAST_ACT["t"])
        if wait > 0:
            time.sleep(wait)
        le = last_event(c["pid"])
        if le is not None and le < t0 and org == tuple(origin) and time.time() - t0 < MAX_AGE:
            lines, nodes, st = res
            if all(ax.alive(n[0]) for n in nodes[:3]):
                return lines, nodes, dict(st, cached=True, ms=0)
    t0 = time.time()
    lines, nodes, st = ax.walk(r, origin, **kw)
    st = dict(st, cached=False)
    if emits(toolkit) and not st.get("cut"):
        _WALKS[key] = (t0, tuple(origin), (lines, nodes, st))
        if len(_WALKS) > 64:
            for k in list(_WALKS)[:16]:
                del _WALKS[k]
    return lines, nodes, st


def quiet_by_events(c, toolkit, since, quiet=0.3, max_wait=3.0, min_wait=0.15):
    """Wait until the window's application has sent no events for `quiet` s. None: events unusable (poll instead)."""
    if not emits(toolkit):
        return None
    while True:
        now = time.time()
        le = last_event(c["pid"])
        if le is None:
            return None
        if now - since >= min_wait and now - max(le, since) >= quiet:
            return True
        if now - since >= max_wait:
            return False
        time.sleep(0.04)
