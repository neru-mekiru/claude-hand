"""Живое дерево (19.12, «как Skydive»): дерево окна из памяти, пока приложение не прислало ни одного события
доступности, и «окно затихло» по событиям, а не повторными обходами. События собирает служба claude-hand-events
(events.py) в $XDG_RUNTIME_DIR/claude-hand/events.json.

События честно шлют GTK, Qt и Gecko (Zen/Firefox). Chromium/Electron (Claude Desktop, Antigravity) — почти нет:
для них память не используется, всё как раньше — обход и опрос.
"""
import json
import os
import time

import ax

EV_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "claude-hand", "events.json")
EMITTERS = ("gtk", "gail", "gecko", "qt")
MAX_AGE = 30.0                   # дольше этого дерево из памяти не отдаётся, даже без событий
SILENT = 30.0                    # служба не видела НИ ОДНОГО события дольше — её подписка, вероятно, отвалилась
_EV = {"mtime": None, "data": None}
_ROOTS = {}                      # адрес окна -> (root, toolkit, заголовок)
_WALKS = {}                      # (адрес, параметры) -> (время начала обхода, origin, результат)
LAST_ACT = {"t": 0.0}            # когда рука в последний раз что-то делала (её же события должны успеть дойти)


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
    if not d or time.time() - d.get("t", 0) > 5:      # служба не пишет пульс — ей не верим
        return None
    if time.time() - max(d.get("last", 0), d.get("start", 0)) > SILENT:   # пульс есть, а событий давно нет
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
    """Корень дерева окна; найденный раньше — если ещё жив и заголовок тот же."""
    hit = _ROOTS.get(c["address"])
    if hit and hit[2] == c.get("title") and hit[0] is not None and ax.alive(hit[0]):
        return hit[0], hit[1]
    r, tk = ax.find_root(c)
    if r is not None:
        _ROOTS[c["address"]] = (r, tk, c.get("title"))
    return r, tk


def walk(c, r, toolkit, origin, **kw):
    """ax.walk с памятью. Возвращает (lines, nodes, stats); stats["cached"] = True, если из памяти."""
    key = (c["address"], tuple(sorted((k, str(v)) for k, v in kw.items())))
    now = time.time()
    hit = _WALKS.get(key)
    if hit and emits(toolkit):
        t0, org, res = hit
        # свои действия должны успеть отразиться в файле событий (служба пишет раз в 50 мс)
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
    """Ждать, пока приложение окна перестанет слать события quiet с. None — по событиям нельзя (опрашивать)."""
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
