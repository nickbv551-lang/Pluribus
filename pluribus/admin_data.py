import time
from urllib.parse import parse_qs


DEFAULT_WELCOME = (
    "Пинг — приглашение к определённому взаимодействию. Может быть, сейчас хочется рассказать историю, "
    "выслушать другого, поделиться радостью или попросить о помощи. Назовите своё намерение и выберите ячейку.\n\n"
    "К пингу можно приложить текст, голосовое или видео. Получатель сначала увидит ячейку и решит, "
    "интересно ли ему открыть пинг. Добавить знакомых можно по ссылке в разделе «Моя сеть»."
)
PAGE_SIZE = 50


def welcome_settings(db):
    row = db.execute("SELECT text, photo FROM bot_welcome WHERE id = 1").fetchone()
    return dict(row) if row else {"text": DEFAULT_WELCOME, "photo": ""}


def save_welcome(db, text, photo):
    db.execute(
        """
        INSERT INTO bot_welcome VALUES (1, ?, COALESCE(?, ''))
        ON CONFLICT(id) DO UPDATE SET text = excluded.text, photo = COALESCE(?, bot_welcome.photo)
        """,
        (text, photo, photo),
    )


def log_activity(db, actor, action, ping_id=None):
    db.execute(
        "INSERT INTO activity_log (happened_at, actor, action, ping_id) VALUES (?, ?, ?, ?)",
        (int(time.time()), actor, action, ping_id),
    )


def activity_filters(query):
    values = parse_qs(query, max_num_fields=8)
    filters = {}
    for name in ("start", "end", "before"):
        raw = values.get(name, [""])[0]
        if raw:
            if len(raw) > 16 or not raw.isascii() or not raw.isdecimal() or int(raw) >= 2**53:
                raise ValueError(name)
            filters[name] = int(raw)
    filters["user"] = values.get("user", [""])[0].strip().removeprefix("@")[:80]
    filters["cell"] = values.get("cell", [""])[0]
    if filters["cell"] and filters["cell"] not in {f"{row}{col}" for row in "ABC" for col in "123"}:
        raise ValueError("cell")
    return filters


def activity_page(db, filters):
    joins = """
        FROM activity_log AS log
        JOIN users AS actor ON actor.id = log.actor
        LEFT JOIN pings AS ping ON ping.id = log.ping_id
        LEFT JOIN users AS author ON author.id = ping.owner
    """
    conditions = ["1"]
    params = []
    for name, clause in (
        ("start", "log.happened_at >= ?"), ("end", "log.happened_at < ?"), ("cell", "ping.cell = ?"),
    ):
        if name in filters and filters[name] != "":
            conditions.append(clause)
            params.append(filters[name])
    if filters["user"]:
        user = filters["user"]
        conditions.append(
            "(CAST(actor.id AS TEXT) = ? OR instr(lower(actor.name), lower(?)) > 0 "
            "OR instr(lower(actor.username), lower(?)) > 0)",
        )
        params.extend((user, user, user))
    where = " AND ".join(conditions)
    result = {}
    before = filters.get("before")
    if before is None:
        result["cells"] = [
            dict(row) for row in db.execute(
                f"SELECT ping.cell, COUNT(*) AS count {joins} "
                f"WHERE {where} AND log.action = 'sent' GROUP BY ping.cell",
                tuple(params),
            ).fetchall()
        ]
        result["authors"] = [
            dict(row) for row in db.execute(
                f"SELECT actor.id, actor.name, actor.username, COUNT(*) AS count {joins} "
                f"WHERE {where} AND log.action = 'sent' GROUP BY actor.id ORDER BY count DESC, actor.id LIMIT 12",
                tuple(params),
            ).fetchall()
        ]
    else:
        where += " AND log.id < ?"
        params.append(before)
    events = [
        dict(row) for row in db.execute(
            f"""
            SELECT log.id, log.happened_at, log.actor AS user_id, actor.name, actor.username,
                   log.action, log.ping_id, ping.cell, ping.kind, ping.owner AS author_id, author.name AS author_name
            {joins}
            WHERE {where}
            ORDER BY log.id DESC LIMIT ?
            """,
            (*params, PAGE_SIZE + 1),
        ).fetchall()
    ]
    result["events"] = events[:PAGE_SIZE]
    result["next"] = events[PAGE_SIZE - 1]["id"] if len(events) > PAGE_SIZE else None
    return result
