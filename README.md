<div align="center">

# Claude Hand

**A second cursor for Claude on your Linux desktop.**

Claude clicks, types and reads any app through the accessibility tree while your own mouse, keyboard focus and work stay untouched.

An MCP server for [Hyprland](https://hyprland.org): GTK, Qt, Electron, Chromium, Firefox and LibreOffice apps.

<sub>Unofficial personal project. Not affiliated with or endorsed by Anthropic. "Claude" is a trademark of Anthropic.</sub>

<br>

<img src="docs/media/claude-hand-demo.gif" width="760" alt="Claude fills a trip form, flips two switches, saves, then waits out a countdown before pressing Delete">

<sub>Real recording at normal speed. One `batch` call fills four fields, flips two switches and presses <i>Save</i>. Then comes the pause before an irreversible click: <code>Delete draft in 3… Super+Esc stops</code>.</sub>

</div>

---

## Why

Most computer-use agents take a screenshot, guess pixel coordinates, click, and take another screenshot. Claude Hand works more like OpenAI's Skydive:

- **It reads the accessibility tree instead of pixels.** `ax_tree query="Save"` costs about 50 tokens and returns the exact button with its center, size and state. Screenshots are kept for when the look of something actually matters.
- **One call, many steps.** `batch` runs a whole chain (`fill → toggle → press`) in one tool call. The demo above takes 2 seconds for 7 steps.
- **See the result without asking.** `observe: true` waits until the window goes quiet and returns only what appeared or disappeared.
- **The tree is kept in memory.** A small service listens to AT-SPI events. If nothing changed since the last read, the tree comes from memory in 0 ms.
- **It doesn't fight you for the mouse.** Input goes straight to the target window through a Hyprland plugin. Your cursor, keyboard focus and current window stay where they are.

<table>
<tr>
<td width="55%"><img src="docs/media/hand-still.png" alt="Claude's cursor flipping a switch, labelled Claude · press"></td>
<td>

**What you see**

- Claude's own cursor flies to each target
- `Claude · filling / press / reading` labels
- a typing caret while it types
- a wave over what it read or pressed
- a countdown before *Send / Delete / Pay*

</td>
</tr>
</table>

## Speed

| | |
|---|---|
| `ax_tree` with a query, GTK window | ~60–130 ms |
| `ax_tree` of a Zen window (active tab only) | ~110 ms |
| `ax_tree` when nothing changed (events cache) | 0 ms |
| `observe` after an action (GTK) | ~0.3 s |
| demo above: 4 fields + 2 switches + Save | 2.0 s in one call |

There are three speed modes. `deliberate` moves the cursor slowly so you can follow it, `balanced` is the default, and `fast` skips the animation. Set the mode in `~/.config/hand/speed` or `HAND_SPEED`, or per call with `batch speed=…`.

## Tools

| Tool | What it does |
|---|---|
| `windows` | windows with class, title and position |
| `ax_tree` | accessibility tree of a window: role, name, value, state, center, `ref`. Use `query` to keep it short |
| `ax_act` | act on a ref: click (through the app's own action, without the mouse), `set` / `append` text, focus, any AT-SPI action |
| `ax_do` | find by name and act in one step |
| `click` · `drag` · `scroll` · `key` · `type` | second-cursor input, by coordinates from the last screenshot |
| `send` | reliably post a message into a chat box of any app (finds the input, types, presses Enter, checks it landed) |
| `wait` | wait for text to appear or disappear, or for a reply to finish, instead of polling with screenshots |
| `screenshot` · `zoom` | when the look of something matters |
| `mark` | draw a frame, oval or arrow with a caption on screen, to point something out to you |
| `where` | show where the cursor would click |
| `batch` | many of the above in one call, with an optional `observe` diff at the end |

## Safety

- **Pause before irreversible actions.** Before it presses *Send, Submit, Post, Delete, Pay, Buy, Place order, Confirm, Transfer* (or the Russian equivalents), the cursor label counts down: `Delete draft in 3… Super+Esc stops`. The length is set in `~/.config/hand/review` (seconds, default 3, `0` turns it off).
- **Stop everything.** <kbd>Super</kbd>+<kbd>Esc</kbd> runs `claude-hand-stop`. It cancels the running call and refuses new actions for 20 seconds. The same stop works for [Claude for Zen](https://github.com/neru-mekiru/claude-for-zen).
- **Passwords.** Text typed into password fields is shown as dots on the cursor, and password fields are never read back.
- **Local only.** Nothing listens on the network. The event cache and the stop flag live in `$XDG_RUNTIME_DIR`, which only you can read.

## How it works

```mermaid
flowchart LR
    C["Claude Code<br/>(any MCP client)"] -- stdio --> M["mcp_hand.py"]
    M -- "AT-SPI over D-Bus" --> A["app accessibility tree<br/>(GTK · Qt · Electron · Gecko)"]
    E["claude-hand-events<br/>(systemd user service)"] -- "events.json" --> M
    A -. events .-> E
    M -- "hyprctl dispatch" --> P["Hyprland plugin<br/>main.cpp"]
    P -- "pointer / keyboard<br/>to one client" --> W["target window"]
```

## Status and requirements

This is extracted from my desktop assistant and is not yet a standalone package:

- Hyprland and Python 3 with `gi` (AT-SPI 2), `grim` for screenshots, and a C++ toolchain to build the plugin (`make`).
- Plugin loading lives in my assistant's core (`core/akari/hands.py`), and so does the cursor overlay you see in the demo (a Quickshell layer). Neither is in this repo yet. Without them the actions still work, but there is no visible cursor.
- Accessibility must be on: `gsettings set org.gnome.desktop.interface toolkit-accessibility true`. The events service turns it on for you.

```
mcp_hand.py           MCP server (tools above)
ax.py                 AT-SPI: tree walk and actions
live.py · events.py   in-memory tree driven by AT-SPI events + its service
watch.py              settle/observe and waits
send.py · replywatch.py   reliable chat send and reply watching
main.cpp · Makefile   Hyprland plugin: second pointer and per-client keyboard
bin/                  claude-hand-stop, hand-do, hand-send, hand-wait (CLI wrappers)
systemd/              claude-hand-events.service
```

## Related

- [Claude for Zen](https://github.com/neru-mekiru/claude-for-zen): the same idea inside the Zen and Firefox browser.

## License

[MIT](LICENSE)
