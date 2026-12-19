#!/usr/bin/env python3
"""MCP server "claude-hand" (Claude Hand, formerly hand): computer use with its own cursor for any agent (Claude Code, Antigravity, …).

Screenshots via grim; clicks, scrolling, keys and text via the Hyprland plugin akari-hand (hand/main.cpp), the same
one Akari uses: events go straight to the window under the point, the user's real cursor does not move and their
window keeps focus. Agent and user work side by side on one screen.

Coordinates are pixels of the last screenshot: the server remembers which monitor was captured and at what scale.
No dependencies: JSON-RPC 2.0 over stdin/stdout, one message per line.
"""
import base64
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core"))
from akari import hands  # noqa: E402  — plugin load/rebuild and the Hyprland socket
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ax  # noqa: E402  — accessibility tree (AT-SPI)
import live  # noqa: E402  — event-driven tree cache (claude-hand-events)

VIEW_W = 1280
OUT = sys.stdout               # protocol output only; print() from Akari modules goes to stderr
sys.stdout = sys.stderr
STATE = {"mon": None}          # last captured monitor: name, x, y, w, h, k (screenshot pixels -> screen)


SERVER_ICONS = [{"src": "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTQiIGZpbGw9IiMyNjI0MjAiLz48ZyBmaWxsPSJub25lIiBzdHJva2U9IiNlOGEwNGMiIHN0cm9rZS13aWR0aD0iNC41IiBzdHJva2UtbGluZWNhcD0icm91bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiPjxwYXRoIGQ9Ik0yMiAzNFYxNmEzIDMgMCAwIDEgNiAwdjE0TTI4IDMwVjEyYTMgMyAwIDAgMSA2IDB2MThNMzQgMzBWMTRhMyAzIDAgMCAxIDYgMHYxOE00MCAzMlYyMmEzIDMgMCAwIDEgNiAwdjE4YzAgOS02IDE0LTE0IDE0LTcgMC0xMS0zLTE0LThsLTYtMTBhMyAzIDAgMCAxIDUtM2w0IDUiLz48L2c+PC9zdmc+Cg==", "mimeType": "image/svg+xml", "sizes": ["any"]}]

def monitors():
    out = []
    for m in hands._hypr("monitors") or []:
        sc = m.get("scale") or 1
        w, h = m["width"] / sc, m["height"] / sc
        if m.get("transform", 0) % 2:
            w, h = h, w
        out.append({"name": m["name"], "x": m["x"], "y": m["y"], "w": w, "h": h, "focused": m.get("focused")})
    return out


def pick(name=None):
    ms = monitors()
    if name:
        for m in ms:
            if m["name"] == name:
                return m
        raise ValueError(f"no monitor {name}; available: {', '.join(m['name'] for m in ms)}")
    return next((m for m in ms if m["focused"]), ms[0])


def to_screen(x, y):
    m = STATE["mon"]
    if not m:
        raise ValueError("take a screenshot first: coordinates refer to the last screenshot")
    return int(round(m["x"] + float(x) * m["k"])), int(round(m["y"] + float(y) * m["k"]))


def to_view(X, Y):
    m = STATE["mon"]
    return int(round((X - m["x"]) / m["k"])), int(round((Y - m["y"]) / m["k"]))


# ---------------- visible agent cursor (AgentCursors in the Akari UI) ----------------
AKARI_SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "akari", "ui.sock")
WHO = {"who": "agent", "label": "Agent", "at": None, "say": None}


def intent(text=None):
    """What the agent is doing right now, as words for the cursor label ("open KIRI", "message to Fable"). Cursor
    labels are in English. None goes back to the default verbs (click, typing…)."""
    WHO["say"] = text[:40] if text else None


def set_client(info):
    """Who is acting. Swarm: each agent gets its own arrow. `who` is unique per instance (HAND_ID; for the MCP server,
    the parent pid, i.e. the session), the family sets the colour (claude: orange, gemini/antigravity: blue),
    and the label is HAND_LABEL or the family name ("Gemini", "Claude")."""
    name = str((info or {}).get("name") or "agent")
    low = name.lower()
    fam = "Claude" if "claude" in low else "Gemini" if ("antigravity" in low or "gemini" in low) else name[:24]
    label = os.environ.get("HAND_LABEL") or fam
    inst = os.environ.get("HAND_ID") or (str(os.getppid()) if not os.environ.get("HAND_WHO") else "")
    WHO.update(who=(fam.lower() + ("-" + inst if inst else "")), label=label)


def window_lock(c, timeout=90):
    """Per-window lock for the duration of a compound action (click into field → type → Enter), so two agents of the
    swarm never write into the same window at once. Blocks up to `timeout` s, then raises."""
    import contextlib
    import fcntl

    name = str(c.get("address", "x")).replace("0x", "")

    @contextlib.contextmanager
    def _lk():
        if _HELD.get(name):                     # already held by this process (send → type_): don't wait on ourselves
            _HELD[name] += 1
            try:
                yield
            finally:
                _HELD[name] -= 1
            return
        d = os.path.expanduser("~/.local/state/hand")
        os.makedirs(d, exist_ok=True)
        fh = open(os.path.join(d, "lock-" + name), "w")
        t0 = time.time()
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() - t0 > timeout:
                    fh.close()
                    raise RuntimeError("window held by another agent for more than %d s" % timeout)
                time.sleep(0.3)
        _HELD[name] = 1
        try:
            yield
        finally:
            _HELD[name] = 0
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    return _lk()


_HELD = {}

# Windows that lose their input field when the second hand's keyboard focus briefly moves to another window
# (Claude Desktop receives only the first letters while another agent types; Antigravity receives everything).
# Typing into such a window takes the swarm keyboard exclusively; other windows are typed into in parallel (shared lock).
FRAGILE = ("com.anthropic.claude", "claude")


_KB = {"depth": 0}


