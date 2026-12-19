"""Accessibility (AT-SPI) trees of windows for hand: find a button or field by name and press it without a screenshot.

Like the "read app controls (accessibility)" option of Computer Use in Claude Desktop: elements are read through
the desktop accessibility service, and actions go through it too (Action / EditableText). If an element has no
action of its own, mcp_hand clicks the centre of its rectangle with the second cursor.

Coordinates. On Wayland the "screen" coordinates from AT-SPI are wrong (Qt reports the monitor offset instead of
the window position, GTK4 reports zeros), so we take window-relative coordinates (CoordType.WINDOW) and add the
window position from Hyprland.

If accessibility is off on the first call, it is switched on (gsettings toolkit-accessibility +
org.a11y.Status.IsEnabled). It is left on by default; see restore().
Works with GTK, Qt, Gecko (Firefox/Zen), LibreOffice, and Electron/Chromium.
"""
import atexit
import os
import warnings
import subprocess
import threading
import time

_GI = {}


def _atspi():
    if "A" not in _GI:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        Atspi.set_timeout(1500, 4000)      # a hung application must not hang the whole MCP server
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="gi")   # get_action_name etc.
        _GI["A"] = Atspi
    return _GI["A"]


# ---------------- turning the accessibility service on ----------------
GS = ["org.gnome.desktop.interface", "toolkit-accessibility"]
BUS = ["org.a11y.Bus", "/org/a11y/bus", "org.a11y.Status", "IsEnabled"]
IDLE_RESTORE = 600                          # seconds of idle time before restoring the previous state
_ON = {"saved": None, "timer": None, "lock": threading.Lock()}


def _get_state():
    gs = subprocess.run(["gsettings", "get", *GS], capture_output=True, text=True).stdout.strip() == "true"
    r = subprocess.run(["busctl", "--user", "get-property", *BUS], capture_output=True, text=True).stdout.strip()
    return gs, r.endswith("true")


def _set_state(gs, bus):
    subprocess.run(["gsettings", "set", *GS, "true" if gs else "false"], capture_output=True)
    subprocess.run(["busctl", "--user", "set-property", *BUS, "b", "true" if bus else "false"], capture_output=True)


def restore():
    """Accessibility is kept on (see the claude-hand-events service): turning it off drops the Electron/Chromium tree
    (Claude Desktop, Antigravity) until the application restarts. HAND_A11Y_RESTORE=1 restores the old behaviour."""
    if os.environ.get("HAND_A11Y_RESTORE") != "1":
        return
    with _ON["lock"]:
        if _ON["timer"]:
            _ON["timer"].cancel()
            _ON["timer"] = None
        if _ON["saved"] is not None:
            _set_state(*_ON["saved"])
            _ON["saved"] = None


atexit.register(restore)


def ensure_on():
    """Turn accessibility on if it is off. Returns True if it was just turned on (applications need a moment to
    publish their tree; Firefox/Electron started without it only do so after a restart)."""
    with _ON["lock"]:
        just = False
        if _ON["saved"] is None:
            st = _get_state()
            if st != (True, True):
                _ON["saved"] = st
                _set_state(True, True)
                just = True
        if _ON["saved"] is not None:        # we turned it on: postpone the restore
            if _ON["timer"]:
                _ON["timer"].cancel()
            t = threading.Timer(IDLE_RESTORE, restore)
            t.daemon = True
            t.start()
            _ON["timer"] = t
    if just:
        time.sleep(1.0)
    return just


# ---------------- Hyprland window -> tree root ----------------
def _norm(s):
    return "".join(ch for ch in (s or "") if ch.isprintable() and ch not in "‎‏⁦⁧⁨⁩").strip()


