"""Ожидание событий в окне через дерево доступности — без скриншотов.

Снимок окна = упорядоченный список (роль, текст) всех видимых узлов. Ожидание сравнивает
снимки с исходным и возвращает то, что ПОЯВИЛОСЬ (и что пропало).

Режимы (until):
  reply   — (по умолчанию) дождаться изменения, а потом тишины `quiet` секунд без признаков
            работы (кнопка Stop/Cancel, «Thinking…», «Generating…»). Так ловится ответ модели,
            новое сообщение, конец загрузки — что угодно, что приходит потоком и затихает.
  change  — первое любое изменение.
  text    — появился узел, содержащий `query`.
  gone    — исчез последний узел, содержащий `query` (спиннер, «Загрузка…», кнопка Stop).
Источник path= вместо окна: файл появился/изменился и не менялся `quiet` секунд.

Используется MCP-инструментом hand `wait` и командой `hand-wait` (для долгих ожиданий через Monitor).
"""
import os, re, time
from collections import Counter

import ax
import live

TEXTY = ("static", "paragraph", "heading", "list item", "label", "cell", "table cell", "text", "link",
         "push button", "button", "toggle button", "menu item", "page tab", "document web", "frame",
         "entry", "section", "article", "status bar", "alert", "notification", "tool tip")
# шум, который меняется сам по себе: относительное время, часы, секундомеры
NOISE = re.compile(r"^(\d+\s?(s|m|h|d|с|сек|мин|ч)\.?( ago| назад)?|now|just now|только что|"
                   r"\d{1,2}:\d{2}(:\d{2})?( ?[AP]M)?|\w+day, \w+ \d+, \d{4} at .*|"
                   r"(Worked|Thought|Работал|Думал) for \d+.*|\d+%|[​￼⏎\s]*)$", re.I)
BUSY_BUTTONS = {"stop", "stop response", "stop generating", "cancel", "cancel generation", "остановить", "стоп"}
BUSY_TEXT = re.compile(r"^(thinking|generating|working|typing|loading|думаю|печатает|генерирую|загрузка)\b.*(…|\.\.\.)?$", re.I)


def snapshot(client, origin, max_nodes=25000, time_limit=20):
    root, tk = live.root(client)
    if root is None:
        return None
    lines, _nodes, _st = live.walk(client, root, tk, origin, interactive=False, max_lines=8000, max_nodes=max_nodes,
                                   time_limit=time_limit, want_acts=False)
    out = []
    for d, i, role, name, text, val, sts, acts, rect in lines:
        s = " ".join((text or val or name or "").split())
        if s and not NOISE.match(s):
            out.append((role, s))
    return out


def busy(snap):
    for role, s in snap:
        low = s.lower()
        if "button" in role and low in BUSY_BUTTONS:
            return s
        if BUSY_TEXT.match(s) and len(s) < 40:
            return s
    return None


def diff(base, cur):
    """Что появилось и что пропало (мультимножества, порядок появившегося — как в окне)."""
    b, c = Counter(base), Counter(cur)
    added, left = [], c - b
    for x in cur:
        if left[x] > 0:
            added.append(x)
            left[x] -= 1
    gone = list((b - c).elements())
    return added, gone


def _fmt(added, gone, limit):
    seen, out = set(), []
    for role, s in added:
        if s in seen:           # Chromium дублирует: paragraph = static с тем же текстом
            continue
        seen.add(s)
        out.append(s)
    text = "\n".join(out)
    if len(text) > limit:
        text = text[:limit] + f"\n… (+{len(text) - limit} симв.)"
    tail = f"\n[пропало узлов: {len(gone)}]" if gone else ""
    return text + tail