def kb_lock(exclusive, timeout=120):
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def _lk():
        if _KB["depth"]:                        # already held (typing → re-click): don't wait on ourselves
            _KB["depth"] += 1
            try:
                yield
            finally:
                _KB["depth"] -= 1
            return
        d = os.path.expanduser("~/.local/state/hand")
        os.makedirs(d, exist_ok=True)
        fh = open(os.path.join(d, "keyboard.rw"), "w")
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        t0, shown = time.time(), False
        while True:
            try:
                fcntl.flock(fh, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not shown:
                    intent_prev = WHO.get("say")
                    WHO["say"] = "waiting for keyboard"
                    ghost("wait")
                    WHO["say"] = intent_prev
                    shown = True
                if time.time() - t0 > timeout:
                    fh.close()
                    raise RuntimeError("swarm keyboard busy for more than %d s" % timeout)
                time.sleep(0.2)
        _KB["depth"] = 1
        try:
            yield
        finally:
            _KB["depth"] = 0
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    return _lk()


def input_lock(timeout=180):
    """The second hand has one keyboard for the whole swarm, and a click into a field also moves its focus, so a
    compound action (click → type → Enter) holds the shared lock throughout. Agents can read and think in parallel."""
    return window_lock({"address": "keyboard"}, timeout=timeout)


_AK = {"sock": None}
if os.environ.get("HAND_WHO"):                  # CLI wrappers (crew, hand-do…): cursor label as for an MCP client
    set_client({"name": os.environ["HAND_WHO"]})


def akari_send(ev):
    """One persistent connection to the Akari core. It must not be closed right after writing: the core sends its
    state on connect, and a write to a closed socket resets the connection, losing our command. Everything the
    core sends is read and discarded in the background (otherwise its buffer would keep growing)."""
    import socket
    import threading
    line = (json.dumps(ev, ensure_ascii=False) + "\n").encode()
    for _ in range(2):
        s = _AK["sock"]
        if s is None:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(1)
                s.connect(AKARI_SOCK)
                s.settimeout(None)
            except OSError:
                return False
            _AK["sock"] = s

            def drain(sock=s):
                try:
                    while sock.recv(65536):
                        pass
                except OSError:
                    pass
                if _AK["sock"] is sock:
                    _AK["sock"] = None
            threading.Thread(target=drain, daemon=True).start()
        try:
            s.sendall(line)
            return True
        except OSError:
            _AK["sock"] = None
    return False


TRACE = os.path.expanduser("~/.local/state/crew/cursor.log")


def _trace(ev, ok):
    """Cursor log: one line per shown (or undelivered) action, to check that every action was visible."""
    try:
        import inspect
        who = next((f"{os.path.basename(f.filename)}:{f.function}" for f in inspect.stack()[2:6]
                    if os.path.basename(f.filename) not in ("mcp_hand.py",)), "?")
        with open(TRACE, "a") as fh:
            fh.write(json.dumps({"t": round(time.time(), 2), "act": ev.get("act"), "x": ev.get("x"), "y": ev.get("y"),
                                 "ok": ok, "pid": os.getpid(), "from": who}, ensure_ascii=False) + "\n")
    except Exception:
        pass


# Action speed (like Skydive: Deliberate / Balanced / Fast): how long the cursor flies and how long we pause after.
# The cursor is always visible; only the pace changes. Default: ~/.config/hand/speed or HAND_SPEED; batch speed=… per call.
SPEEDS = {  # flight: min(cap, base + distance/div); pause after arrival; first appearance
    "deliberate": (0.60, 0.20, 4000, 0.12, 0.32),
    "balanced": (0.32, 0.10, 6000, 0.05, 0.20),
    "fast": (0.14, 0.04, 12000, 0.015, 0.10),
}
SPEED_FILE = os.path.expanduser("~/.config/hand/speed")


def speed():
    v = STATE.get("speed") or os.environ.get("HAND_SPEED")
    if not v:
        try:
            v = open(SPEED_FILE).read().strip()
        except OSError:
            v = "balanced"
    return v if v in SPEEDS else "balanced"



# ---------------- stop (Super+Esc → claude-hand-stop): as in Skydive, the user always wins ----------------
STOP_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "claude-hand", "stop")
STOP_HOLD = 20.0                 # for how many seconds after a stop new actions are rejected too
CALL = {"t": time.time()}        # start of the current tool call (for CLI wrappers: process start)


class Stopped(Exception):
    pass


def check_stop():
    try:
        ts = float(open(STOP_FILE).read().strip())
    except (OSError, ValueError):
        return
    if ts > CALL["t"] or time.time() - ts < STOP_HOLD:
        raise Stopped("the user pressed stop (Super+Esc): actions halted. Do not continue on your own; "
                      "ask the user what to do next")

def ghost(act, X=None, Y=None, rect=None, text=None, items=None):
    """Show the agent cursor and wait for it to arrive (as in Akari: movement and click coincide). Without the
    Akari core running, nothing is drawn."""
    if act not in ("read", "look", "probe"):
        check_stop()
    cap, base, div, after, appear = SPEEDS[speed()]
    dur = 0.0
    first = X is not None and WHO["at"] is None
    if X is not None:
        if WHO["at"] is not None:
            d = ((X - WHO["at"][0]) ** 2 + (Y - WHO["at"][1]) ** 2) ** 0.5
            dur = 0.0 if d < 2 else min(cap, base + d / div)
        WHO["at"] = (X, Y)
    ev = {"cmd": "agent_cursor", "who": WHO["who"], "label": WHO["label"], "act": act, "dur": int(dur * 1000)}
    if WHO.get("say"):
        ev["say"] = WHO["say"]
    if X is not None:
        ev.update(x=X, y=Y)
    if text:                                    # text being typed: left behind by the cursor caret
        ev["text"] = text.replace("\n", " ⏎ ")[:120]
    if rect:                                    # target: captured area / window being read / element (screen coords)
        ev.update(rx=int(rect[0]), ry=int(rect[1]), rw=int(rect[2]), rh=int(rect[3]))
    if items:                                   # read: elements that were read, each gets its own highlight wave
        ev["items"] = [[int(v) for v in r[:4]] + list(r[4:5]) for r in items[:SCAN_MAX]]
    ok = akari_send(ev)
    _trace(ev, ok)
    if not ok:
        return
    # first appearance: the cursor fades in at the target (~0.3 s), otherwise the click would happen before it is visible
    time.sleep(appear if first else dur + (after if X is not None else 0))


def press(a, rect, act="press"):
    """Press an element via the application's action while SHOWING the agent cursor at the target (rect in screen
    coords). All GUI steps of scripts (crew, replywatch) go through this, not bare ax.do_click_action, or the
    clicks would be invisible."""
    if rect:
        ghost(act, int(rect[0] + rect[2] / 2), int(rect[1] + rect[3] / 2), rect=rect)
    live.acted()
    return ax.do_click_action(a)


def key_last(combo):
    ghost("key")
    return hand("key @last " + combo)


def hand(cmd):
    if not hands.hand_ready():
        raise RuntimeError("akari-hand plugin is not loaded and failed to build (see ~/Projects/akari/hand)")
    if not cmd.startswith("where "):
        check_stop()
    live.acted()
    return hands._hand(cmd)


# ---------------- tools ----------------
def t_screenshot(a):
    m = pick(a.get("monitor"))
    k = m["w"] / VIEW_W
    m["k"] = k
    STATE["mon"] = m
    img = subprocess.run(["grim", "-o", m["name"], "-s", f"{1 / k:.4f}", "-t", "jpeg", "-q", "75", "-"],
                         capture_output=True, timeout=10, check=True).stdout
    ghost("look", rect=(m["x"], m["y"], m["w"], m["h"]))      # after the capture, so the highlight is not in the image
    others = ", ".join(x["name"] for x in monitors() if x["name"] != m["name"])
    note = (f"Monitor {m['name']}, screenshot {VIEW_W}×{round(m['h'] / k)}; tool coordinates are pixels of this screenshot."
            + (f" Other monitors: {others} (screenshot monitor=…)." if others else ""))
    return [{"type": "image", "data": base64.b64encode(img).decode(), "mimeType": "image/jpeg"},
            {"type": "text", "text": note}]