def find_root(client):
    """Top AT-SPI element for a Hyprland window: application by pid, window by title, otherwise by size."""
    A = _atspi()
    desk = A.get_desktop(0)
    tops = []
    toolkit = ""
    for i in range(desk.get_child_count()):
        app = desk.get_child_at_index(i)
        try:
            if app is None or app.get_process_id() != client["pid"]:
                continue
            toolkit = toolkit or (app.get_toolkit_name() or "")
            app.clear_cache()
            for j in range(app.get_child_count()):
                w = app.get_child_at_index(j)
                if w is not None:
                    tops.append(w)
        except Exception:
            continue
    if not tops:
        return None, toolkit
    title = _norm(client.get("title"))
    W, H = client["size"]

    def score(w):
        s = 0
        try:
            n = _norm(w.get_name())
            if n and n == title:
                s += 100
            elif n and (n in title or title in n):
                s += 40
            c = w.get_component_iface()
            if c:
                e = c.get_extents(A.CoordType.WINDOW)
                if abs(e.width - W) <= 4 and abs(e.height - H) <= 4:
                    s += 30
                elif e.width <= 0:
                    s -= 50
            if w.get_state_set().contains(A.StateType.ACTIVE):
                s += 5
        except Exception:
            s -= 100
        return s
    best = max(tops, key=score)
    return best, toolkit


# ---------------- walking the tree ----------------
INTERACTIVE = {
    "push button", "toggle button", "check box", "radio button", "menu item", "check menu item", "radio menu item",
    "link", "entry", "password text", "combo box", "page tab", "slider", "spin button", "tree item", "list item",
    "menu", "button", "switch", "scroll bar", "editbar", "toggle", "split button", "push button menu",
}
CONTAINERS = {"frame", "window", "panel", "section", "internal frame", "filler", "document frame", "document web",
              "scroll pane", "viewport", "layered pane", "root pane", "application", "grouping", "landmark",
              "tool bar", "menu bar", "page tab list", "list", "table", "tree", "tree table", "form", "split pane", "image"}
NOISE_ACTIONS = {"clickancestor", "set focus", "setfocus", "showmenu"}
CLICK_ACTIONS = ["click", "press", "activate", "jump", "toggle", "select", "open", "default", "show menu", "expand or contract"]


def _states(a, A, role):
    ss = a.get_state_set()
    out = []
    S = A.StateType
    if ss.contains(S.FOCUSED):
        out.append("focused")
    if ss.contains(S.CHECKED):
        out.append("checked")
    elif role in ("check box", "toggle button", "check menu item", "radio button", "radio menu item", "switch"):
        out.append("unchecked")
    if ss.contains(S.SELECTED):
        out.append("selected")
    if ss.contains(S.PRESSED):
        out.append("pressed")
    if ss.contains(S.EXPANDABLE):
        out.append("expanded" if ss.contains(S.EXPANDED) else "collapsed")
    if not ss.contains(S.ENABLED) and not ss.contains(S.SENSITIVE):
        out.append("disabled")
    if ss.contains(S.EDITABLE) and role not in ("entry", "password text"):
        out.append("editable")
    return ss, out


def _text_of(a, limit=120):
    # In PyGObject get_text_iface() returns the same Accessible, and t.get_text() hits the deprecated
    # Accessible.get_text, so the interface functions are called explicitly
    try:
        A = _atspi()
        if a.get_text_iface():
            n = A.Text.get_character_count(a)
            if n:
                s = A.Text.get_text(a, 0, min(n, limit))
                return s.replace("\n", " ⏎ ") + ("…" if n > limit else "")
    except Exception:
        pass
    return ""


def _actions(a):
    try:
        ai = a.get_action_iface()
        if not ai:
            return []
        A = _atspi()
        return [A.Action.get_action_name(a, i) for i in range(A.Action.get_n_actions(a))]
    except Exception:
        return []


def _doc_scale(pext, ext):
    """On a monitor with fractional scaling Chromium/Electron reports web content in physical pixels but the window
    frame in logical ones, so the document comes out `scale` times smaller than its parent (at 0.833: 1869×1029
    inside a 2242×1234 window). The scale is the size ratio, if it is the same on both axes."""
    if not pext:
        return 1.0
    px, py, pw, ph = pext
    x, y, w, h = ext
    if w <= 0 or h <= 0 or pw <= 0 or ph <= 0:
        return 1.0
    rx, ry = pw / w, ph / h
    if 1.05 < rx < 3 and abs(rx - ry) < 0.02 and abs(x * rx - px) <= 4 and abs(y * ry - py) <= 4:
        return (rx + ry) / 2
    return 1.0


