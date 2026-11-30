import time

from .admin_data import log_activity
from .matrix import CELLS, button, complementary_cell, marked_label, ping_heading, response_buttons
from .storage import message_payload, queue_ping, send


DURATIONS = {"3": "3 часа", "1": "1 час", "24": "Сутки", "0": "Пока не закрою"}
MODES = {"all", "fit", "all_close", "fit_close", "all_out", "fit_out"}
PAGE_SIZE = 6
LIVE = "a.closed = 0 AND (a.expires_at = 0 OR a.expires_at > ?)"
OWN = f"FROM pings p JOIN active_pings a ON a.ping_id = p.id WHERE p.owner = ? AND {LIVE}"
VISIBLE_PINGS = f"""
    JOIN active_pings a
    JOIN pings p ON p.id = a.ping_id
    JOIN users u ON u.id = p.owner
    LEFT JOIN public_pings pub ON pub.ping_id = p.id
    LEFT JOIN contacts c ON c.user_id = v.viewer AND c.peer_id = p.owner
    LEFT JOIN close_contacts f ON f.user_id = v.viewer AND f.peer_id = p.owner
    LEFT JOIN deliveries d ON d.ping_id = p.id AND d.recipient = v.viewer
    WHERE p.owner <> v.viewer AND (c.peer_id IS NOT NULL OR pub.ping_id IS NOT NULL) AND {LIVE}
      AND NOT EXISTS (SELECT 1 FROM blocks WHERE (owner = v.viewer AND peer = p.owner)
                      OR (owner = p.owner AND peer = v.viewer))
"""

NETWORK = " FROM (SELECT ? AS viewer) v " + VISIBLE_PINGS
NOTICE_METHOD = "activePingNotice"


def enqueue_active_notices(db, owner, ping_id, public):
    # Take the audience snapshot in the same transaction as publication.
    if public:
        audience, params = "SELECT id AS viewer FROM users", ()
    else:
        audience, params = "SELECT peer_id AS viewer FROM contacts WHERE user_id = ?", (owner,)
    previous = db.execute("SELECT COALESCE(MAX(id), 0) AS last FROM outbox").fetchone()["last"]
    db.execute(
        f"""INSERT INTO outbox (method, payload)
            SELECT ?, json_object('chat_id', v.viewer, 'ping_id', p.id)
            FROM ({audience}) v {VISIBLE_PINGS} AND p.id = ?""",
        (NOTICE_METHOD, *params, int(time.time()), ping_id),
    )
    # Reuse the existing removal of queued messages when a relationship ends.
    db.execute("""INSERT INTO outbox_pairs (message, first_user, second_user)
                  SELECT id, MIN(?, json_extract(payload, '$.chat_id')), MAX(?, json_extract(payload, '$.chat_id'))
                  FROM outbox WHERE id > ? AND method = ?""", (owner, owner, previous, NOTICE_METHOD))


def active_notice(db, chat_id, ping_id):
    now = int(time.time())
    sender = db.execute(
        "SELECT u.name, u.username, p.cell, f.peer_id IS NOT NULL AS starred " + NETWORK +
        " AND p.id = ? AND d.ping_id IS NULL", (chat_id, now, ping_id),
    ).fetchone()
    if not sender:
        return None
    text = ping_heading(ping_id, sender, sender["cell"], sender["starred"], title="Новый активный пинг")
    match = db.execute("SELECT 1 " + OWN + " AND p.cell = ? LIMIT 1",
                       (chat_id, now, complementary_cell(sender["cell"]))).fetchone()
    if match:
        text += "\nПодходит к твоему активному намерению."
    return message_payload(chat_id, text, response_buttons(ping_id, preview=True), back="menu")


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


