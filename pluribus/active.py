import time

from .admin_data import log_activity
from .matrix import CELLS, button, marked_label
from .storage import send


DURATIONS = {"3": "3 часа", "1": "1 час", "24": "Сутки", "0": "Пока не закрою"}
MODES = {"all", "fit", "all_close", "fit_close"}
PAGE_SIZE = 6
LIVE = "a.closed = 0 AND (a.expires_at = 0 OR a.expires_at > ?)"
OWN = f"FROM pings p JOIN active_pings a ON a.ping_id = p.id WHERE p.owner = ? AND {LIVE}"
NETWORK = f"""
    FROM contacts c
    JOIN pings p ON p.owner = c.peer_id
    JOIN active_pings a ON a.ping_id = p.id
    JOIN users u ON u.id = p.owner
    LEFT JOIN close_contacts f ON f.user_id = c.user_id AND f.peer_id = c.peer_id
    LEFT JOIN deliveries d ON d.ping_id = p.id AND d.recipient = c.user_id
    WHERE c.user_id = ? AND {LIVE}
"""


def duration_buttons(prefix):
    buttons = [button(name + (" · по умолчанию" if hours == "3" else ""), f"{prefix}:{hours}")
               for hours, name in DURATIONS.items()]
    return [buttons[:2], buttons[2:]]


def expires_at(hours):
    return int(time.time()) + int(hours) * 3600 if hours != "0" else 0


