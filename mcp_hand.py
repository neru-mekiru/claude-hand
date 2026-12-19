#!/usr/bin/env python3
"""MCP-сервер «claude-hand» (Claude Hand, бывш. hand): computer use со своим курсором для любых агентов (Claude Code, Antigravity, …).

Снимок экрана — grim; клики, прокрутка, клавиши и текст — через плагин Hyprland akari-hand (hand/main.cpp), тот же,
что у Акари: события уходят прямо окну под точкой, настоящий курсор пользователя не двигается, его окно не теряет
фокус. Работаем вдвоём на одном экране.

Координаты — в пикселях последнего снимка (screenshot): сервер помнит, какой монитор и в каком масштабе снят.
Без зависимостей: JSON-RPC 2.0 по stdin/stdout, по сообщению в строке.
"""
import base64
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core"))
from akari import hands  # noqa: E402  — загрузка/пересборка плагина и сокет Hyprland
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ax  # noqa: E402  — дерево доступности (AT-SPI)
import live  # noqa: E402  — дерево из памяти по событиям (claude-hand-events)

VIEW_W = 1280
OUT = sys.stdout               # протокол — только сюда; print() из модулей Акари уходит в stderr
sys.stdout = sys.stderr
STATE = {"mon": None}          # последний снятый монитор: name, x, y, w, h, k (пиксели снимка -> экран)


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
        raise ValueError(f"нет монитора {name}; есть: {', '.join(m['name'] for m in ms)}")
    return next((m for m in ms if m["focused"]), ms[0])


def to_screen(x, y):
    m = STATE["mon"]
    if not m:
        raise ValueError("сначала screenshot — координаты считаются по последнему снимку")
    return int(round(m["x"] + float(x) * m["k"])), int(round(m["y"] + float(y) * m["k"]))


def to_view(X, Y):
    m = STATE["mon"]
    return int(round((X - m["x"]) / m["k"])), int(round((Y - m["y"]) / m["k"]))


# ---------------- видимый курсор агента (AgentCursors в интерфейсе Акари) ----------------
AKARI_SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "akari", "ui.sock")
WHO = {"who": "agent", "label": "Agent", "at": None, "say": None}


def intent(text=None):
    """Что агент делает сейчас, словами для плашки курсора («open KIRI», «message to Fable»). Латиница — подписи
    курсора английские (решение пользователя 07.10). None — снова обычные глаголы (click, typing…)."""
    WHO["say"] = text[:40] if text else None


def set_client(info):
    """Кто действует. Рой (10.12): у каждого агента своя стрелка — who уникален на экземпляр (HAND_ID, у MCP-сервера —
    pid родителя, т. е. сессии), семейство даёт цвет (claude — оранжевый, gemini/antigravity — синий),
    подпись — HAND_LABEL или имя семейства («Gemini», «Claude»)."""
    name = str((info or {}).get("name") or "agent")
    low = name.lower()
    fam = "Claude" if "claude" in low else "Gemini" if ("antigravity" in low or "gemini" in low) else name[:24]
    label = os.environ.get("HAND_LABEL") or fam
    inst = os.environ.get("HAND_ID") or (str(os.getppid()) if not os.environ.get("HAND_WHO") else "")
    WHO.update(who=(fam.lower() + ("-" + inst if inst else "")), label=label)


def window_lock(c, timeout=90):
    """Замок на окно на время составного действия (клик в поле → набор → Enter): два агента роя не пишут в одно окно
    одновременно. Блокирует до timeout с, потом ошибка."""
    import contextlib
    import fcntl

    name = str(c.get("address", "x")).replace("0x", "")

    @contextlib.contextmanager
    def _lk():
        if _HELD.get(name):                     # уже держим в этом процессе (send → type_) — повторно не ждать себя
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
                    raise RuntimeError("окно занято другим агентом дольше %d с" % timeout)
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

# Окна, которые теряют поле ввода, когда фокус клавиатуры второй руки на миг уходит в другое окно (опыт 10.12:
# Claude Desktop при чужом наборе получает только первые буквы; Antigravity — всё). Набор в такое окно занимает
# клавиатуру роя целиком; в остальные окна агенты печатают параллельно (общий замок).
FRAGILE = ("com.anthropic.claude", "claude")


_KB = {"depth": 0}


def kb_lock(exclusive, timeout=120):
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def _lk():
        if _KB["depth"]:                        # уже держим (набор → повторный клик) — не ждать самих себя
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
                    raise RuntimeError("клавиатура роя занята дольше %d с" % timeout)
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
    """Клавиатура второй руки одна на весь рой, и клик в поле тоже переносит её фокус: составное действие
    (клик → набор → Enter) держит общий замок целиком. Читать и думать агенты могут параллельно."""
    return window_lock({"address": "keyboard"}, timeout=timeout)


_AK = {"sock": None}
if os.environ.get("HAND_WHO"):                  # CLI-обёртки (crew, hand-do…) — подпись курсора как у MCP-клиента
    set_client({"name": os.environ["HAND_WHO"]})


