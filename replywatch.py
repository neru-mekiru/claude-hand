#!/usr/bin/env python3
"""reply-watch: wait for and read the reply of another assistant.

  reply-watch claude NAME [--open] [--timeout S]   Claude Desktop chat/project (its name in the sidebar)
  reply-watch antigravity [CONV_ID] [--timeout S]  Antigravity chat (default: the most recently changed one)
  reply-watch read claude [NAME] [--open] | read antigravity [CONV_ID]   read the last reply right away
  (--open with read: open chat NAME if it is not on screen)

Claude Desktop, through the accessibility tree (no screenshots):
  * the chat gets "Unread …" in the sidebar: the reply is ready while the chat is not on screen;
  * the chat is open (document title starts with NAME): ready when the "Claude responded" count
    has grown and there is no "Stop" button for two polls in a row.
  --open: if the reply arrived unread, open the chat (an app action, no mouse) and read it.
Antigravity: via the database ~/.gemini/antigravity/conversations/<id>.db: steps stopped growing for 45 s.
Exit code 0: there is a reply (text on stdout); 2: timeout.
"""
import glob, os, re, sqlite3, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

AG_DIR = os.path.expanduser("~/.gemini/antigravity/conversations")


# ---------- Claude Desktop ----------

def _claude_lines():
    import ax, mcp_hand as M
    c = next((c for c in M.hands._hypr("clients") if "claude" in c["class"].lower()), None)
    if not c:
        return [], []
    root, _ = ax.find_root(c)
    lines, nodes, _st = ax.walk(root, M._origin(c), interactive=False, max_lines=8000,
                                max_nodes=25000, time_limit=30)
    out = []
    for d, i, role, name, text, val, sts, acts, rect in lines:
        s = (text or val or name or "").strip().replace("\n", " ")
        if s:
            out.append((role, s, i))
    return out, nodes


def _state(name):
    lines, nodes = _claude_lines()
    title = next((s for r, s, _ in lines if r.startswith("document")), "")
    viewing = title.startswith(name + " ") or title.startswith(name + " -")
    unread = running = False
    for r, s, _ in lines:
        if r in ("link", "push button", "button") and s.startswith(name):
            rest = s[len(name):]
            if rest[:1] in ("", ",", " "):
                if "Unread" in rest or "waiting on you" in rest:
                    unread = True
                if "Running" in rest:
                    running = True
    responded = sum(1 for r, s, _ in lines if r.startswith("heading") and s.startswith("Claude responded"))
    stop = any(r in ("push button", "button") and s == "Stop" for r, s, _ in lines)
    return dict(viewing=viewing, unread=unread, running=running, responded=responded,
                stop=stop, lines=lines, nodes=nodes, title=title)


def _last_reply(lines):
    """Text of the last reply in the main pane (before the Threads pane)."""
    end = next((k for k, (r, s, _) in enumerate(lines) if s in ("Threads",)), len(lines))
    main = lines[:end]
    idx = [k for k, (r, s, _) in enumerate(main) if r.startswith("heading") and s.startswith("Claude responded")]
    if not idx:
        return ""
    seen, out = set(), []
    for r, s, _ in main[idx[-1]:]:
        if r.startswith("heading") and s.startswith("You said"):
            break
        if r in ("static", "paragraph", "list item", "heading", "table cell", "cell", "link"):
            if s.endswith("…") and r == "paragraph":
                continue  # truncated duplicate; the full text comes as a static line
            if s in seen or re.fullmatch(r"(\d+[mhs] ago|now|.*\d{4} at \d.*|Claude finished the response|⏎)", s):
                continue
            seen.add(s)
            out.append(s)
    return "\n".join(out)


def _open(name, st, unread_only=True):
    import ax
    for r, s, i in st["lines"]:
        if i is None or r not in ("link", "push button", "button") or not s.startswith(name):
            continue
        rest = s[len(name):]
        if rest[:1] not in ("", ","):
            continue
        if not unread_only or "Unread" in rest or "waiting on you" in rest:
            import mcp_hand as M
            M.press(st["nodes"][i][0], st["nodes"][i][3])
            return True
    return False