def walk(root, origin, *, interactive=True, query=None, max_depth=40, max_nodes=4000, max_lines=250,
         time_limit=8.0, want_acts=True):
    """Walk the visible part of the tree. Returns (lines, nodes {ref_suffix: (accessible, cx, cy)}, stats).
    origin is the window's screen position (Hyprland logical pixels); coordinates in lines are screen coordinates."""
    A = _atspi()
    ox, oy, OW, OH = origin
    S = A.StateType
    lines, nodes = [], []
    stats = {"visited": 0, "cut": None, "interactive": 0}
    t0 = time.monotonic()
    q = (query or "").lower().strip()

    def rec(a, depth, shown_depth, k=1.0, pext=None):
        if stats["cut"]:
            return
        if stats["visited"] >= max_nodes:
            stats["cut"] = f"walk stopped at {max_nodes} nodes"
            return
        if time.monotonic() - t0 > time_limit:
            stats["cut"] = f"walk stopped by time limit ({time_limit:.0f} s)"
            return
        stats["visited"] += 1
        try:
            role = a.get_role_name() or ""
            ss, st = _states(a, A, role)
            if depth > 0 and not ss.contains(S.SHOWING) and not ss.contains(S.VISIBLE):
                return
            # Background tabs in Gecko (Zen/Firefox) have frame and document VISIBLE but not SHOWING; the active tab has
            # both. Without this check, searches found buttons in hidden tabs and observe dumped their contents
            if depth > 0 and role in ("internal frame", "document web") and not ss.contains(S.SHOWING):
                return
            comp = a.get_component_iface()
            ext = comp.get_extents(A.CoordType.WINDOW) if comp else None
            x, y, w, h = (ext.x, ext.y, ext.width, ext.height) if ext else (0, 0, 0, 0)
            if k == 1.0 and role == "document web":
                k = _doc_scale(pext, (x, y, w, h))
            if k != 1.0:
                x, y, w, h = x * k, y * k, w * k, h * k
            if depth > 0 and w > 0 and h > 0 and (x >= OW or y >= OH or x + w <= 0 or y + h <= 0):
                return                                  # scrolled outside the window
            # Properties are read lazily, since each one is a D-Bus call to the application: actions only to decide
            # whether an element of unclear role is interactive, values only for lines that are shown
            name = _norm(a.get_name())
            editable = ss.contains(S.EDITABLE) or role in ("entry", "password text")
            text = ""
            if role != "password text" and (editable or (not name and role in ("text", "label", "static", "paragraph", "heading"))):
                text = _text_of(a)
            if not name and role not in CONTAINERS:
                try:
                    name = _norm(a.get_description())
                except Exception:
                    pass
            hay = f"{role} {name} {text}".lower()
            acts = None

            def get_acts():
                return [n for n in _actions(a) if n.lower().replace("_", " ") not in NOISE_ACTIONS]
            if q and not (q in hay and w > 0 and h > 0):
                is_int, show = False, False
            else:
                if role not in INTERACTIVE and not editable and role not in CONTAINERS and w > 0 and h > 0:
                    acts = get_acts()
                is_int = (role in INTERACTIVE or editable or bool(acts)) and w > 0 and h > 0
                show = (not interactive or is_int or (role in ("heading", "dialog", "alert") and (name or text)))
                if q:
                    show = True
            val = ""
            if show:
                if acts is None:
                    acts = get_acts() if want_acts else []
                try:
                    vi = a.get_value_iface()
                    if vi:
                        val = f"{vi.get_current_value():g}"
                except Exception:
                    pass
            acts = acts or []
            if show and w > 0 and h > 0 or (show and not interactive and not q):
                if len(lines) >= max_lines:
                    stats["cut"] = f"showing {max_lines} lines (max_lines)"
                    return
                if is_int:
                    stats["interactive"] += 1
                cx, cy = ox + x + w / 2, oy + y + h / 2
                nodes.append((a, cx, cy, (ox + x, oy + y, w, h), k))
                lines.append((shown_depth, len(nodes) - 1, role, name, text, val, st, acts, (ox + x, oy + y, w, h)))
                shown_depth += 1
            if depth < max_depth:
                n = a.get_child_count()
                for i in range(min(n, 400)):
                    c = a.get_child_at_index(i)
                    if c is not None:
                        rec(c, depth + 1, shown_depth, k, (x, y, w, h))
        except Exception:
            return

    rec(root, 0, 0)
    stats["ms"] = int((time.monotonic() - t0) * 1000)
    return lines, nodes, stats