def ping_excerpt(row):
    content = row["content"] if row["kind"] == "text" else row["caption"]
    excerpt = " ".join(content.split())
    if not excerpt:
        return {"voice": "🎙 Голосовое", "video": "🎬 Видео"}.get(row["kind"], "Текст")
    return excerpt if len(excerpt) <= 42 else excerpt[:41].rstrip() + "…"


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
        elif action in {"manage", "close", "term"} and number(arguments):
            self.manage(owner, int(arguments), action=action)
        elif action == "term" and len(parts) == 2 and number(parts[0]) and parts[1] in DURATIONS:
            self.manage(owner, int(parts[0]), hours=parts[1])

    def publish(self, owner, draft, hours, public=False):
        if hours not in DURATIONS:
            return
        ping_id = self.db.execute(
            "INSERT INTO pings (owner, cell, kind, content, caption) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (owner, draft["cell"], draft["kind"], draft["content"], draft["caption"]),
        ).fetchone()["id"]
        self.db.execute("INSERT INTO active_pings (ping_id, expires_at) VALUES (?, ?)", (ping_id, expires_at(hours)))
        if public:
            self.db.execute("INSERT INTO public_pings VALUES (?)", (ping_id,))
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        log_activity(self.db, owner, "published", ping_id)
        audience = "всем в боте" if public else "только твоему кругу"
        send(self.db, owner, f"Пинг №{ping_id} теперь виден {audience}. Срок — {DURATIONS[hours].lower()}.",
             [[button("Мои пинги", "mine"), button("Поиск пингов", "browse:all")]])

        enqueue_active_notices(self.db, owner, ping_id, public)

    def is_published(self, ping_id):
        return self.db.execute("SELECT 1 FROM active_pings WHERE ping_id = ?", (ping_id,)).fetchone() is not None

    def prepare_response(self, viewer, ping_id, action):
        visible = self.db.execute("SELECT p.id " + NETWORK + " AND p.id = ?",
                                  (viewer, int(time.time()), ping_id)).fetchone()
        if not visible:
            send(self.db, viewer, "Этот пинг больше недоступен.", back="browse:all")
            return False
        if action in {"view", "decline"}:
            self.db.execute("INSERT OR IGNORE INTO deliveries (ping_id, recipient) VALUES (?, ?)", (ping_id, viewer))
            self.db.execute("INSERT OR IGNORE INTO delivery_previews (ping_id, recipient) VALUES (?, ?)", (ping_id, viewer))
        return True

    def own_cells(self, viewer, now):
        rows = self.db.execute("SELECT DISTINCT p.cell " + OWN, (viewer, now)).fetchall()
        return {row["cell"] for row in rows}

    def search(self, viewer, mode, now):
        query = NETWORK + " AND COALESCE(d.status, 'pending') = 'pending'"
        query += " AND NOT EXISTS (SELECT 1 FROM meetings m WHERE m.ping_id=p.id AND m.viewer=v.viewer AND m.state='waiting')"
        args = [viewer, now]
        query += " AND c.peer_id IS NULL" if mode.endswith("_out") else " AND c.peer_id IS NOT NULL"
        if mode.endswith("_close"):
            query += " AND f.peer_id IS NOT NULL"
        if mode.startswith("fit"):
            own = self.own_cells(viewer, now)
            cells = [complementary_cell(cell) for cell in own]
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
        base, _, circle = mode.partition("_")
        close_only = mode.endswith("_close")
        suffix = mode[len(base):]
        rows.append([button(("✓ " if base == key else "") + title, f"browse:{key}{suffix}")
                     for key, title in (("all", "Все"), ("fit", "Подходят мне"))])
        rows.append([button(("✓ " if circle == key else "") + title, f"browse:{base}{scope}")
                     for key, title, scope in (("", "Мой круг", ""), ("close", "Близкие", "_close"),
                                               ("out", "Вне моего круга", "_out"))])
        rows.extend([[button("Мои пинги", "mine"), button("Создать пинг", f"new:browse:{mode}")],
                     [button("Управление кругом", "network"), button("Как это работает", "help")]])
        body = ("Поиск пингов\n\n↓ взять · ↑ отдать · ✦ создать вместе\n"
                "● — твоё намерение. Число — сколько пингов можно посмотреть. Нажми на ячейку.")
        if base == "fit" and not own:
            body += "\n\nОставь активный пинг, чтобы увидеть, кому сейчас подходит твоё намерение."
        elif close_only and not counts:
            body += "\n\nПо этому фильтру пингов пока нет. Отметить знакомых можно в разделе «Близкие»."
            rows.append([button("Выбрать близких", "net:people")])
        elif circle == "out" and not counts:
            body += "\n\nВ этом круге пока нет подходящих публичных пингов."
        elif not counts:
            body += "\n\nПока здесь пусто. Можно оставить свой пинг или пригласить знакомого через «Мой круг»."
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
        rows = [[button(f'Посмотреть · {marked_label(row, row["starred"])} · №{row["id"]}', f'open:{row["id"]}:{mode}:{cell}:{cursor}')]
                for row in found[:PAGE_SIZE]]
        if len(found) > PAGE_SIZE:
            rows.append([button("Ещё пинги", f'results:{mode}:{cell}:{found[PAGE_SIZE - 1]["id"]}')])
        prompt = "Выбери, чей пинг посмотреть." if found else "Доступных пингов в этой ячейке пока нет."
        send(self.db, viewer, f"{cell} · {CELLS[cell]}\n\n{prompt}", rows, back=f"browse:{mode}")

    def mine(self, owner, cursor=0):
        now = int(time.time())
        query = "SELECT p.id, p.cell, p.kind, p.content, p.caption " + OWN
        args = [owner, now]
        if cursor:
            query += " AND p.id < ?"
            args.append(cursor)
        found = self.db.execute(query + " ORDER BY p.id DESC LIMIT ?", (*args, PAGE_SIZE + 1)).fetchall()
        rows = [[button(f'№{row["id"]} · {row["cell"]} · {ping_excerpt(row)}',
                        f'manage:{row["id"]}')] for row in found[:PAGE_SIZE]]
        if len(found) > PAGE_SIZE:
            rows.append([button("Ещё пинги", f'mine:{found[PAGE_SIZE - 1]["id"]}')])
        rows.extend([[button("Создать пинг", "new:mine"), button("Поиск пингов", "browse:all")]])
        prompt = "Нажми на пинг, чтобы открыть своё сообщение." if found else "Здесь пока нет активных пингов."
        send(self.db, owner, f"Мои пинги\n\n{prompt}", rows)

    def manage(self, owner, ping_id, action="manage", hours=None):
        now = int(time.time())
        row = self.db.execute(
            "SELECT p.cell, p.kind, p.content, p.caption, a.expires_at, "
            "EXISTS (SELECT 1 FROM public_pings WHERE ping_id = p.id) AS public "
            + OWN + " AND p.id = ?", (owner, now, ping_id),
        ).fetchone()
        if not row:
            send(self.db, owner, "Этот пинг недоступен.", back="mine")
        elif action == "close":
            self.db.execute("UPDATE active_pings SET closed = 1 WHERE ping_id = ?", (ping_id,))
            log_activity(self.db, owner, "closed", ping_id)
            send(self.db, owner, f"Пинг №{ping_id} закрыт.", back="mine")
        elif action == "term":
            send(self.db, owner, f"Выбери новый срок для пинга №{ping_id}. Он начнётся с момента выбора.",
                 duration_buttons(f"term:{ping_id}"), back=f"manage:{ping_id}")
        else:
            expiry = row["expires_at"]
            if hours is not None:
                expiry = expires_at(hours)
                self.db.execute("UPDATE active_pings SET expires_at = ? WHERE ping_id = ?", (expiry, ping_id))
            audience = "Всем в боте" if row["public"] else "Только моему кругу"
            heading = (f'Пинг №{ping_id} · {row["cell"]} · {CELLS[row["cell"]]}\n'
                       f'Кому виден: {audience}\nДействует {time_left(expiry, now)}.')
            rows = [[button("Изменить срок", f"term:{ping_id}"), button("Закрыть пинг", f"close:{ping_id}")]]
            queue_ping(self.db, owner, row, heading, rows, back="mine")
