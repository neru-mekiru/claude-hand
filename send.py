"""Reliable sending of text into the chat of any window, without screenshots.

Steps: find the input field in the accessibility tree → click it with the second cursor (the window's keyboard
goes to the hand, the user's focus is untouched) → clear → type → VERIFY by reading that the whole text (its
tail) reached the field → Enter → verify that the field emptied (the message went out) → optionally wait for a reply.

Typing goes through keyboard layouts (the akari-hand plugin). Typographic characters missing from the layouts
are replaced («» → "", — → -, … → ...); any other unknown character is an error BEFORE typing, nothing is typed.

Used by the hand MCP tool `send` and by the `hand-send` command.
"""
import re, time

import ax

# Chat input fields: role + name. The name is a hint; the editable state decides.
# CHATTY also matches Russian field names (message, write, reply, ask, enter).
FIELD_ROLES = ("entry", "combo box", "paragraph", "text", "section", "document text", "terminal")
CHATTY = re.compile(r"prompt|message|reply|write|ask|chat|type|сообщ|напиш|ответ|спрос|введите", re.I)

TYPO = {"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "‘": "'", "’": "'", "‚": "'",
        "—": "-", "–": "-", "−": "-", "‑": "-", "…": "...", " ": " ", " ": " ", " ": " ",
        "×": "x", "→": "->", "←": "<-", "≤": "<=", "≥": ">=", "≈": "~", "•": "-", "·": "-", "\t": "    "}


def normalize(text):
    return "".join(TYPO.get(ch, ch) for ch in text).replace("\r\n", "\n")


def _flat(s):
    """Comparison ignoring spaces/newlines (a field may show ⏎, ￼, double spaces)."""
    s = re.sub(r"(?m)^([ \t]*)[•◦▪‣*](?=[ \t])", r"\1-", s or "")   # editor's list bullet «•» = the typed «-»
    s = re.sub(r"(?m)^(\d+\.|-)[ \t]+(?=\1)", "", s)               # and «2. 2.» if the editor doubled it anyway
    return re.sub(r"[\s⏎￼​]+", "", s)


def field_text(a, limit=200000):
    """Full text of a field. Per AT-SPI, «￼» in a node's text marks an embedded object: the k-th «￼» is the k-th
    child (this is how Chromium exposes a multi-paragraph field). Expanded recursively."""
    A = ax._atspi()

    def expand(n, depth=0):
        try:
            t = ""
            if n.get_text_iface():
                k = A.Text.get_character_count(n)
                t = A.Text.get_text(n, 0, min(k, limit)) if k else ""
            kids = [n.get_child_at_index(i) for i in range(min(n.get_child_count(), 2000))]
            if "￼" in t and depth < 8:
                out, j = [], 0
                for ch in t:
                    if ch == "￼":
                        if j < len(kids) and kids[j] is not None:
                            out.append(expand(kids[j], depth + 1))
                        j += 1
                    else:
                        out.append(ch)
                return "\n".join(x for x in out if x) if all(len(x) > 1 or x == "\n" for x in out if x) else "".join(out)
            if not t and kids and depth < 8:          # container without text of its own
                return "\n".join(x for x in (expand(c, depth + 1) for c in kids if c is not None) if x)
            return t
        except Exception:
            return ""
    return expand(a)


def find_field(client, origin, query=None):
    """The window's input field. Returns (accessible, rect, description) or raises ValueError listing the fields."""
    root, _ = ax.find_root(client)
    if root is None:
        raise ValueError("window has no accessibility tree (Electron without --force-renderer-accessibility?)")
    lines, nodes, _st = ax.walk(root, origin, interactive=True, max_lines=4000, max_nodes=25000, time_limit=20)
    q = (query or "").lower().strip()
    cands = []
    for d, i, role, name, text, val, sts, acts, rect in lines:
        editable = "editable" in sts or role in ("entry", "password text")
        if not editable or role == "password text" or rect[2] < 40:
            continue
        hay = f"{role} {name}".lower()
        if q and q not in hay and q not in (text or "").lower():
            continue
        score = 0
        if "focused" in sts:
            score += 50
        if name and CHATTY.search(name):
            score += 40
        if role in ("entry", "combo box"):
            score += 10
        score += rect[1] / 1000.0 + rect[2] / 10000.0      # lower and wider: more likely the chat input line
        cands.append((score, nodes[i][0], rect, f"{role} «{name or text[:30]}»"))
    if not cands:
        raise ValueError("input field not found" + (f" \"{query}\"" if q else "") + " (is the right chat open?)")
    # a paragraph inside the field (Chromium) and the field itself are the same thing: take the best score
    cands.sort(key=lambda c: -c[0])
    return cands[0][1], cands[0][2], cands[0][3]


