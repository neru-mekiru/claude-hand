"""Надёжная отправка текста в чат любого окна — без снимков.

Шаги: найти поле ввода по дереву доступности → кликнуть в него вторым курсором (клавиатура окна
уходит руке, фокус пользователя не трогается) → очистить → набрать → ПРОВЕРИТЬ чтением, что в поле
дошёл весь текст (хвост) → Enter → проверить, что поле опустело (сообщение ушло) → по желанию ждать ответ.

Набор идёт раскладками (плагин akari-hand). Типографские знаки, которых в раскладках нет, заменяются
(«» → "", — → -, … → ...); оставшиеся неизвестные символы — ошибка ДО набора, ничего не печатается.

Используется MCP-инструментом hand `send` и командой `hand-send`.
"""
import re, time

import ax

# поля ввода чатов: роль + имя. Имя — подсказка, решает editable.
FIELD_ROLES = ("entry", "combo box", "paragraph", "text", "section", "document text", "terminal")
CHATTY = re.compile(r"prompt|message|reply|write|ask|chat|type|сообщ|напиш|ответ|спрос|введите", re.I)

TYPO = {"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "‘": "'", "’": "'", "‚": "'",
        "—": "-", "–": "-", "−": "-", "‑": "-", "…": "...", " ": " ", " ": " ", " ": " ",
        "×": "x", "→": "->", "←": "<-", "≤": "<=", "≥": ">=", "≈": "~", "•": "-", "·": "-", "\t": "    "}


def normalize(text):
    return "".join(TYPO.get(ch, ch) for ch in text).replace("\r\n", "\n")


def _flat(s):
    """Сравнение без учёта пробелов/переводов строк (поле может показывать ⏎, ￼, двойные пробелы)."""
    s = re.sub(r"(?m)^([ \t]*)[•◦▪‣*](?=[ \t])", r"\1-", s or "")   # маркер списка редактора «•» = набранный «-»
    s = re.sub(r"(?m)^(\d+\.|-)[ \t]+(?=\1)", "", s)               # и «2. 2.», если редактор всё же задвоил
    return re.sub(r"[\s⏎￼​]+", "", s)


def field_text(a, limit=200000):
    """Весь текст поля. По правилам AT-SPI «￼» в тексте узла — место вложенного объекта: k-й «￼» = k-й ребёнок
    (так Chromium отдаёт поле из нескольких абзацев). Раскрываем рекурсивно."""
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
            if not t and kids and depth < 8:          # контейнер без своего текста
                return "\n".join(x for x in (expand(c, depth + 1) for c in kids if c is not None) if x)
            return t
        except Exception:
            return ""
    return expand(a)


def find_field(client, origin, query=None):
    """Поле ввода окна. Возвращает (accessible, rect, описание) или бросает ValueError со списком полей."""
    root, _ = ax.find_root(client)
    if root is None:
        raise ValueError("у окна нет дерева доступности (Electron без --force-renderer-accessibility?)")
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
        score += rect[1] / 1000.0 + rect[2] / 10000.0      # ниже и шире — вероятнее строка ввода чата
        cands.append((score, nodes[i][0], rect, f"{role} «{name or text[:30]}»"))
    if not cands:
        raise ValueError("не нашёл поле ввода" + (f" «{query}»" if q else "") + " — открыт ли нужный чат?")
    # абзац внутри поля (Chromium) и само поле — одно и то же: берём лучший по счёту
    cands.sort(key=lambda c: -c[0])
    return cands[0][1], cands[0][2], cands[0][3]


LIST_RE = re.compile(r"^[ \t]*(?:\d+[.)]|[-*•])[ \t]+")
MARK_RE = re.compile(r"(?:^|\n)[ \t]*(\d+[.)]|[•◦▪‣*-])[ \t]*$")


def _auto_mark(client, origin, query, a):
    """Маркер, который редактор поставил в начало новой (пока пустой) строки: «3.» или «•»; иначе None."""
    time.sleep(0.08)
    try:
        t = field_text(find_field(client, origin, query)[0])
    except ValueError:
        t = field_text(a)
    m = MARK_RE.search(t.replace("\u200b", "").replace("\ufeff", ""))
    return m.group(1) if m else None


def send(client, origin, text, *, click, key, type_, query=None, clear=True, enter=True, newline="shift"):
    """click(X, Y) / key(combo) / type_(text) — функции руки (второй курсор). Возвращает (ok, отчёт)."""
    text = normalize(text).strip("\n")
    if not text.strip():
        return False, "пустой текст"
    a, rect, what = find_field(client, origin, query)
    Y = int(rect[1] + rect[3] / 2)
    before = field_text(a)
    # точка клика: поле могут на миг закрыть слои оболочки (питомцы caelestia-crab ходят понизу) — пробуем вдоль поля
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
            # редактор сам продолжил список (Antigravity, Claude…): свой номер/дефис не печатаем, иначе «2. 2.»
            m = LIST_RE.match(ln)
            if m:
                ln = ln[m.end():]
            else:                                  # список кончился, а редактор держит пустой пункт — выйти из него
                key("BackSpace")
                time.sleep(0.12)
                if _auto_mark(client, origin, query, a):
                    key("BackSpace")
        if ln:
            try:
                def _now():                            # поле ищется заново: после клика Electron пересоздаёт
                    try:                               # объект, и старый показывал застывший текст (10.12)
                        return _flat(field_text(find_field(client, origin, query)[0]))
                    except ValueError:
                        return _flat(field_text(a))
                r = type_(ln, check=_now)               # рука сверяет, дошли ли буквы
            except TypeError:
                r = type_(ln)
            if isinstance(r, str) and r.startswith("error"):
                return False, f"набор не удался: {r} (поле {what})"
        if i < len(lines) - 1:
            key("shift+Return" if newline == "shift" else "Return")
    # проверка: дошёл ли весь текст
    want = _flat(text)
    got = ""
    for _ in range(12):
        time.sleep(0.25)
        got = _flat(field_text(a))
        if got.endswith(want[-60:]) and len(got) >= len(want) * 0.97:
            break
    else:
        tail = got[-60:]
        return False, (f"в поле {what} не тот текст: ждал хвост «{want[-40:]}», а там «{tail[-40:]}» "
                       f"({len(got)}/{len(want)} знаков без пробелов). Enter не нажат.")
    if not enter:
        return True, f"набрано в {what} ({len(text)} симв.), Enter не нажимал"
    key("Return")
    for _ in range(16):
        time.sleep(0.25)
        try:                                   # после отправки приложение может пересоздать поле
            a2 = find_field(client, origin, query)[0]
        except ValueError:
            a2 = a
        now = _flat(field_text(a2))
        if want[-30:] not in now:
            return True, f"отправлено в {what} ({len(text)} симв.)"
    return False, f"Enter нажат, но текст остался в поле {what} — не ушло (занято? кнопка отправки неактивна?)"