def t_zoom(a):
    X1, Y1 = to_screen(a["x1"], a["y1"])
    X2, Y2 = to_screen(a["x2"], a["y2"])
    img = subprocess.run(["grim", "-g", f"{min(X1, X2)},{min(Y1, Y2)} {abs(X2 - X1)}x{abs(Y2 - Y1)}", "-t", "png", "-"],
                         capture_output=True, timeout=10, check=True).stdout
    ghost("look", rect=(min(X1, X2), min(Y1, Y2), abs(X2 - X1), abs(Y2 - Y1)))
    return [{"type": "image", "data": base64.b64encode(img).decode(), "mimeType": "image/png"},
            {"type": "text", "text": "Region at full resolution; click coordinates are still pixels of the screenshot."}]


def t_windows(a):
    m = STATE["mon"] or pick()
    if not STATE["mon"]:
        m["k"] = m["w"] / VIEW_W
        STATE["mon"] = m
    ws = {x["activeWorkspace"]["id"] for x in hands._hypr("monitors") or []}
    rows = []
    for c in hands._hypr("clients") or []:
        if not c.get("mapped") or c["workspace"].get("id") not in ws:
            continue
        x, y = to_view(*c["at"])
        rows.append(f"{c['class']} — \"{c['title'][:70]}\": x={x} y={y} w={round(c['size'][0] / m['k'])} "
                    f"h={round(c['size'][1] / m['k'])}")
    return [{"type": "text", "text": "\n".join(rows) or "no windows"}]


def t_click(a):
    X, Y = to_screen(a["x"], a["y"])
    n = max(1, min(3, int(a.get("count", 1))))
    ghost("right" if a.get("button") == "right" else "double" if n > 1 else "click", X, Y)
    r = hand(f"click {X} {Y} {a.get('button', 'left')} {max(1, min(3, int(a.get('count', 1))))}")
    return [{"type": "text", "text": r}]


def t_drag(a):
    X1, Y1 = to_screen(a["x1"], a["y1"])
    X2, Y2 = to_screen(a["x2"], a["y2"])
    ghost("move", X1, Y1)
    ghost("drag", X2, Y2)
    return [{"type": "text", "text": hand(f"drag {X1} {Y1} {X2} {Y2} {a.get('button', 'left')} 24")}]


def t_scroll(a):
    X, Y = to_screen(a["x"], a["y"])
    dy = max(-30, min(30, int(a.get("dy", 0))))
    dx = max(-30, min(30, int(a.get("dx", 0))))
    ghost("scroll", X, Y)
    return [{"type": "text", "text": hand(f"scroll {X} {Y} {dx} {dy}")}]


def _addr(a):
    return "@focus " if a.get("to") == "focus" else "@last "


def t_key(a):
    combo = a["combo"].strip()
    low = combo.lower().replace(" ", "")
    if any(s in low.split("+") for s in ("super", "win", "meta", "logo", "cmd")):
        raise ValueError("Super combinations are Hyprland hotkeys and cannot be sent to a window")
    out = ""
    ghost("key")
    for _ in range(max(1, min(50, int(a.get("repeat", 1))))):
        out = hand("key " + _addr(a) + combo)
    return [{"type": "text", "text": out}]


def t_type(a):
    text = a["text"]
    ghost("type", text="•" * min(len(text), 24) if a.get("_mask") else text)
    if "\n" in text:
        # Enter in the middle of the text would send the message, so lines are typed one by one with Shift+Enter
        parts = text.split("\n")
        for i, p in enumerate(parts):
            if p:
                hand("type " + _addr(a) + p)
            if i < len(parts) - 1:
                hand("key " + _addr(a) + ("shift+Return" if a.get("newline", "shift") == "shift" else "Return"))
        return [{"type": "text", "text": "ok"}]
    return [{"type": "text", "text": hand("type " + _addr(a) + text)}]


def t_where(a):
    X, Y = to_screen(a["x"], a["y"])
    ghost("probe", X, Y)
    return [{"type": "text", "text": hand(f"where {X} {Y}")}]


# ---------------- accessibility tree: buttons and fields without a screenshot ----------------
REFS = {"n": 0, "map": {}}     # "e12" -> {"a": Accessible, "addr": window, "rect": (X, Y, w, h) screen coords}


def _ensure_mon():
    if not STATE["mon"]:
        m = pick()
        m["k"] = m["w"] / VIEW_W
        STATE["mon"] = m
    return STATE["mon"]


def _shown(c):
    """Window is on a visible workspace. The Hyprland client `visible` field is wrong for hidden special workspaces."""
    names = set()
    for m in hands._hypr("monitors") or []:
        names.add((m.get("activeWorkspace") or {}).get("name"))
        names.add((m.get("specialWorkspace") or {}).get("name") or None)
    return c["workspace"].get("name") in names and not c.get("hidden")


def _clients():
    return [c for c in hands._hypr("clients") or [] if c.get("mapped")]


def _pick_client(a):
    clients = _clients()
    if a.get("x") is not None and a.get("y") is not None:
        X, Y = to_screen(a["x"], a["y"])
        hit = [c for c in clients if _shown(c) and c["at"][0] <= X < c["at"][0] + c["size"][0]
               and c["at"][1] <= Y < c["at"][1] + c["size"][1]]
        if not hit:
            raise ValueError("no window at this point")
        return min(hit, key=lambda c: c.get("focusHistoryID", 99))
    q = (a.get("window") or "").strip().lower()
    if not q or q == "focus":
        act = hands._hypr("activewindow") or {}
        c = next((c for c in clients if c["address"] == act.get("address")), None)
        if not c:
            raise ValueError("no focused window; pass window")
        return c
    hit = [c for c in clients if q in c["class"].lower() or q in c["title"].lower()]
    if not hit:
        raise ValueError("no window \"%s\"; available: %s" % (q, "; ".join(f"{c['class']} \"{c['title'][:40]}\"" for c in clients)))
    hit.sort(key=lambda c: (not _shown(c), c.get("focusHistoryID", 99)))
    return hit[0]


def _client_by_addr(addr):
    return next((c for c in hands._hypr("clients") or [] if c["address"] == addr), None)


def _origin(c):
    return (c["at"][0], c["at"][1], c["size"][0], c["size"][1])


def _mon_for(c):
    """Tree coordinates are in the frame of the window's monitor: if the last screenshot was of another monitor, the frame switches."""
    m = _ensure_mon()
    name = next((x["name"] for x in hands._hypr("monitors") or [] if x.get("id") == c.get("monitor")), None)
    if name and name != m["name"]:
        m = pick(name)
        m["k"] = m["w"] / VIEW_W
        STATE["mon"] = m
        return m, f" Coordinate frame switched to monitor {name} (as after screenshot monitor={name})."
    return m, ""