def akari_send(ev):
    """Одно постоянное соединение с ядром Акари. Закрывать сразу после записи нельзя: ядро при подключении шлёт
    своё состояние, запись в закрытый сокет рвёт соединение — и наша команда терялась. Всё, что ядро шлёт, —
    вычитывается и выбрасывается в фоне (иначе его буфер рос бы)."""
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
    """Журнал курсора: каждое показанное (или не дошедшее) действие — строкой. Проверка «всё ли с курсором»."""
    try:
        import inspect
        who = next((f"{os.path.basename(f.filename)}:{f.function}" for f in inspect.stack()[2:6]
                    if os.path.basename(f.filename) not in ("mcp_hand.py",)), "?")
        with open(TRACE, "a") as fh:
            fh.write(json.dumps({"t": round(time.time(), 2), "act": ev.get("act"), "x": ev.get("x"), "y": ev.get("y"),
                                 "ok": ok, "pid": os.getpid(), "from": who}, ensure_ascii=False) + "\n")
    except Exception:
        pass


# Скорость действий (как у Skydive: Deliberate / Balanced / Fast): сколько летит курсор и сколько ждём после.
# Курсор виден всегда — меняется только темп. По умолчанию — ~/.config/hand/speed или HAND_SPEED; batch speed=… — на вызов.
SPEEDS = {  # перелёт: min(cap, base + путь/div); пауза после прилёта; первое появление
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



# ---------------- стоп (Super+Esc → claude-hand-stop): как у Skydive — пользователь главнее ----------------
STOP_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "claude-hand", "stop")
STOP_HOLD = 20.0                 # сколько секунд после стопа отклоняются и новые действия
CALL = {"t": time.time()}        # начало текущего вызова инструмента (CLI-обёртки — запуск процесса)


class Stopped(Exception):
    pass


def check_stop():
    try:
        ts = float(open(STOP_FILE).read().strip())
    except (OSError, ValueError):
        return
    if ts > CALL["t"] or time.time() - ts < STOP_HOLD:
        raise Stopped("пользователь нажал стоп (Super+Esc): действия остановлены. Не продолжай сам — "
                      "спроси пользователя, что дальше")

def ghost(act, X=None, Y=None, rect=None, text=None, items=None):
    """Показать курсор агента и дождаться его перелёта (как у Акари: движение и клик совпадают). Нет ядра Акари —
    просто без картинки."""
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
    if text:                                    # набираемый текст — его оставляет каретка курсора
        ev["text"] = text.replace("\n", " ⏎ ")[:120]
    if rect:                                    # цель: снятая область / читаемое окно / элемент (экранные)
        ev.update(rx=int(rect[0]), ry=int(rect[1]), rw=int(rect[2]), rh=int(rect[3]))
    if items:                                   # read: прочитанные элементы — волна отдельно по каждому (10.12)
        ev["items"] = [[int(v) for v in r[:4]] + list(r[4:5]) for r in items[:SCAN_MAX]]
    ok = akari_send(ev)
    _trace(ev, ok)
    if not ok:
        return
    # первый выход — курсор проявляется у цели (~0,3 с), иначе клик случится раньше, чем его видно
    time.sleep(appear if first else dur + (after if X is not None else 0))


def press(a, rect, act="press"):
    """Нажать элемент действием приложения, ПОКАЗАВ курсор агента у цели (rect — экранный). Все GUI-шаги
    скриптов (crew, replywatch) идут через это, а не через голый ax.do_click_action — иначе клики невидимы."""
    if rect:
        ghost(act, int(rect[0] + rect[2] / 2), int(rect[1] + rect[3] / 2), rect=rect)
    live.acted()
    return ax.do_click_action(a)


def key_last(combo):
    ghost("key")
    return hand("key @last " + combo)


def hand(cmd):
    if not hands.hand_ready():
        raise RuntimeError("плагин akari-hand не загружен и не собрался (см. ~/Projects/akari/hand)")
    if not cmd.startswith("where "):
        check_stop()
    live.acted()
    return hands._hand(cmd)


# ---------------- инструменты ----------------
def t_screenshot(a):
    m = pick(a.get("monitor"))
    k = m["w"] / VIEW_W
    m["k"] = k
    STATE["mon"] = m
    img = subprocess.run(["grim", "-o", m["name"], "-s", f"{1 / k:.4f}", "-t", "jpeg", "-q", "75", "-"],
                         capture_output=True, timeout=10, check=True).stdout
    ghost("look", rect=(m["x"], m["y"], m["w"], m["h"]))      # уже после снимка — заливка в кадр не попадёт
    others = ", ".join(x["name"] for x in monitors() if x["name"] != m["name"])
    note = (f"Монитор {m['name']}, снимок {VIEW_W}×{round(m['h'] / k)}; координаты инструментов — в пикселях этого снимка."
            + (f" Другие мониторы: {others} (screenshot monitor=…)." if others else ""))
    return [{"type": "image", "data": base64.b64encode(img).decode(), "mimeType": "image/jpeg"},
            {"type": "text", "text": note}]