def wait_window(get_client, origin_of, until="reply", query=None, quiet=6.0, timeout=300.0, poll=1.5,
                limit=6000, on_start=None):
    c = get_client()
    base = snapshot(c, origin_of(c))
    if base is None:
        return False, "у окна нет дерева доступности — ждать по нему нельзя (Electron без --force-renderer-accessibility?)"
    if on_start:
        on_start(c)
    q = (query or "").lower()
    if until in ("text", "gone") and not q:
        return False, "для until=text/gone нужен query"
    if until == "text" and any(q in s.lower() for _r, s in base):
        return True, "уже есть: " + next(s for _r, s in base if q in s.lower())
    t0 = time.time()
    last, last_change, changed = base, None, False
    while time.time() - t0 < timeout:
        time.sleep(poll)
        c = get_client() or c
        cur = snapshot(c, origin_of(c))
        if cur is None:
            continue
        if cur != last:
            last, last_change = cur, time.time()
            if cur != base:
                changed = True
        if until == "change" and changed:
            a, g = diff(base, cur)
            return True, _fmt(a, g, limit)
        if until == "text":
            hit = next((s for _r, s in cur if q in s.lower()), None)
            if hit:
                return True, "появилось: " + hit
        if until == "gone" and not any(q in s.lower() for _r, s in cur):
            return True, f"«{query}» больше нет"
        if until == "reply" and changed and time.time() - last_change >= quiet and not busy(cur):
            a, g = diff(base, cur)
            if a or g:
                return True, _fmt(a, g, limit)
    a, g = diff(base, last)
    state = busy(last)
    return False, (f"таймаут {int(timeout)} с" + (f", ещё идёт работа («{state}»)" if state else "") +
                   (", изменений нет" if not changed else ". Что успело появиться:\n" + _fmt(a, g, limit)))


def settle(get_client, origin_of, base, max_wait=3.0, quiet=0.45, poll=0.15, limit=1500):
    """«Сделал — сразу увидел» (как у Skydive): после действия дождаться, пока окно затихнет (quiet с без изменений,
    не дольше max_wait), и вернуть, что появилось/пропало относительно base. Без отдельного вызова проверки."""
    t0 = time.time()
    c0 = get_client()
    if c0:                                       # GTK/Qt/Gecko: затишье — по событиям, потом один снимок
        _r, tk = live.root(c0)
        if live.quiet_by_events(c0, tk, t0, quiet=min(quiet, 0.3), max_wait=max_wait) is not None:
            last = snapshot(c0, origin_of(c0), max_nodes=8000, time_limit=2.5) if get_client() else None
            if last is None:
                return "окно закрылось или без дерева"
            if base and not last:
                return "окно закрылось"
            a, g = diff(base or [], last)
            if not a and not g:
                return "в окне ничего не изменилось"
            return _fmt(a, g, limit)
    last, last_change = None, time.time()
    while True:
        c = get_client()
        cur = snapshot(c, origin_of(c), max_nodes=8000, time_limit=2.5) if c else None
        if cur is not None and cur != last:
            last, last_change = cur, time.time()
        now = time.time()
        # «занятость» (Stop/Cancel) тут не держит: кнопка Cancel бывает в окне всегда, а ответ модели ждут через wait
        if last is not None and now - last_change >= quiet or now - t0 >= max_wait:
            break
        time.sleep(poll)
    if last is None:
        return "окно закрылось или без дерева"
    a, g = diff(base or [], last)
    if not get_client() or (base and not last):
        return "окно закрылось"
    if not a and not g:
        return "в окне ничего не изменилось" + (f" (ещё идёт: «{busy(last)}»)" if busy(last) else "")
    return _fmt(a, g, limit) + (f"\n[ещё идёт: «{busy(last)}»]" if busy(last) else "")


def wait_path(path, quiet=10.0, timeout=300.0, poll=2.0):
    path = os.path.expanduser(path)
    m0 = os.path.getmtime(path) if os.path.exists(path) else None
    t0, last, stable_since = time.time(), m0, None
    while time.time() - t0 < timeout:
        time.sleep(poll)
        m = os.path.getmtime(path) if os.path.exists(path) else None
        if m != last:
            last, stable_since = m, time.time()
        if m is not None and m != m0 and stable_since and time.time() - stable_since >= quiet:
            return True, f"{path}: готов ({os.path.getsize(path)} байт)"
    return False, f"таймаут {int(timeout)} с: {path} " + ("не появился" if last is None else "не дописан/не менялся")