SCAN_MAX = 160                                  # scan highlight spots per ax_tree call
_KINDS = (                                       # element kind for the scan highlight wave
    ("field", {"entry", "password text", "combo box", "spin button", "editbar", "text"}),
    ("check", {"check box", "radio button", "switch", "toggle button", "toggle", "check menu item", "radio menu item"}),
    ("button", {"push button", "button", "link", "menu item", "split button", "push button menu", "menu"}),
    ("list", {"list item", "tree item", "page tab", "table cell", "slider", "scroll bar"}),
)


def _kind(role, states):
    if "editable" in (states or ()):
        return "field"
    for k, roles in _KINDS:
        if role in roles and k != "field":
            return k
    if role in ("entry", "password text", "combo box", "spin button", "editbar"):
        return "field"
    return "text"


def t_ax_tree(a):
    c = _pick_client(a)
    m, mnote = _mon_for(c)
    just = ax.ensure_on()
    root, toolkit = live.root(c)
    head = f"{c['class']} \"{c['title'][:60]}\""
    if root is None:
        ghost("read", rect=_origin(c))
        tip = (" Electron/Chromium do not expose a tree without the --force-renderer-accessibility flag." if toolkit == "Chromium" or
               c["class"].lower() in ("claude", "antigravity", "code", "discord", "obsidian") else "")
        if just:
            tip += " Accessibility was just turned on: applications started before that may not appear until restarted."
        return [{"type": "text", "text": f"{head}: no accessibility tree.{tip} Take a screenshot."}]
    lines, nodes, st = live.walk(c, root, toolkit, _origin(c), interactive=not a.get("all"), query=a.get("query"),
                               max_lines=max(20, min(600, int(a.get("max_lines", 200)))),
                               max_depth=max(1, min(60, int(a.get("depth", 40)))), want_acts=bool(a.get("all")))
    ox, oy, ow, oh = _origin(c)
    seen, items = set(), []                       # what was read: one highlight spot per element, top to bottom
    for _d, _i, role, _n, _t, _v, states, _a, rect in lines:
        x, y, w, h = (int(v) for v in rect)
        if w >= 4 and h >= 4 and w * h < ow * oh * 0.5 and (x, y, w, h) not in seen:
            seen.add((x, y, w, h))
            items.append((x, y, w, h, _kind(role, states)))
    # at most SCAN_MAX spots: fields, buttons, toggles and rows first, text fills the remaining slots
    # (taking just the first ones from the top left input fields and buttons at the bottom of the window unlit)
    rank = {"field": 0, "button": 0, "check": 0, "list": 1, "text": 2}
    items = sorted(items, key=lambda r: (rank.get(r[4], 2), r[1], r[0]))[:SCAN_MAX]
    items.sort(key=lambda r: (r[1], r[0]))
    ghost("read", rect=(ox, oy, ow, oh), items=items)
    out = []
    for depth, idx, role, name, text, val, states, acts, rect in lines:
        REFS["n"] += 1
        ref = f"e{REFS['n']}"
        REFS["map"][ref] = {"a": nodes[idx][0], "addr": c["address"], "rect": rect, "k": nodes[idx][4]}
        x, y = to_view(rect[0] + rect[2] / 2, rect[1] + rect[3] / 2)
        s = f"{'  ' * min(depth, 12)}[{ref}] {role}"
        if name:
            s += f" «{name[:80]}»"
        if text and text != name:
            s += f" = «{text}»"
        if val:
            s += f" = {val}"
        s += f" @{x},{y} {round(rect[2] / m['k'])}×{round(rect[3] / m['k'])}"
        if states:
            s += " " + " ".join(states)
        if acts and a.get("all"):
            s += " {" + ", ".join(acts[:4]) + "}"
        out.append(s)
    if len(REFS["map"]) > 6000:                      # drop old refs
        for k in list(REFS["map"])[:len(REFS["map"]) - 4000]:
            del REFS["map"][k]
    note = (f"{head} [{toolkit}]: {len(out)} elements, " +
            ("from cache (no events in the window), 0 ms." if st.get("cached") else f"walked {st['visited']} nodes in {st['ms']} ms."))
    if st["cut"]:
        note += f" {st['cut']}; narrow it down with query or depth."
    if not out or (st["interactive"] == 0 and not a.get("query")):
        note += " No interactive elements visible: this application's tree is empty (happens with Electron/Chromium " \
                "and custom-drawn widgets); take a screenshot."
    note += mnote + " @x,y is the centre in screenshot pixels. Act with: ax_act ref=…"
    return [{"type": "text", "text": note + "\n" + "\n".join(out)}]


def _ref(a):
    r = REFS["map"].get(str(a.get("ref", "")).strip().lstrip("[").rstrip("]"))
    if not r:
        raise ValueError("no such ref; run ax_tree first (refs live until later walks replace them)")
    if not ax.alive(r["a"]):
        raise ValueError("element is gone from the window; refresh ax_tree")
    c = _client_by_addr(r["addr"])
    if not c:
        raise ValueError("window is closed")
    return r, c


def _mouse_click(r, c):
    if not _shown(c):
        raise ValueError("accessibility action failed and the window is not on a visible workspace, so the second cursor cannot click it")
    pt = ax.fresh_rect(r["a"], _origin(c), r.get("k", 1.0)) or (r["rect"][0] + r["rect"][2] / 2, r["rect"][1] + r["rect"][3] / 2)
    X, Y = int(round(pt[0])), int(round(pt[1]))
    # a mouse click hits whatever is under the point: make sure it is this window and not one covering it
    under = hand(f"where {X} {Y}")
    if not under.startswith("window ") or c["class"] not in under:
        raise ValueError(f"element is covered or outside the window (under the point: {under[:80]}); cannot click it with the mouse")
    ghost("click", X, Y)
    return hand(f"click {X} {Y} left 1"), (X, Y)


# ---------------- pause before irreversible actions (as in Skydive): send, delete, pay ----------------
# The Russian alternatives match button labels of Russian-localised apps; keep them.
import re as _re
IRREVERSIBLE = _re.compile(r"^(send|send message|send now|submit|post|publish|delete|delete forever|delete permanently|"
                           r"empty trash|pay|pay now|buy|buy now|place order|confirm|confirm payment|transfer|"
                           r"отправить|отправить сообщение|опубликовать|удалить|удалить навсегда|очистить корзину|"
                           r"оплатить|купить|заказать|оформить заказ|подтвердить|перевести)\b", _re.I)
AGENT_WINDOWS = ("com.anthropic.claude", "claude", "antigravity")      # messages between swarm agents: no pause
REVIEW_FILE = os.path.expanduser("~/.config/hand/review")


def review_secs():
    try:
        return max(0.0, min(15.0, float(open(REVIEW_FILE).read().strip())))
    except (OSError, ValueError):
        return 3.0