def watch_claude(name, timeout, do_open):
    st = _state(name)
    base = st["responded"] if st["viewing"] else None
    t0, quiet = time.time(), 0
    while time.time() - t0 < timeout:
        time.sleep(5)
        st = _state(name)
        if st["unread"]:
            if do_open and _open(name, st):
                time.sleep(2)
                st = _state(name)
                print(f"[{name}] reply (opened the chat):\n" + _last_reply(st["lines"]))
            else:
                print(f"[{name}] reply ready, unread (\"Unread\" in the sidebar)")
            return 0
        if st["viewing"]:
            if base is None:
                base = st["responded"]
            if st["responded"] > base and not st["stop"] and not st["running"]:
                quiet += 1
                if quiet >= 2:
                    print(f"[{name}] reply:\n" + _last_reply(st["lines"]))
                    return 0
            else:
                quiet = 0
        else:
            base = None  # left the chat: wait for the Unread mark or for a return
    print(f"[{name}] timeout {timeout} s", file=sys.stderr)
    return 2


# ---------- Antigravity ----------

def _ag_db(conv):
    if conv:
        return os.path.join(AG_DIR, conv if conv.endswith(".db") else conv + ".db")
    dbs = glob.glob(os.path.join(AG_DIR, "*.db"))
    return max(dbs, key=os.path.getmtime)


def _ag_stat(db):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return c.execute("select max(rowid), sum(length(step_payload)) from steps").fetchone()
    finally:
        c.close()


_RUN = re.compile(r"[^\x00-\x08\x0b-\x1f\x7f�]{60,}")


def ag_last_reply(db):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = c.execute("select step_payload from steps order by rowid desc limit 6").fetchall()
    c.close()
    # The agent's final answer is the string right after the agent_misalignment_response marker;
    # its reasoning follows as a separate field (not used).
    for (p,) in rows:
        b = bytes(p) if isinstance(p, (bytes, bytearray, memoryview)) else str(p).encode()
        k = b.find(b"agent_misalignment_response\x18")
        if k < 0:
            continue
        # protobuf: field 1 (tag 0x0a) + varint length + reply string
        j = k + 28
        while j < min(len(b), k + 80):
            if b[j] == 0x0A:
                n, sh, q = 0, 0, j + 1
                while q < len(b):
                    n |= (b[q] & 0x7F) << sh
                    sh += 7
                    q += 1
                    if not b[q - 1] & 0x80:
                        break
                if 1 < n <= len(b) - q:
                    try:
                        t = b[q:q + n].decode("utf-8")
                    except UnicodeDecodeError:
                        t = ""
                    if re.search(r"[А-Яа-яA-Za-z]{2}", t):
                        return t.strip()
            j += 1
    best = ""
    for (p,) in rows:
        s = p.decode("utf-8", "ignore") if isinstance(p, (bytes, bytearray)) else str(p)
        runs = [r for r in _RUN.findall(s) if re.search(r"[А-Яа-яA-Za-z]{3}", r)]
        if runs:
            r = max(runs, key=len)
            if len(r) > len(best):
                best = r
        if len(best) > 300:
            break
    return best.strip()


def watch_ag(conv, timeout):
    db = _ag_db(conv)
    prev, t0, stable = _ag_stat(db), time.time(), 0
    changed = False
    while time.time() - t0 < timeout:
        time.sleep(15)
        cur = _ag_stat(db)
        if cur != prev:
            changed, stable = True, 0
        else:
            stable += 1
        prev = cur
        if changed and stable >= 3:
            print("[antigravity] reply:\n" + ag_last_reply(db))
            return 0
    print("[antigravity] timeout", file=sys.stderr)
    return 2


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    timeout = 3600
    if "--timeout" in argv:
        k = argv.index("--timeout")
        timeout = int(argv[k + 1])
        del argv[k:k + 2]
    do_open = "--open" in argv
    argv = [a for a in argv if a != "--open"]
    if argv[0] == "read":
        if argv[1] == "claude":
            name = argv[2] if len(argv) > 2 else ""
            st = _state(name)
            if name and do_open and not st["viewing"] and _open(name, st, unread_only=False):
                time.sleep(2)
                st = _state(name)
            print(_last_reply(st["lines"]))
        else:
            print(ag_last_reply(_ag_db(argv[2] if len(argv) > 2 else None)))
        return 0
    if argv[0] == "claude":
        return watch_claude(argv[1], timeout, do_open)
    if argv[0] in ("antigravity", "ag", "gemini"):
        return watch_ag(argv[1] if len(argv) > 1 else None, timeout)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