def t_zoom(a):
    X1, Y1 = to_screen(a["x1"], a["y1"])
    X2, Y2 = to_screen(a["x2"], a["y2"])
    img = subprocess.run(["grim", "-g", f"{min(X1, X2)},{min(Y1, Y2)} {abs(X2 - X1)}x{abs(Y2 - Y1)}", "-t", "png", "-"],
                         capture_output=True, timeout=10, check=True).stdout
    ghost("look", rect=(min(X1, X2), min(Y1, Y2), abs(X2 - X1), abs(Y2 - Y1)))
    return [{"type": "image", "data": base64.b64encode(img).decode(), "mimeType": "image/png"},
            {"type": "text", "text": "Фрагмент в полном разрешении; координаты для кликов — по-прежнему в пикселях снимка."}]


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
        rows.append(f"{c['class']} — «{c['title'][:70]}»: x={x} y={y} w={round(c['size'][0] / m['k'])} "
                    f"h={round(c['size'][1] / m['k'])}")
    return [{"type": "text", "text": "\n".join(rows) or "окон нет"}]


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
        raise ValueError("Super-сочетания — горячие клавиши Hyprland, окну их не послать")
    out = ""
    ghost("key")
    for _ in range(max(1, min(50, int(a.get("repeat", 1))))):
        out = hand("key " + _addr(a) + combo)
    return [{"type": "text", "text": out}]


def t_type(a):
    text = a["text"]
    ghost("type", text="•" * min(len(text), 24) if a.get("_mask") else text)
    if "\n" in text:
        # Enter посреди текста отправил бы сообщение — строки печатаются по одной через Shift+Enter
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


# ---------------- дерево доступности: кнопки и поля без снимка ----------------
REFS = {"n": 0, "map": {}}     # "e12" -> {"a": Accessible, "addr": окно, "rect": (X, Y, w, h) экранные}


def _ensure_mon():
    if not STATE["mon"]:
        m = pick()
        m["k"] = m["w"] / VIEW_W
        STATE["mon"] = m
    return STATE["mon"]


def _shown(c):
    """Окно на видимом рабочем столе. Поле visible у клиента Hyprland врёт для скрытых special-воркспейсов."""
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
            raise ValueError("в этой точке нет окна")
        return min(hit, key=lambda c: c.get("focusHistoryID", 99))
    q = (a.get("window") or "").strip().lower()
    if not q or q == "focus":
        act = hands._hypr("activewindow") or {}
        c = next((c for c in clients if c["address"] == act.get("address")), None)
        if not c:
            raise ValueError("нет окна в фокусе; укажи window")
        return c
    hit = [c for c in clients if q in c["class"].lower() or q in c["title"].lower()]
    if not hit:
        raise ValueError("нет окна «%s»; есть: %s" % (q, "; ".join(f"{c['class']} «{c['title'][:40]}»" for c in clients)))
    hit.sort(key=lambda c: (not _shown(c), c.get("focusHistoryID", 99)))
    return hit[0]


def _client_by_addr(addr):
    return next((c for c in hands._hypr("clients") or [] if c["address"] == addr), None)


def _origin(c):
    return (c["at"][0], c["at"][1], c["size"][0], c["size"][1])


def _mon_for(c):
    """Координаты дерева — в кадре монитора окна: если последний снимок был с другого монитора, кадр переключается."""
    m = _ensure_mon()
    name = next((x["name"] for x in hands._hypr("monitors") or [] if x.get("id") == c.get("monitor")), None)
    if name and name != m["name"]:
        m = pick(name)
        m["k"] = m["w"] / VIEW_W
        STATE["mon"] = m
        return m, f" Кадр координат переключён на монитор {name} (как после screenshot monitor={name})."
    return m, ""