def review(what, X=None, Y=None, rect=None):
    """Before an irreversible action: a visible countdown on the cursor label; Super+Esc during it cancels."""
    secs = review_secs()
    if secs <= 0:
        return
    prev = WHO.get("say")
    try:
        end = time.time() + secs
        shown = None
        while True:
            left = end - time.time()
            if left <= 0:
                break
            n = int(left) + 1
            if n != shown:
                WHO["say"] = f"{what[:16]} in {n}… Super+Esc stops"
                ghost("press", X, Y, rect=rect) if X is not None else ghost("key")
                shown = n
            check_stop()
            time.sleep(0.1)
        check_stop()
    finally:
        WHO["say"] = prev


def _el_name(el):
    try:
        return ax._norm(el.get_name()) or ""
    except Exception:  # noqa: BLE001
        return ""


def t_ax_act(a):
    r, c = _ref(a)
    live.acted()
    act = (a.get("action") or "click").strip()
    el = r["a"]
    pt = ax.fresh_rect(el, _origin(c), r.get("k", 1.0))
    box = ax.fresh_box(el, _origin(c), r.get("k", 1.0)) or r["rect"]

    def show(act, text=None):
        if pt:
            ghost(act, int(pt[0]), int(pt[1]), rect=box, text=text)
    if act in ("click", "press", "activate") and IRREVERSIBLE.match(_el_name(el)) and \
            str(c.get("class", "")).lower() not in AGENT_WINDOWS:
        review(_el_name(el), int(pt[0]) if pt else None, int(pt[1]) if pt else None, rect=box)
    if act == "click":
        if a.get("via") != "mouse" and ax.has_click_action(el):
            show("press")
            done = ax.do_click_action(el)
            if done:
                return [{"type": "text", "text": f"ok — application action \"{done}\" (no mouse)"}]
        res, (X, Y) = _mouse_click(r, c)
        x, y = to_view(X, Y)
        return [{"type": "text", "text": f"ok — second-cursor click at @{x},{y}: {res}"}]
    if act == "focus":
        show("focus")
        if ax.grab_focus(el):
            return [{"type": "text", "text": "ok — element focused inside the window"}]
        raise RuntimeError("application refused focus; try action=click")
    if act in ("set", "append"):
        text = a.get("text")
        if text is None:
            raise ValueError("text is required")
        if a.get("via") != "mouse":
            secret = ax.is_secret(el)
            show("fill", "•" * min(len(text), 24) if secret else text)
            if ax.set_text(el, text, append=(act == "append")):
                return [{"type": "text", "text": "ok — text written via accessibility (verified by reading back)"}]
        # the field does not accept EditableText: click into it and type with the second cursor's keyboard
        _mouse_click(r, c)
        if act == "set":
            hand("key @last ctrl+a")
        t_type({"text": text, "to": "last", "_mask": ax.is_secret(el)})
        return [{"type": "text", "text": "ok — field does not accept text directly: clicked into it and typed"}]
    show("press")
    return [{"type": "text", "text": f"ok — \"{ax.do_named_action(el, act)}\""}]


XY = {"x": {"type": "number"}, "y": {"type": "number"}}
TO = {"type": "string", "enum": ["last", "focus"],
      "description": "last (default): the window of this agent's last click; focus: the window that currently has the user's focus"}

def t_ax_do(a):
    """Find an element by name/role and act on it right away, without a separate ax_tree."""
    c = _pick_client(a)
    ax.ensure_on()
    root, _tk = live.root(c)
    if root is None:
        raise ValueError("window has no accessibility tree")
    q = a["query"].strip()
    lines, nodes, _st = live.walk(c, root, _tk, _origin(c), interactive=not a.get("all"), query=q, max_lines=400,
                                  max_nodes=25000, time_limit=15)
    role = (a.get("role") or "").lower()
    exact = [l for l in lines if (l[3] == q or l[3].startswith(q + ",")) and (not role or l[2] == role)]
    hits = exact or [l for l in lines if not role or l[2] == role]
    if not hits:
        raise ValueError(f"no element \"{q}\"" + (f" with role {role}" if role else ""))
    nth = int(a.get("nth", 0))
    if nth >= len(hits):
        raise ValueError(f"found {len(hits)}: " + "; ".join(f"{l[2]} \"{l[3][:40]}\"" for l in hits[:10]))
    d, i, r, name, text, val, sts, acts, rect = hits[nth]
    REFS["n"] += 1
    ref = f"d{REFS['n']}"
    REFS["map"][ref] = {"a": nodes[i][0], "addr": c["address"], "rect": rect, "k": nodes[i][4]}
    res = t_ax_act({"ref": ref, "action": a.get("action", "click"), "text": a.get("text"), "via": a.get("via")})
    more = f" ({len(hits) - 1} more similar, see nth)" if len(hits) > 1 else ""
    return [{"type": "text", "text": f"{r} \"{name[:60]}\"{more}: " + res[0]["text"]}]


def t_wait(a):
    """Wait for an event in a window (accessibility tree) or for a file, without screenshots."""
    import watch
    timeout = max(5, min(570, float(a.get("timeout", 300))))
    quiet = max(1, float(a.get("quiet", 6)))
    if a.get("path"):
        ok, msg = watch.wait_path(a["path"], quiet=quiet, timeout=timeout)
        return [{"type": "text", "text": ("ok — " if ok else "") + msg}]
    c0 = _pick_client(a)
    addr = c0["address"]
    ax.ensure_on()

    def get():
        return _client_by_addr(addr) or c0

    def start(c):
        ghost("read", rect=_origin(c))
    ok, msg = watch.wait_window(get, _origin, until=a.get("until", "reply"), query=a.get("query"),
                                quiet=quiet, timeout=timeout, on_start=start)
    head = f"{c0['class']} \"{c0['title'][:50]}\": "
    return [{"type": "text", "text": head + ("ok\n" if ok else "") + msg}]