LIST_RE = re.compile(r"^[ \t]*(?:\d+[.)]|[-*•])[ \t]+")
MARK_RE = re.compile(r"(?:^|\n)[ \t]*(\d+[.)]|[•◦▪‣*-])[ \t]*$")


def _auto_mark(client, origin, query, a):
    """The marker the editor put at the start of a new (still empty) line: «3.» or «•»; otherwise None."""
    time.sleep(0.08)
    try:
        t = field_text(find_field(client, origin, query)[0])
    except ValueError:
        t = field_text(a)
    m = MARK_RE.search(t.replace("\u200b", "").replace("\ufeff", ""))
    return m.group(1) if m else None


def send(client, origin, text, *, click, key, type_, query=None, clear=True, enter=True, newline="shift"):
    """click(X, Y) / key(combo) / type_(text) are the hand functions (second cursor). Returns (ok, report)."""
    text = normalize(text).strip("\n")
    if not text.strip():
        return False, "empty text"
    a, rect, what = find_field(client, origin, query)
    Y = int(rect[1] + rect[3] / 2)
    before = field_text(a)
    # click point: shell layers can briefly cover the field (e.g. desktop pets walking along the bottom), so try along the field
    err = None
    for dx in (min(rect[2] / 2, 60), rect[2] * 0.35, rect[2] * 0.6, rect[2] * 0.85):
        X = int(rect[0] + dx)
        try:
            click(X, Y)
            err = None
            break
        except ValueError as e:
            err = e
    if err:
        raise err
    time.sleep(0.15)
    if clear and _flat(before):
        key("ctrl+a")
        key("BackSpace")
        time.sleep(0.1)
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if i and (mark := _auto_mark(client, origin, query, a)):
            # the editor continued the list itself (Antigravity, Claude…): skip our own number/dash, otherwise «2. 2.»
            m = LIST_RE.match(ln)
            if m:
                ln = ln[m.end():]
            else:                                  # list ended but the editor holds an empty item: leave it
                key("BackSpace")
                time.sleep(0.12)
                if _auto_mark(client, origin, query, a):
                    key("BackSpace")
        if ln:
            try:
                def _now():                            # look the field up again: after a click Electron recreates
                    try:                               # the object, and the old one showed frozen text
                        return _flat(field_text(find_field(client, origin, query)[0]))
                    except ValueError:
                        return _flat(field_text(a))
                r = type_(ln, check=_now)               # the hand checks whether the letters arrived
            except TypeError:
                r = type_(ln)
            if isinstance(r, str) and r.startswith("error"):
                return False, f"typing failed: {r} (field {what})"
        if i < len(lines) - 1:
            key("shift+Return" if newline == "shift" else "Return")
    # verify that the whole text arrived
    want = _flat(text)
    got = ""
    for _ in range(12):
        time.sleep(0.25)
        got = _flat(field_text(a))
        if got.endswith(want[-60:]) and len(got) >= len(want) * 0.97:
            break
    else:
        tail = got[-60:]
        return False, (f"wrong text in field {what}: expected tail \"{want[-40:]}\", found \"{tail[-40:]}\" "
                       f"({len(got)}/{len(want)} non-space chars). Enter not pressed.")
    if not enter:
        return True, f"typed into {what} ({len(text)} chars), Enter not pressed"
    key("Return")
    for _ in range(16):
        time.sleep(0.25)
        try:                                   # the app may recreate the field after sending
            a2 = find_field(client, origin, query)[0]
        except ValueError:
            a2 = a
        now = _flat(field_text(a2))
        if want[-30:] not in now:
            return True, f"sent to {what} ({len(text)} chars)"
    return False, f"Enter pressed, but the text is still in field {what}: not sent (busy? send button disabled?)"