def time_left(expiry, now):
    if not expiry:
        return "пока не закроешь"
    minutes = max(1, (expiry - now + 59) // 60)
    return f"ещё {minutes // 60} ч {minutes % 60} мин" if minutes >= 60 else f"ещё {minutes} мин"


def number(raw):
    return raw.isascii() and raw.isdecimal() and len(raw) <= 15


class ActivePings:
    def __init__(self, db):
        self.db = db

    def navigate(self, owner, action, arguments):
        parts = arguments.split(":")
        if action == "browse" and arguments in MODES:
            self.matrix(owner, arguments)
        elif action == "results" and len(parts) == 3:
            mode, cell, cursor = parts
            if mode in MODES and cell in CELLS and number(cursor):
                self.results(owner, mode, cell, int(cursor))
        elif action == "mine" and (not arguments or number(arguments)):
            self.mine(owner, int(arguments or 0))
        elif action in {"manage", "close"} and number(arguments):
            self.manage(owner, int(arguments), close=action == "close")
        elif action == "term" and len(parts) == 2 and number(parts[0]) and parts[1] in DURATIONS:
            self.manage(owner, int(parts[0]), hours=parts[1])

    def publish(self, owner, draft, hours):
        if hours not in DURATIONS:
            return
        ping_id = self.db.execute(
            "INSERT INTO pings (owner, cell, kind, content, caption) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (owner, draft["cell"], draft["kind"], draft["content"], draft["caption"]),
        ).fetchone()["id"]
        self.db.execute("INSERT INTO active_pings (ping_id, expires_at) VALUES (?, ?)", (ping_id, expires_at(hours)))
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        log_activity(self.db, owner, "published", ping_id)
        send(self.db, owner, f"Пинг №{ping_id} теперь виден в твоей сети. Срок — {DURATIONS[hours].lower()}.",
             [[button("Мои пинги", "mine"), button("Пинги моей сети", "browse:all")]])

    def is_published(self, ping_id):
        return self.db.execute("SELECT 1 FROM active_pings WHERE ping_id = ?", (ping_id,)).fetchone() is not None

    def prepare_response(self, viewer, ping_id, action):
        visible = self.db.execute("SELECT p.id " + NETWORK + " AND p.id = ?",
                                  (viewer, int(time.time()), ping_id)).fetchone()
        if not visible:
            send(self.db, viewer, "Этот пинг больше недоступен.", [[button("К матрице", "browse:all")]])
            return False
        if action == "view":
            self.db.execute("INSERT OR IGNORE INTO deliveries (ping_id, recipient) VALUES (?, ?)", (ping_id, viewer))
            self.db.execute("INSERT OR IGNORE INTO delivery_previews (ping_id, recipient) VALUES (?, ?)", (ping_id, viewer))
        return True

    def own_cells(self, viewer, now):
        rows = self.db.execute("SELECT DISTINCT p.cell " + OWN, (viewer, now)).fetchall()
        return {row["cell"] for row in rows}

    def search(self, viewer, mode, now):
        query = NETWORK + " AND COALESCE(d.status, 'pending') = 'pending'"
        args = [viewer, now]
        if mode.endswith("_close"):
            query += " AND f.peer_id IS NOT NULL"
        if mode.startswith("fit"):
            own = self.own_cells(viewer, now)
            opposite = {"1": "2", "2": "1", "3": "3"}
            cells = [cell[0] + opposite[cell[1]] for cell in own]
            if not cells:
                return query + " AND 0", args
            query += " AND p.cell IN (" + ",".join("?" for _ in cells) + ")"
            args.extend(cells)
        return query, args

    def matrix(self, viewer, mode):
        now = int(time.time())
        query, args = self.search(viewer, mode, now)
        counts = {row["cell"]: row["total"] for row in self.db.execute(
            "SELECT p.cell, COUNT(*) AS total " + query + " GROUP BY p.cell", tuple(args),
        ).fetchall()}
        own = self.own_cells(viewer, now)
        rows = []
        for letter, short in zip("ABC", ("Рес", "Инф", "Сост")):
            row = []
            for col, symbol in enumerate(("↓", "↑", "✦"), 1):
                cell = f"{letter}{col}"
                mark = "● " if cell in own else ""
                row.append(button(f"{mark}{short} {symbol} · {counts.get(cell, 0)}", f"results:{mode}:{cell}:0"))
            rows.append(row)
        base = mode.removesuffix("_close")
        close_only = mode.endswith("_close")
        suffix = "_close" if close_only else ""
        rows.append([button(("✓ " if base == key else "") + title, f"browse:{key}{suffix}")
                     for key, title in (("all", "Все"), ("fit", "Подходят мне"))])
        toggle = base if close_only else base + "_close"
        rows.append([button(("✓ " if close_only else "") + "Только близкие", f"browse:{toggle}")])
        rows.extend([[button("Мои пинги", "mine"), button("Создать пинг", "new")],
                     [button("Моя сеть", "network"), button("Как это работает", "help")]])
        body = ("Пинги моей сети\n\n↓ взять · ↑ отдать · ✦ создать вместе\n"
                "● — твоё намерение. Число — сколько пингов знакомых можно посмотреть. Нажми на ячейку.")
        if base == "fit" and not own:
            body += "\n\nОставь активный пинг, чтобы увидеть, кому сейчас подходит твоё намерение."
        elif close_only and not counts:
            body += "\n\nПо этому фильтру пингов пока нет. Отметить знакомых можно в разделе «Близкие»."
            rows.append([button("Близкие", "net:people")])
        elif not counts:
            body += "\n\nПока здесь пусто. Можно оставить свой пинг или пригласить знакомого через «Моя сеть»."
        send(self.db, viewer, body, rows)

    def results(self, viewer, mode, cell, cursor):
        query, args = self.search(viewer, mode, int(time.time()))
        query += " AND p.cell = ?"
        args.append(cell)
        if cursor:
            query += " AND p.id < ?"
            args.append(cursor)
        found = self.db.execute("SELECT p.id, u.name, u.username, f.peer_id IS NOT NULL AS starred " + query + " ORDER BY p.id DESC LIMIT ?",
                                (*args, PAGE_SIZE + 1)).fetchall()
        rows = [[button(f'Посмотреть · {marked_label(row, row["starred"])} · №{row["id"]}', f'view:{row["id"]}')]
                for row in found[:PAGE_SIZE]]
        if len(found) > PAGE_SIZE:
            rows.append([button("Ещё пинги", f'results:{mode}:{cell}:{found[PAGE_SIZE - 1]["id"]}')])
        rows.append([button("К матрице", f"browse:{mode}")])
        prompt = "Выбери, чей пинг посмотреть." if found else "Доступных пингов в этой ячейке пока нет."
        send(self.db, viewer, f"{cell} · {CELLS[cell]}\n\n{prompt}", rows)

    def mine(self, owner, cursor=0):
        now = int(time.time())
        query = "SELECT p.id, p.cell, a.expires_at " + OWN
        args = [owner, now]
        if cursor:
            query += " AND p.id < ?"
            args.append(cursor)
        found = self.db.execute(query + " ORDER BY p.id DESC LIMIT ?", (*args, PAGE_SIZE + 1)).fetchall()
        rows = [[button(f'№{row["id"]} · {CELLS[row["cell"]]} · {time_left(row["expires_at"], now)}',
                        f'manage:{row["id"]}')] for row in found[:PAGE_SIZE]]
        if len(found) > PAGE_SIZE:
            rows.append([button("Ещё пинги", f'mine:{found[PAGE_SIZE - 1]["id"]}')])
        rows.extend([[button("Создать пинг", "new"), button("Пинги моей сети", "browse:all")]])
        prompt = "Выбери пинг, чтобы поменять срок или закрыть его." if found else "Здесь пока нет активных пингов."
        send(self.db, owner, f"Мои пинги\n\n{prompt}", rows)

    def manage(self, owner, ping_id, hours=None, close=False):
        now = int(time.time())
        row = self.db.execute("SELECT p.cell, a.expires_at " + OWN + " AND p.id = ?", (owner, now, ping_id)).fetchone()
        back = [[button("Мои пинги", "mine")]]
        if not row:
            send(self.db, owner, "Этот пинг недоступен.", back)
        elif close:
            self.db.execute("UPDATE active_pings SET closed = 1 WHERE ping_id = ?", (ping_id,))
            log_activity(self.db, owner, "closed", ping_id)
            send(self.db, owner, f"Пинг №{ping_id} закрыт.", back)
        else:
            expiry = row["expires_at"]
            if hours is not None:
                expiry = expires_at(hours)
                self.db.execute("UPDATE active_pings SET expires_at = ? WHERE ping_id = ?", (expiry, ping_id))
            rows = duration_buttons(f"term:{ping_id}") + [[button("Закрыть пинг", f"close:{ping_id}")]] + back
            send(self.db, owner, f'Пинг №{ping_id} · {CELLS[row["cell"]]}\nДействует {time_left(expiry, now)}.\n\n'
                 "Новый срок отсчитывается с момента выбора.", rows)