def _hand_fns(c):
    """Hand functions for send.py: a click that checks this window is under the point; keys and typing go to that click's window."""
    at = {"pt": None}                        # typing and keys go to the window at our own click point (@X,Y), not "last click":
                                             # @last is shared by all agents of the swarm
    def tgt():
        return "@%d,%d " % at["pt"] if at["pt"] else "@last "

    def click(X, Y):
        if not _shown(c):
            raise ValueError("window is not on a visible workspace; cannot click into the field")
        under = hand(f"where {X} {Y}")
        if not under.startswith("window ") or c["class"] not in under:
            raise ValueError(f"field is covered (under the point: {under[:80]})")
        ghost("click", X, Y)
        at["pt"] = (X, Y)
        with kb_lock(str(c.get("class", "")).lower() in FRAGILE):
            return hand(f"click {X} {Y} left 1")

    def key(combo):
        ghost("key")
        return hand("key " + tgt() + combo)

    def type_(text, check=None):
        """Visible typing, letter by letter (~30 chars/s; HAND_TYPE=words types word by word). The text shows up in
        the field itself. Swarm: agents type independently. For each letter the second hand's keyboard is given to
        the window at our click point; but Claude Desktop loses field focus if someone clicked in another window
        after our click, and letters get lost (Antigravity does not). So check() returns the field's current text
        without spaces: every ~8 letters we verify they arrived; if not, click our field again (visibly) and resume
        from where letters were lost."""
        import re as _re
        mode = os.environ.get("HAND_TYPE", "chars")
        units = list(text) if mode == "chars" else (_re.findall(r"\S+\s*|\s+", text) or [text])
        rate = 30.0 if mode == "chars" else 6.0
        dt = min(1.0 / rate, 12.0 / max(1, len(units)))
        group = 1 if dt >= 0.025 else int(0.025 / dt) + 1      # at most ~40 calls per second
        flat = lambda u: _re.sub(r"\s+", "", u)
        with kb_lock(str(c.get("class", "")).lower() in FRAGILE):
            return _typing(units, group, dt, flat, check)

    def _typing(units, group, dt, flat, check):
        base = check() if check else ""
        good, k, out, last_ghost, fixes, since = 0, 0, "", 0.0, 0, 0
        while k < len(units):
            check_stop()
            piece = "".join(units[k:k + group])
            out = hand("type " + tgt() + piece)
            if isinstance(out, str) and out.startswith("error"):
                return out
            k += group
            since += group
            if time.time() - last_ghost > 1.0:
                ghost("type")
                last_ghost = time.time()
            time.sleep(dt * group)
            if check and (since >= 8 or k >= len(units)):
                since = 0
                want = len(flat("".join(units[:k])))
                landed = len(check()) - len(base)
                for pause in (0.25, 0.5, 1.0):                     # the accessibility tree lags: check again
                    if landed >= want:
                        break
                    time.sleep(pause)
                    landed = len(check()) - len(base)
                if os.environ.get("HAND_DEBUG"):
                    open("/tmp/hand-type.log", "a").write(f"{WHO['who']} k={k} want={want} landed={landed} fixes={fixes}\n")
                if landed >= want:
                    good = k
                    continue
                if fixes >= 4 or not at["pt"]:
                    return "error: letters are not reaching the field (focus keeps moving away)"
                fixes += 1
                n, j = 0, 0                                   # first chunk that did not arrive
                while j < k and n < landed:                   # don't skip spaces after the last letter that arrived
                    n += len(flat(units[j]))
                    j += 1
                click(*at["pt"])                              # give focus back to the field with a visible click
                time.sleep(0.15)
                hand("key " + tgt() + "ctrl+End")             # the click puts the caret mid-text: move it to the end
                time.sleep(0.05)
                k = j
        return out
    return click, key, type_


def t_send(a):
    """Send text into a window's chat: find the field, type, verify, Enter, verify it went out; optionally wait for a reply."""
    import send, watch
    c = _pick_client(a)
    ax.ensure_on()
    click, key0, type_ = _hand_fns(c)

    def key(combo):                     # Enter in a human's chat sends a message: pause first
        if combo.strip().lower() in ("return", "enter", "kp_enter") and \
                str(c.get("class", "")).lower() not in AGENT_WINDOWS and a.get("enter", True):
            review("send")
        return key0(combo)
    with window_lock(c):
        ok, msg = send.send(c, _origin(c), a["text"], click=click, key=key, type_=type_, query=a.get("field"),
                            clear=a.get("clear", True), enter=a.get("enter", True))
    head = f"{c['class']} \"{c['title'][:50]}\": "
    if not ok or not a.get("wait"):
        return [{"type": "text", "text": head + ("ok — " if ok else "NOT SENT: ") + msg}]
    time.sleep(1.5)                     # our own message must be in the wait's initial snapshot
    addr = c["address"]
    timeout = max(5, min(560, float(a.get("timeout", 300))))
    ok2, got = watch.wait_window(lambda: _client_by_addr(addr) or c, _origin, until="reply",
                                 quiet=max(1, float(a.get("quiet", 6))), timeout=timeout,
                                 on_start=lambda cc: ghost("read", rect=_origin(cc)))
    return [{"type": "text", "text": head + "ok — " + msg + "\n--- reply" + ("" if ok2 else " (timed out)") + ":\n" + got}]


def t_mark(a):
    """Tutor annotation on top of the screen (tutor-mark): clicks pass through, focus is not taken."""
    kind = a.get("kind", "rect")
    if kind == "clear":
        subprocess.run(["tutor-mark", "clear"], check=True, timeout=10)
        return [{"type": "text", "text": "annotations cleared"}]
    X, Y = to_screen(a["x"], a["y"])
    if kind == "arrow":
        X2, Y2 = to_screen(a["x2"], a["y2"])
        nums = [X, Y, X2, Y2]
    elif kind == "point":
        nums = [X, Y]
    else:
        X2, Y2 = to_screen(float(a["x"]) + float(a["w"]), float(a["y"]) + float(a["h"]))
        nums = [X, Y, X2 - X, Y2 - Y]
    cmd = ["tutor-mark", kind, *map(str, nums)]
    if a.get("label"):
        cmd.append(a["label"])
    cmd += ["-t", str(a.get("seconds", 15))]
    if a.get("n") is not None:
        cmd += ["-n", str(a["n"])]
    if a.get("icon"):
        cmd += ["-i", a["icon"]]
    if a.get("color"):
        cmd += ["-c", a["color"]]
    if a.get("only"):
        cmd.append("--only")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or "tutor-mark failed")
    return [{"type": "text", "text": f"{kind} annotation on screen (id {r.stdout.strip()}), fades in {a.get('seconds', 15)} s"}]


# ---------------- "like Skydive": several steps per turn, and the result right after the action ----------------
ACTING = ("click", "drag", "scroll", "key", "type", "ax_act", "ax_do", "batch")


def _observe_client(name, a):
    """Window to watch after the action: observe="zen" picks by name; true picks the action's target window."""
    if isinstance(name, str) and name.strip() and name.strip().lower() not in ("true", "1"):
        return _pick_client({"window": name})
    if a.get("ref"):
        r = REFS["map"].get(str(a["ref"]).strip("[] "))
        c = r and _client_by_addr(r["addr"])
        if c:
            return c
    if a.get("window"):
        return _pick_client({"window": a["window"]})
    if a.get("x") is not None and a.get("y") is not None:
        try:
            return _pick_client({"x": a["x"], "y": a["y"]})
        except ValueError:
            pass
    if a.get("steps"):
        for st in a["steps"]:
            sa = st.get("args") or st.get("input") or {}
            if sa.get("window") or sa.get("ref") or sa.get("x") is not None:
                return _observe_client(True, sa)
    return _pick_client({})