# ---------------- actions ----------------
def do_click_action(a):
    """Perform a "press" through the application itself. Returns the action name or None."""
    try:
        A = _atspi()
        if not a.get_action_iface():
            return None
        names = [A.Action.get_action_name(a, i).lower() for i in range(A.Action.get_n_actions(a))]
        for want in CLICK_ACTIONS:
            for i, n in enumerate(names):
                if n.replace("_", " ") == want:
                    return n if A.Action.do_action(a, i) else None
        return None
    except Exception:
        return None


def do_named_action(a, name):
    A = _atspi()
    if not a.get_action_iface():
        raise ValueError("element has no actions")
    names = [A.Action.get_action_name(a, i) for i in range(A.Action.get_n_actions(a))]
    for i, n in enumerate(names):
        if n.lower() == name.lower():
            if not A.Action.do_action(a, i):
                raise RuntimeError(f"application refused action \"{n}\"")
            return n
    raise ValueError(f"no action \"{name}\"; available: {', '.join(names) or '—'}")


def set_text(a, text, append=False):
    """Write text into a field via EditableText. True: succeeded and verified by reading back."""
    try:
        e = a.get_editable_text_iface()
        if not e:
            return False
        A = _atspi()
        if append:                          # GTK's insert_text counts bytes, Qt's counts characters: simpler to
            n = A.Text.get_character_count(a) if a.get_text_iface() else 0     # rewrite the whole field
            text = (A.Text.get_text(a, 0, n) if n else "") + text
        ok = A.EditableText.set_text_contents(a, text)
        if not ok:
            return False
        time.sleep(0.05)
        n = A.Text.get_character_count(a)
        return A.Text.get_text(a, 0, n) == text
    except Exception:
        return False


def grab_focus(a):
    try:
        c = a.get_component_iface()
        return bool(c and c.grab_focus())
    except Exception:
        return False


def alive(a):
    try:
        a.get_role_name()
        return True
    except Exception:
        return False


def fresh_rect(a, origin, k=1.0):
    """Recompute the rectangle before clicking (the window may have scrolled)."""
    A = _atspi()
    try:
        c = a.get_component_iface()
        e = c.get_extents(A.CoordType.WINDOW)
        if e.width > 0 and e.height > 0:
            return origin[0] + (e.x + e.width / 2) * k, origin[1] + (e.y + e.height / 2) * k
    except Exception:
        pass
    return None


def fresh_box(a, origin, k=1.0):
    """Element's screen rectangle (X, Y, w, h), used to highlight the target."""
    A = _atspi()
    try:
        e = a.get_component_iface() and A.Component.get_extents(a, A.CoordType.WINDOW)
        if e and e.width > 0 and e.height > 0:
            return origin[0] + e.x * k, origin[1] + e.y * k, e.width * k, e.height * k
    except Exception:
        pass
    return None


def has_click_action(a):
    A = _atspi()
    try:
        if not a.get_action_iface():
            return False
        names = [A.Action.get_action_name(a, i).lower().replace("_", " ") for i in range(A.Action.get_n_actions(a))]
        return any(n in CLICK_ACTIONS for n in names)
    except Exception:
        return False


def is_secret(a):
    """Password field: never show what is typed, not even in the cursor animation."""
    try:
        return a.get_role_name() == "password text"
    except Exception:
        return True
