# Claude Hand

> Неофициальный личный проект. С Anthropic не связан и ими не поддерживается; «Claude» и логотип Claude — товарные знаки Anthropic. Unofficial personal project, not affiliated with or endorsed by Anthropic.

Второй курсор Claude на экране пользователя (Hyprland): клики, ввод, прокрутка и дерево доступности окон, а курсор и
фокус пользователя не трогаются. MCP-сервер `claude-hand` (бывш. `hand`), часть Akari: живёт в `~/Projects/akari/hand`
и берёт загрузку плагина из `../core/akari/hands.py`.

- `main.cpp`, `Makefile` — плагин Hyprland `akari-hand` (`make`; грузить копию с новым именем, см. hands._hand_load).
- `mcp_hand.py` — MCP stdio-сервер: screenshot/zoom/click/type/key/scroll/drag, ax_tree/ax_act/ax_do, send, wait, mark,
  `batch` и `observe` (как Skydive), темп `~/.config/hand/speed` (deliberate | balanced | fast).
- `ax.py` — AT-SPI: обход дерева, действия. `live.py` — дерево из памяти по событиям; `events.py` + `systemd/claude-hand-events.service` — служба событий.
- `watch.py` (ожидания), `send.py` (надёжная отправка в чат), `replywatch.py` (ответы Claude/Antigravity).
- `bin/` — `claude-hand-stop` (Super+Esc: стоп всем агентам, общий с Claude Hand for Android и Claude for Zen), `hand-do`, `hand-send`, `hand-wait`.
  В `~/.local/bin` и `~/.config/systemd/user` — симлинки сюда.

Пауза перед «Отправить/Удалить/Оплатить…» — `~/.config/hand/review` (секунды, по умолчанию 3; 0 — выкл.).
Родственные: [claude-hand-android](https://github.com/neru-mekiru/claude-hand-android), [claude-for-zen](https://github.com/neru-mekiru/claude-for-zen).