def observed(fn, a):
    """Run the action and return, along with its result, what changed in the window once it went quiet (instead of
    a second ax_tree/screenshot call to verify)."""
    import watch
    c = _observe_client(a.get("observe"), a)
    addr = c["address"]
    base = watch.snapshot(c, _origin(c), max_nodes=8000, time_limit=2.5)
    out = fn(a)
    t = time.time()
    seen = watch.settle(lambda: _client_by_addr(addr), _origin, base,
                        max_wait=max(0.5, min(10.0, float(a.get("settle", 3)))))
    out = list(out) + [{"type": "text", "text": f"--- after ({c['class']}, {time.time() - t:.1f} s): {seen}"}]
    return out


def t_batch(a):
    """Several actions in a row in one call, without a model → tool → model round trip per step."""
    steps = a.get("steps") or []
    if not steps:
        raise ValueError("steps is required: [{tool, args}, …]")
    prev = STATE.get("speed")
    if a.get("speed"):
        if a["speed"] not in SPEEDS:
            raise ValueError("speed: " + " | ".join(SPEEDS))
        STATE["speed"] = a["speed"]
    out, texts, t0 = [], [], time.time()
    try:
        for i, st in enumerate(steps[:50], 1):
            name = st.get("tool") or st.get("name")
            args = dict(st.get("args") or st.get("input") or {})
            try:
                check_stop()
            except Stopped as e:
                texts.append(f"{i}. {e}")
                break
            if name == "pause":
                time.sleep(max(0.0, min(10.0, float(args.get("ms", 300)) / 1000)))
                texts.append(f"{i}. pause")
                continue
            if name in ("batch", None) or name not in TOOLS:
                texts.append(f"{i}. {name}: no such tool, stopped")
                break
            ts = time.time()
            try:
                fn = TOOLS[name][0]
                res = observed(fn, args) if args.get("observe") and name in ACTING else fn(args)
            except Exception as e:  # noqa: BLE001
                texts.append(f"{i}. {name}: ERROR {e}")
                if isinstance(e, Stopped) or not a.get("keep_going"):
                    texts.append(f"stopped at step {i} of {len(steps)}")
                    break
                continue
            for part in res:
                if part.get("type") == "image":
                    out.append(part)
                else:
                    texts.append(f"{i}. {name} ({(time.time() - ts) * 1000:.0f} ms): {part.get('text', '')}")
    finally:
        STATE["speed"] = prev
    texts.append(f"total {time.time() - t0:.1f} s, speed {a.get('speed') or speed()}")
    return [{"type": "text", "text": "\n".join(texts)}] + out


OBS = {"observe": {"type": ["boolean", "string"],
                   "description": "after the action, wait for the window to go quiet and return what appeared/disappeared "
                                  "(true: the target window; a string: a window name). Replaces a separate ax_tree/screenshot check"},
       "settle": {"type": "number", "description": "max seconds to wait for the window to go quiet (default 3)"}}