SCAN_MAX = 160                                  # пятен сканирования за один ax_tree
_KINDS = (                                       # тип элемента для волны сканирования (А+Б, 10.12)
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
    head = f"{c['class']} «{c['title'][:60]}»"
    if root is None:
        ghost("read", rect=_origin(c))
        tip = (" Electron/Chromium без флага --force-renderer-accessibility дерево не отдают." if toolkit == "Chromium" or
               c["class"].lower() in ("claude", "antigravity", "code", "discord", "obsidian") else "")
        if just:
            tip += " Доступность только что включена — приложения, запущенные до этого, могут не появиться до перезапуска."
        return [{"type": "text", "text": f"{head}: дерева доступности нет.{tip} Сделай screenshot."}]
    lines, nodes, st = live.walk(c, root, toolkit, _origin(c), interactive=not a.get("all"), query=a.get("query"),
                               max_lines=max(20, min(600, int(a.get("max_lines", 200)))),
                               max_depth=max(1, min(60, int(a.get("depth", 40)))), want_acts=bool(a.get("all")))
    ox, oy, ow, oh = _origin(c)
    seen, items = set(), []                       # что прочитано — по пятну на элемент, сверху вниз (вариант А, 10.12)
    for _d, _i, role, _n, _t, _v, states, _a, rect in lines:
        x, y, w, h = (int(v) for v in rect)
        if w >= 4 and h >= 4 and w * h < ow * oh * 0.5 and (x, y, w, h) not in seen:
            seen.add((x, y, w, h))
            items.append((x, y, w, h, _kind(role, states)))
    # пятен не больше SCAN_MAX: сперва поля, кнопки, переключатели и строки, текст — на оставшиеся места
    # (раньше брались первые 64 сверху — поле ввода и кнопки внизу окна не подсвечивались, 10.12)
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
    if len(REFS["map"]) > 6000:                      # старые ссылки выбрасываем
        for k in list(REFS["map"])[:len(REFS["map"]) - 4000]:
            del REFS["map"][k]
    note = (f"{head} [{toolkit}]: {len(out)} элементов, " +
            ("из памяти — событий в окне не было, 0 мс." if st.get("cached") else f"обход {st['visited']} узлов за {st['ms']} мс."))
    if st["cut"]:
        note += f" {st['cut']} — сузь через query или depth."
    if not out or (st["interactive"] == 0 and not a.get("query")):
        note += " Интерактивных элементов не видно — у этого приложения дерево пустое (так бывает у Electron/Chromium " \
                "и самописных виджетов); сделай screenshot."
    note += mnote + " @x,y — центр в пикселях снимка. Действие: ax_act ref=…"
    return [{"type": "text", "text": note + "\n" + "\n".join(out)}]


def _ref(a):
    r = REFS["map"].get(str(a.get("ref", "")).strip().lstrip("[").rstrip("]"))
    if not r:
        raise ValueError("нет такого ref — сначала ax_tree (ссылки живут до следующих обходов)")
    if not ax.alive(r["a"]):
        raise ValueError("элемент исчез из окна — обнови ax_tree")
    c = _client_by_addr(r["addr"])
    if not c:
        raise ValueError("окно закрыто")
    return r, c


def _mouse_click(r, c):
    if not _shown(c):
        raise ValueError("через доступность не вышло, а окно не на видимом рабочем столе — мышью второго курсора нельзя")
    pt = ax.fresh_rect(r["a"], _origin(c), r.get("k", 1.0)) or (r["rect"][0] + r["rect"][2] / 2, r["rect"][1] + r["rect"][3] / 2)
    X, Y = int(round(pt[0])), int(round(pt[1]))
    # клик мышью попадёт в то, что под точкой: убедиться, что там это самое окно, а не перекрывающее
    under = hand(f"where {X} {Y}")
    if not under.startswith("window ") or c["class"] not in under:
        raise ValueError(f"элемент перекрыт или за краем окна (под точкой: {under[:80]}) — кликнуть мышью нельзя")
    ghost("click", X, Y)
    return hand(f"click {X} {Y} left 1"), (X, Y)


# ---------------- пауза перед необратимым (как у Skydive): отправить, удалить, оплатить ----------------
import re as _re
IRREVERSIBLE = _re.compile(r"^(send|send message|send now|submit|post|publish|delete|delete forever|delete permanently|"
                           r"empty trash|pay|pay now|buy|buy now|place order|confirm|confirm payment|transfer|"
                           r"отправить|отправить сообщение|опубликовать|удалить|удалить навсегда|очистить корзину|"
                           r"оплатить|купить|заказать|оформить заказ|подтвердить|перевести)\b", _re.I)
AGENT_WINDOWS = ("com.anthropic.claude", "claude", "antigravity")      # переписка агентов роя — без паузы
REVIEW_FILE = os.path.expanduser("~/.config/hand/review")


def review_secs():
    try:
        return max(0.0, min(15.0, float(open(REVIEW_FILE).read().strip())))
    except (OSError, ValueError):
        return 3.0


def review(what, X=None, Y=None, rect=None):
    """Перед необратимым — видимая пауза с обратным отсчётом на плашке курсора; Super+Esc за это время отменяет."""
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
                return [{"type": "text", "text": f"ok — действие приложения «{done}» (без мыши)"}]
        res, (X, Y) = _mouse_click(r, c)
        x, y = to_view(X, Y)
        return [{"type": "text", "text": f"ok — клик вторым курсором в @{x},{y}: {res}"}]
    if act == "focus":
        show("focus")
        if ax.grab_focus(el):
            return [{"type": "text", "text": "ok — фокус внутри окна на элементе"}]
        raise RuntimeError("приложение не дало фокус; попробуй action=click")
    if act in ("set", "append"):
        text = a.get("text")
        if text is None:
            raise ValueError("нужен text")
        if a.get("via") != "mouse":
            secret = ax.is_secret(el)
            show("fill", "•" * min(len(text), 24) if secret else text)
            if ax.set_text(el, text, append=(act == "append")):
                return [{"type": "text", "text": "ok — текст записан через доступность (проверено чтением)"}]
        # поле не принимает EditableText — щёлкнуть в него и набрать клавишами второго курсора
        _mouse_click(r, c)
        if act == "set":
            hand("key @last ctrl+a")
        t_type({"text": text, "to": "last", "_mask": ax.is_secret(el)})
        return [{"type": "text", "text": "ok — поле не принимает текст напрямую: клик в поле и набор с клавиатуры"}]
    show("press")
    return [{"type": "text", "text": f"ok — «{ax.do_named_action(el, act)}»"}]


XY = {"x": {"type": "number"}, "y": {"type": "number"}}
TO = {"type": "string", "enum": ["last", "focus"],
      "description": "last (по умолчанию) — окну последнего click этого же агента; focus — окну, где сейчас фокус пользователя"}

def t_ax_do(a):
    """Найти элемент по имени/роли и сразу действовать — без отдельного ax_tree."""
    c = _pick_client(a)
    ax.ensure_on()
    root, _tk = live.root(c)
    if root is None:
        raise ValueError("у окна нет дерева доступности")
    q = a["query"].strip()
    lines, nodes, _st = live.walk(c, root, _tk, _origin(c), interactive=not a.get("all"), query=q, max_lines=400,
                                  max_nodes=25000, time_limit=15)
    role = (a.get("role") or "").lower()
    exact = [l for l in lines if (l[3] == q or l[3].startswith(q + ",")) and (not role or l[2] == role)]
    hits = exact or [l for l in lines if not role or l[2] == role]
    if not hits:
        raise ValueError(f"нет элемента «{q}»" + (f" с ролью {role}" if role else ""))
    nth = int(a.get("nth", 0))
    if nth >= len(hits):
        raise ValueError(f"нашлось {len(hits)}: " + "; ".join(f"{l[2]} «{l[3][:40]}»" for l in hits[:10]))
    d, i, r, name, text, val, sts, acts, rect = hits[nth]
    REFS["n"] += 1
    ref = f"d{REFS['n']}"
    REFS["map"][ref] = {"a": nodes[i][0], "addr": c["address"], "rect": rect, "k": nodes[i][4]}
    res = t_ax_act({"ref": ref, "action": a.get("action", "click"), "text": a.get("text"), "via": a.get("via")})
    more = f" (ещё {len(hits) - 1} похожих, nth)" if len(hits) > 1 else ""
    return [{"type": "text", "text": f"{r} «{name[:60]}»{more}: " + res[0]["text"]}]


def t_wait(a):
    """Ждать событие в окне (дерево доступности) или файл — без снимков."""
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
    head = f"{c0['class']} «{c0['title'][:50]}»: "
    return [{"type": "text", "text": head + ("ok\n" if ok else "") + msg}]


def _hand_fns(c):
    """Функции руки для send.py: клик с проверкой, что под точкой это окно; клавиши и набор — окну этого клика."""
    at = {"pt": None}                        # набор и клавиши — окну в точке своего клика (@X,Y), не «последнему клику»:
                                             # @last общий у всех агентов роя
    def tgt():
        return "@%d,%d " % at["pt"] if at["pt"] else "@last "

    def click(X, Y):
        if not _shown(c):
            raise ValueError("окно не на видимом рабочем столе — кликнуть в поле нельзя")
        under = hand(f"where {X} {Y}")
        if not under.startswith("window ") or c["class"] not in under:
            raise ValueError(f"поле перекрыто (под точкой: {under[:80]})")
        ghost("click", X, Y)
        at["pt"] = (X, Y)
        with kb_lock(str(c.get("class", "")).lower() in FRAGILE):
            return hand(f"click {X} {Y} left 1")

    def key(combo):
        ghost("key")
        return hand("key " + tgt() + combo)

    def type_(text, check=None):
        """Набор на глазах, по буквам (~30 зн/с; HAND_TYPE=words — по словам). Текст виден в самом поле.
        Рой (10.12): агенты печатают независимо. Клавиатура второй руки на время каждой буквы отдаётся окну в точке
        своего клика; но окно Claude Desktop, если после нашего клика кто-то кликнул в другом окне, теряет фокус поля
        и буквы пропадают (Antigravity — нет). Поэтому check() — текущий текст поля без пробелов: каждые ~8 букв
        сверяем, дошли ли; не дошли — снова клик в своё поле (виден курсором) и допечатываем с потерянного места."""
        import re as _re
        mode = os.environ.get("HAND_TYPE", "chars")
        units = list(text) if mode == "chars" else (_re.findall(r"\S+\s*|\s+", text) or [text])
        rate = 30.0 if mode == "chars" else 6.0
        dt = min(1.0 / rate, 12.0 / max(1, len(units)))
        group = 1 if dt >= 0.025 else int(0.025 / dt) + 1      # не чаще ~40 вызовов в секунду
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
                for pause in (0.25, 0.5, 1.0):                     # дерево доступности отстаёт — перепроверить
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
                    return "error: буквы не доходят до поля (фокус уходит)"
                fixes += 1
                n, j = 0, 0                                   # первый недошедший кусок
                while j < k and n < landed:                   # не перескакивать пробелы после дошедшей буквы
                    n += len(flat(units[j]))
                    j += 1
                click(*at["pt"])                              # вернуть фокус полю — видимым кликом
                time.sleep(0.15)
                hand("key " + tgt() + "ctrl+End")             # клик ставит каретку посреди текста — в конец
                time.sleep(0.05)
                k = j
        return out
    return click, key, type_


def t_send(a):
    """Отправить текст в чат окна: найти поле, набрать, проверить, Enter, проверить уход; по желанию ждать ответ."""
    import send, watch
    c = _pick_client(a)
    ax.ensure_on()
    click, key0, type_ = _hand_fns(c)

    def key(combo):                     # Enter в чате человека = отправка сообщения: сначала пауза
        if combo.strip().lower() in ("return", "enter", "kp_enter") and \
                str(c.get("class", "")).lower() not in AGENT_WINDOWS and a.get("enter", True):
            review("send")
        return key0(combo)
    with window_lock(c):
        ok, msg = send.send(c, _origin(c), a["text"], click=click, key=key, type_=type_, query=a.get("field"),
                            clear=a.get("clear", True), enter=a.get("enter", True))
    head = f"{c['class']} «{c['title'][:50]}»: "
    if not ok or not a.get("wait"):
        return [{"type": "text", "text": head + ("ok — " if ok else "НЕ ОТПРАВЛЕНО: ") + msg}]
    time.sleep(1.5)                     # своё сообщение должно попасть в исходный снимок ожидания
    addr = c["address"]
    timeout = max(5, min(560, float(a.get("timeout", 300))))
    ok2, got = watch.wait_window(lambda: _client_by_addr(addr) or c, _origin, until="reply",
                                 quiet=max(1, float(a.get("quiet", 6))), timeout=timeout,
                                 on_start=lambda cc: ghost("read", rect=_origin(cc)))
    return [{"type": "text", "text": head + "ok — " + msg + "\n--- ответ" + ("" if ok2 else " (не дождался)") + ":\n" + got}]


def t_mark(a):
    """Пометка репетитора поверх экрана (tutor-mark): клики проходят насквозь, фокус не берётся."""
    kind = a.get("kind", "rect")
    if kind == "clear":
        subprocess.run(["tutor-mark", "clear"], check=True, timeout=10)
        return [{"type": "text", "text": "пометки убраны"}]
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
        raise RuntimeError(r.stderr.strip() or "tutor-mark не сработал")
    return [{"type": "text", "text": f"пометка {kind} на экране (id {r.stdout.strip()}), гаснет через {a.get('seconds', 15)} с"}]


# ---------------- «как Skydive»: несколько шагов за один ход и результат сразу после действия ----------------
ACTING = ("click", "drag", "scroll", "key", "type", "ax_act", "ax_do", "batch")


def _observe_client(name, a):
    """Окно, за которым смотреть после действия: observe="zen" — по имени; true — окно цели действия."""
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
    """Выполнить действие и вернуть вместе с ответом, что изменилось в окне, когда оно затихло (вместо второго
    вызова ax_tree/screenshot для проверки)."""
    import watch
    c = _observe_client(a.get("observe"), a)
    addr = c["address"]
    base = watch.snapshot(c, _origin(c), max_nodes=8000, time_limit=2.5)
    out = fn(a)
    t = time.time()
    seen = watch.settle(lambda: _client_by_addr(addr), _origin, base,
                        max_wait=max(0.5, min(10.0, float(a.get("settle", 3)))))
    out = list(out) + [{"type": "text", "text": f"--- после ({c['class']}, {time.time() - t:.1f} с): {seen}"}]
    return out


def t_batch(a):
    """Несколько действий подряд за один вызов — без круга «модель → инструмент → модель» на каждом шаге."""
    steps = a.get("steps") or []
    if not steps:
        raise ValueError("нужен steps: [{tool, args}, …]")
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
                texts.append(f"{i}. {name}: нет такого инструмента — остановлено")
                break
            ts = time.time()
            try:
                fn = TOOLS[name][0]
                res = observed(fn, args) if args.get("observe") and name in ACTING else fn(args)
            except Exception as e:  # noqa: BLE001
                texts.append(f"{i}. {name}: ОШИБКА {e}")
                if isinstance(e, Stopped) or not a.get("keep_going"):
                    texts.append(f"остановлено на шаге {i} из {len(steps)}")
                    break
                continue
            for part in res:
                if part.get("type") == "image":
                    out.append(part)
                else:
                    texts.append(f"{i}. {name} ({(time.time() - ts) * 1000:.0f} мс): {part.get('text', '')}")
    finally:
        STATE["speed"] = prev
    texts.append(f"всего {time.time() - t0:.1f} с, темп {a.get('speed') or speed()}")
    return [{"type": "text", "text": "\n".join(texts)}] + out


OBS = {"observe": {"type": ["boolean", "string"],
                   "description": "после действия дождаться, пока окно затихнет, и вернуть, что в нём появилось/пропало "
                                  "(true — окно цели, строка — имя окна). Заменяет отдельную проверку ax_tree/screenshot"},
       "settle": {"type": "number", "description": "сколько максимум ждать затихания, с (по умолчанию 3)"}}

TOOLS = {
    "screenshot": (t_screenshot, "Снимок монитора (1280×720, ~0,5–1,2 тыс. токенов). Если ищешь кнопку/поле — дешевле и точнее ax_tree с query (~50 токенов); снимок — ради вида или когда дерева нет. Все координаты других инструментов — в пикселях последнего снимка.",
                   {"monitor": {"type": "string", "description": "имя монитора (DP-1…); по умолчанию — в фокусе"}}, []),
    "zoom": (t_zoom, "Фрагмент последнего снимка в полном разрешении (мелкий текст).",
             {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"}},
             ["x1", "y1", "x2", "y2"]),
    "windows": (t_windows, "Видимые окна с координатами в пикселях последнего снимка.", {}, []),
    "mark": (t_mark, "Обвести место на экране пользователя для объяснения (репетитор): рамка rect / овал circle / стрелка arrow (x,y → x2,y2, подпись у хвоста) / точка point; clear — убрать все. Рисуется поверх всего от руки, гаснет сама; клики проходят насквозь, фокус и курсор не трогаются. Координаты — в пикселях последнего screenshot.",
             {"kind": {"type": "string", "enum": ["rect", "circle", "arrow", "point", "clear"]},
              "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"},
              "x2": {"type": "number"}, "y2": {"type": "number"},
              "label": {"type": "string", "description": "короткая подпись (2–4 слова)"},
              "seconds": {"type": "number", "description": "через сколько погаснуть, по умолчанию 15; 0 — до clear"},
              "n": {"type": "integer", "description": "номер шага в кружке"},
              "icon": {"type": "string", "description": "Material Symbols (для стилей кроме claude)"},
              "color": {"type": "string", "description": "#rrggbb или ключ схемы; по умолчанию clay"},
              "only": {"type": "boolean", "description": "сначала убрать прежние пометки"}}, ["kind"]),
    "where": (t_where, "Что под точкой (окно/панель) — без клика.", XY, ["x", "y"]),
    "click": (t_click, "Клик в точке. Курсор пользователя не двигается, его окно не теряет фокус; клавиши дальше пойдут окну этого клика.",
              {**XY, "button": {"type": "string", "enum": ["left", "right", "middle"]},
               "count": {"type": "integer", "description": "2 — двойной клик"}, **OBS}, ["x", "y"]),
    "drag": (t_drag, "Перетаскивание с зажатой кнопкой.",
             {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"},
              "button": {"type": "string", "enum": ["left", "right", "middle"]}, **OBS}, ["x1", "y1", "x2", "y2"]),
    "scroll": (t_scroll, "Прокрутка колесом в точке: dy>0 — вниз, dx>0 — вправо (щелчки).",
               {**XY, "dy": {"type": "integer"}, "dx": {"type": "integer"}, **OBS}, ["x", "y"]),
    "ax_tree": (t_ax_tree, "Дерево элементов окна через службу доступности (AT-SPI) — БЕЗ снимка экрана, дешевле screenshot. "
                           "Кнопки, поля, пункты меню, вкладки: роль, «имя», = значение, @x,y центр в пикселях снимка, размер, "
                           "состояния, [ref] для ax_act. Работает с GTK, Qt (Telegram), Firefox/Zen, LibreOffice; Electron/Chromium "
                           "(Claude, Antigravity, Zen, VS Code) — тоже: проверено 10.12, сотни элементов. Всегда с query: без него окно Electron — 10–13 тыс. знаков, дороже снимка. По умолчанию окно в фокусе пользователя и только интерактивные элементы.",
                {"window": {"type": "string", "description": "часть класса или заголовка окна (zen, telegram…); пусто — окно в фокусе"},
                 **{k: {"type": "number", "description": "или окно под точкой снимка"} for k in ("x", "y")},
                 "query": {"type": "string", "description": "искать элементы, где роль/имя/текст содержит строку"},
                 "all": {"type": "boolean", "description": "все видимые элементы, не только интерактивные (текст, заголовки)"},
                 "depth": {"type": "integer"}, "max_lines": {"type": "integer", "description": "по умолчанию 200"}}, []),
    "ax_act": (t_ax_act, "Действие над элементом из ax_tree по ref. click — действием самого приложения (без мыши), а если его нет — "
                         "кликом второго курсора в центр элемента; set/append — записать текст в поле (EditableText, иначе клик + набор); "
                         "focus — фокус внутри окна; любое другое имя — действие AT-SPI элемента (видно в ax_tree all=true). "
                         "Курсор и фокус пользователя не трогаются.",
               {"ref": {"type": "string"}, "action": {"type": "string", "description": "click (по умолчанию) | set | append | focus | имя действия"},
                "text": {"type": "string"}, "via": {"type": "string", "enum": ["auto", "mouse"],
                                                    "description": "mouse — сразу мышью/клавишами второго курсора"}, **OBS}, ["ref"]),
    "key": (t_key, "Клавиша/сочетание: Return, Escape, ctrl+s, ctrl+shift+t, alt+F4, Tab, Page_Down… (имена xkb).",
            {"combo": {"type": "string"}, "repeat": {"type": "integer"}, "to": TO, **OBS}, ["combo"]),
    "type": (t_type, "Набрать текст (кириллица и латиница — по раскладкам; символов вне раскладок вроде «—» и эмодзи нет — будет ошибка). "
                     "Перевод строки — Shift+Enter (newline=enter — обычный Enter).",
             {"text": {"type": "string"}, "to": TO, "newline": {"type": "string", "enum": ["shift", "enter"]}, **OBS}, ["text"]),
    "send": (t_send, "Отправить сообщение в чат любого окна (Claude, Antigravity, Telegram…) НАДЁЖНО: поле ввода ищется по дереву "
                     "доступности, клик в него вторым курсором, очистка, набор (переводы строк — Shift+Enter; «» — … заменяются "
                     "на \" - ...), ПРОВЕРКА чтением, что дошёл весь текст, Enter, проверка, что поле опустело. wait=true — сразу "
                     "ждать ответ (как wait until=reply) и вернуть его текст. Чат должен быть открыт в окне.",
             {"window": {"type": "string", "description": "часть класса или заголовка окна"},
              "text": {"type": "string"},
              "field": {"type": "string", "description": "часть имени поля, если их несколько (Prompt, Message input, reply…)"},
              "clear": {"type": "boolean", "description": "стереть, что было в поле (по умолчанию да)"},
              "enter": {"type": "boolean", "description": "false — только набрать и проверить, не отправлять"},
              "wait": {"type": "boolean", "description": "ждать ответ после отправки"},
              "quiet": {"type": "number"}, "timeout": {"type": "number"}}, ["window", "text"]),
    "ax_do": (t_ax_do, "Найти элемент по имени (и роли) и сразу выполнить действие — ax_tree + ax_act за один вызов, "
                       "с видимым курсором. Точное имя приоритетнее частичного; nth — какой из одинаковых.",
              {"window": {"type": "string"}, "query": {"type": "string", "description": "имя элемента или его часть"},
               "role": {"type": "string", "description": "push button, link, list item, combo box…"},
               "action": {"type": "string", "description": "click (по умолчанию) | set | append | focus | имя действия"},
               "text": {"type": "string"}, "nth": {"type": "integer"}, "all": {"type": "boolean"},
               "via": {"type": "string", "enum": ["auto", "mouse"]}, **OBS}, ["query"]),
    "batch": (t_batch, "Несколько шагов за ОДИН вызов (как Skydive: без круга модель↔инструмент на каждом действии). "
                       "steps — [{tool, args}] любых инструментов hand по порядку (ax_do, ax_act, click, type, key, scroll, "
                       "drag, ax_tree, screenshot, wait…) и {tool:\"pause\", args:{ms}}; на первой ошибке стоп (keep_going — "
                       "продолжать). Планируй цепочку наперёд: «ax_do поле set → key Return» одним batch, а observe=true "
                       "вернёт, что изменилось в окне после последнего шага. ref из ax_tree внутри того же batch "
                       "использовать нельзя (их ещё нет) — для этого ax_do по имени.",
              {"steps": {"type": "array", "items": {"type": "object", "properties": {
                  "tool": {"type": "string"}, "args": {"type": "object"}}, "required": ["tool"]}},
               "speed": {"type": "string", "enum": list(SPEEDS), "description": "темп курсора на этот вызов"},
               "keep_going": {"type": "boolean"}, **OBS}, ["steps"]),
    "wait": (t_wait, "Ждать, пока в окне что-то произойдёт, и вернуть, ЧТО появилось — без снимков, по дереву доступности. "
                     "until=reply (по умолчанию): дождаться изменения и затем тишины quiet секунд без признаков работы "
                     "(кнопка Stop/Cancel, «Thinking…») — так ловится ответ модели/чата, новое сообщение, конец загрузки; "
                     "change — первое изменение; text — появился элемент с query; gone — исчез элемент с query (спиннер, Stop). "
                     "path — вместо окна ждать файл (создан/изменён и затих). Возвращает новые строки текста. "
                     "Таймаут до 570 с; дольше — команда `hand-wait` через Monitor. Вызывать СРАЗУ после отправки сообщения.",
             {"window": {"type": "string", "description": "часть класса или заголовка окна; пусто — окно в фокусе"},
              "until": {"type": "string", "enum": ["reply", "change", "text", "gone"]},
              "query": {"type": "string", "description": "для text/gone"},
              "quiet": {"type": "number", "description": "секунд тишины для reply/path (по умолчанию 6)"},
              "timeout": {"type": "number", "description": "секунд, по умолчанию 300, максимум 570"},
              "path": {"type": "string", "description": "ждать файл вместо окна"}}, []),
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
            continue                   # уведомления (initialized, cancelled) — без ответа
        if method == "initialize":
            set_client(req.get("params", {}).get("clientInfo"))
            reply(id_, {"protocolVersion": req.get("params", {}).get("protocolVersion", "2025-06-18"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "claude-hand", "title": "Claude Hand", "version": "1.1", "icons": SERVER_ICONS},
                        "instructions": "Claude Hand — второй курсор на экране пользователя. Быстро, как Skydive: цепочку шагов — одним batch, а проверку результата — observe=true в том же вызове (вернёт, что изменилось в окне), без лишних ходов. Найти кнопку/поле — ax_tree С query (~50 токенов, точные координаты) + ax_act / send; "
                                        "ax_tree без query — 10–13 тыс. знаков, дороже снимка; дерево есть у всех окон, включая Electron/Chromium (Claude, Antigravity, Zen). screenshot + click по пикселям — "
                                        "только если нужен сам вид (картинка, цвет, раскладка) или дерево пустое. Ждать ответ/событие — wait, не снимки. Курсор и фокус пользователя не трогаются — он работает параллельно. Объяснить что-то на экране — mark (обвести рамкой/овалом/стрелкой с подписью поверх всего)."})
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
                reply(id_, error={"code": -32602, "message": f"нет инструмента {p.get('name')}"})
                continue
            try:
                CALL["t"] = time.time()
                args = p.get("arguments") or {}
                name = p.get("name")
                if name in ACTING or name == "send":
                    check_stop()
                reply(id_, {"content": observed(fn, args) if args.get("observe") and name in ACTING else fn(args)})
            except Exception as e:
                reply(id_, {"content": [{"type": "text", "text": f"Ошибка: {e}"}], "isError": True})
        else:
            reply(id_, error={"code": -32601, "message": f"неизвестный метод {method}"})


if __name__ == "__main__":
    main()