TOOLS = {
    "screenshot": (t_screenshot, "Screenshot of a monitor (1280×720, ~0.5–1.2k tokens). To find a button/field, ax_tree with query is cheaper and more precise (~50 tokens); take a screenshot for visual appearance or when there is no tree. All coordinates of other tools are pixels of the last screenshot.",
                   {"monitor": {"type": "string", "description": "monitor name (DP-1…); default: the focused one"}}, []),
    "zoom": (t_zoom, "Region of the last screenshot at full resolution (for small text).",
             {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"}},
             ["x1", "y1", "x2", "y2"]),
    "windows": (t_windows, "Visible windows with coordinates in pixels of the last screenshot.", {}, []),
    "mark": (t_mark, "Mark a spot on the user's screen to explain something (tutor): box rect / ellipse circle / arrow (x,y → x2,y2, label at the tail) / dot point; clear removes all. Drawn hand-style on top of everything and fades by itself; clicks pass through, focus and cursor are untouched. Coordinates are pixels of the last screenshot.",
             {"kind": {"type": "string", "enum": ["rect", "circle", "arrow", "point", "clear"]},
              "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"},
              "x2": {"type": "number"}, "y2": {"type": "number"},
              "label": {"type": "string", "description": "short label (2–4 words)"},
              "seconds": {"type": "number", "description": "seconds before it fades, default 15; 0 keeps it until clear"},
              "n": {"type": "integer", "description": "step number shown in a circle"},
              "icon": {"type": "string", "description": "Material Symbols icon (for styles other than claude)"},
              "color": {"type": "string", "description": "#rrggbb or a scheme key; default clay"},
              "only": {"type": "boolean", "description": "clear previous annotations first"}}, ["kind"]),
    "where": (t_where, "What is under the point (window/panel), without clicking.", XY, ["x", "y"]),
    "click": (t_click, "Click at a point. The user's cursor does not move and their window keeps focus; subsequent keys go to the window of this click.",
              {**XY, "button": {"type": "string", "enum": ["left", "right", "middle"]},
               "count": {"type": "integer", "description": "2 for a double click"}, **OBS}, ["x", "y"]),
    "drag": (t_drag, "Drag with the button held down.",
             {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"},
              "button": {"type": "string", "enum": ["left", "right", "middle"]}, **OBS}, ["x1", "y1", "x2", "y2"]),
    "scroll": (t_scroll, "Scroll the wheel at a point: dy>0 down, dx>0 right (in wheel clicks).",
               {**XY, "dy": {"type": "integer"}, "dx": {"type": "integer"}, **OBS}, ["x", "y"]),
    "ax_tree": (t_ax_tree, "Element tree of a window via the accessibility service (AT-SPI), WITHOUT a screenshot and cheaper than one. "
                           "Buttons, fields, menu items, tabs: role, «name», = value, @x,y centre in screenshot pixels, size, "
                           "states, [ref] for ax_act. Works with GTK, Qt (Telegram), Firefox/Zen, LibreOffice, and also Electron/Chromium "
                           "(Claude, Antigravity, VS Code) with hundreds of elements. Always pass query: without it an Electron window is 10–13k characters, more than a screenshot. Default: the user's focused window, interactive elements only.",
                {"window": {"type": "string", "description": "part of the window class or title (zen, telegram…); empty: the focused window"},
                 **{k: {"type": "number", "description": "or the window under this screenshot point"} for k in ("x", "y")},
                 "query": {"type": "string", "description": "find elements whose role/name/text contains this string"},
                 "all": {"type": "boolean", "description": "all visible elements, not only interactive ones (text, headings)"},
                 "depth": {"type": "integer"}, "max_lines": {"type": "integer", "description": "default 200"}}, []),
    "ax_act": (t_ax_act, "Act on an element from ax_tree by ref. click uses the application's own action (no mouse), or, if there is none, "
                         "a second-cursor click at the element's centre; set/append writes text into a field (EditableText, otherwise click + typing); "
                         "focus focuses it inside the window; any other name runs that AT-SPI action of the element (listed by ax_tree all=true). "
                         "The user's cursor and focus are untouched.",
               {"ref": {"type": "string"}, "action": {"type": "string", "description": "click (default) | set | append | focus | action name"},
                "text": {"type": "string"}, "via": {"type": "string", "enum": ["auto", "mouse"],
                                                    "description": "mouse: go straight to the second cursor's mouse/keyboard"}, **OBS}, ["ref"]),
    "key": (t_key, "Key or combination: Return, Escape, ctrl+s, ctrl+shift+t, alt+F4, Tab, Page_Down… (xkb names).",
            {"combo": {"type": "string"}, "repeat": {"type": "integer"}, "to": TO, **OBS}, ["combo"]),
    "type": (t_type, "Type text (Latin and Cyrillic via keyboard layouts; characters outside the layouts, such as «—» and emoji, cause an error). "
                     "Newlines are typed as Shift+Enter (newline=enter uses plain Enter).",
             {"text": {"type": "string"}, "to": TO, "newline": {"type": "string", "enum": ["shift", "enter"]}, **OBS}, ["text"]),
    "send": (t_send, "Send a message into the chat of any window (Claude, Antigravity, Telegram…) RELIABLY: the input field is found via the "
                     "accessibility tree, clicked with the second cursor, cleared, typed into (newlines as Shift+Enter; «» — … become "
                     "\" - ...), VERIFIED by reading that the whole text arrived, Enter, then verified that the field emptied. wait=true also "
                     "waits for the reply (like wait until=reply) and returns its text. The chat must be open in the window.",
             {"window": {"type": "string", "description": "part of the window class or title"},
              "text": {"type": "string"},
              "field": {"type": "string", "description": "part of the field name if there are several (Prompt, Message input, reply…)"},
              "clear": {"type": "boolean", "description": "erase what was in the field (default true)"},
              "enter": {"type": "boolean", "description": "false: only type and verify, do not send"},
              "wait": {"type": "boolean", "description": "wait for the reply after sending"},
              "quiet": {"type": "number"}, "timeout": {"type": "number"}}, ["window", "text"]),
    "ax_do": (t_ax_do, "Find an element by name (and role) and act on it right away: ax_tree + ax_act in one call, "
                       "with the cursor visible. An exact name wins over a partial match; nth picks among identical ones.",
              {"window": {"type": "string"}, "query": {"type": "string", "description": "element name or part of it"},
               "role": {"type": "string", "description": "push button, link, list item, combo box…"},
               "action": {"type": "string", "description": "click (default) | set | append | focus | action name"},
               "text": {"type": "string"}, "nth": {"type": "integer"}, "all": {"type": "boolean"},
               "via": {"type": "string", "enum": ["auto", "mouse"]}, **OBS}, ["query"]),
    "batch": (t_batch, "Several steps in ONE call (like Skydive: no model↔tool round trip per action). "
                       "steps is a list of [{tool, args}] of any hand tools in order (ax_do, ax_act, click, type, key, scroll, "
                       "drag, ax_tree, screenshot, wait…) plus {tool:\"pause\", args:{ms}}; stops at the first error (keep_going "
                       "continues). Plan the chain ahead: \"ax_do field set → key Return\" in one batch, and observe=true "
                       "returns what changed in the window after the last step. refs from an ax_tree inside the same batch "
                       "cannot be used (they don't exist yet); use ax_do by name for that.",
              {"steps": {"type": "array", "items": {"type": "object", "properties": {
                  "tool": {"type": "string"}, "args": {"type": "object"}}, "required": ["tool"]}},
               "speed": {"type": "string", "enum": list(SPEEDS), "description": "cursor speed for this call"},
               "keep_going": {"type": "boolean"}, **OBS}, ["steps"]),
    "wait": (t_wait, "Wait until something happens in a window and return WHAT appeared, without screenshots, via the accessibility tree. "
                     "until=reply (default): wait for a change, then for `quiet` seconds of silence with no sign of activity "
                     "(a Stop/Cancel button, \"Thinking…\"); this catches a model/chat reply, a new message, the end of a load; "
                     "change: the first change; text: an element with query appeared; gone: an element with query disappeared (spinner, Stop). "
                     "path: wait for a file instead of a window (created/changed, then quiet). Returns the new lines of text. "
                     "Timeout up to 570 s; for longer waits use the `hand-wait` command via Monitor. Call it RIGHT AFTER sending a message.",
             {"window": {"type": "string", "description": "part of the window class or title; empty: the focused window"},
              "until": {"type": "string", "enum": ["reply", "change", "text", "gone"]},
              "query": {"type": "string", "description": "for text/gone"},
              "quiet": {"type": "number", "description": "seconds of silence for reply/path (default 6)"},
              "timeout": {"type": "number", "description": "seconds, default 300, max 570"},
              "path": {"type": "string", "description": "wait for a file instead of a window"}}, []),
}


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    OUT.write(json.dumps(msg, ensure_ascii=False) + "\n")
    OUT.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, id_ = req.get("method"), req.get("id")
        if id_ is None:
            continue                   # notifications (initialized, cancelled) get no reply
        if method == "initialize":
            set_client(req.get("params", {}).get("clientInfo"))
            reply(id_, {"protocolVersion": req.get("params", {}).get("protocolVersion", "2025-06-18"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "claude-hand", "title": "Claude Hand", "version": "1.1", "icons": SERVER_ICONS},
                        "instructions": "Claude Hand is a second cursor on the user's screen. Be fast, like Skydive: run a chain of steps as one batch and verify the result with observe=true in the same call (it returns what changed in the window), with no extra turns. To find a button/field, use ax_tree WITH query (~50 tokens, exact coordinates) + ax_act / send; "
                                        "ax_tree without query is 10–13k characters, more than a screenshot. Every window has a tree, including Electron/Chromium (Claude, Antigravity, Zen). Use screenshot + pixel click "
                                        "only when you need the visual appearance (an image, colour, layout) or the tree is empty. To wait for a reply/event, use wait, not screenshots. The user's cursor and focus are untouched; they keep working in parallel. To explain something on screen, use mark (box/ellipse/arrow with a label drawn on top of everything)."})
        elif method == "ping":
            reply(id_, {})
        elif method == "tools/list":
            reply(id_, {"tools": [{"name": n, "description": d,
                                   "inputSchema": {"type": "object", "properties": p, "required": r}}
                                  for n, (_, d, p, r) in TOOLS.items()]})
        elif method == "tools/call":
            p = req.get("params", {})
            fn = TOOLS.get(p.get("name"), (None,))[0]
            if not fn:
                reply(id_, error={"code": -32602, "message": f"no tool {p.get('name')}"})
                continue
            try:
                CALL["t"] = time.time()
                args = p.get("arguments") or {}
                name = p.get("name")
                if name in ACTING or name == "send":
                    check_stop()
                reply(id_, {"content": observed(fn, args) if args.get("observe") and name in ACTING else fn(args)})
            except Exception as e:
                reply(id_, {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
        else:
            reply(id_, error={"code": -32601, "message": f"unknown method {method}"})


if __name__ == "__main__":
    main()
