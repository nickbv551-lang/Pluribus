from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .matrix import navigation_row

if TYPE_CHECKING:
    import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT
);

CREATE TABLE IF NOT EXISTS invitations (
    token TEXT PRIMARY KEY,
    owner INTEGER NOT NULL REFERENCES users(id),
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    user_id INTEGER NOT NULL REFERENCES users(id),
    peer_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (user_id, peer_id),
    CHECK (user_id <> peer_id)
);

CREATE TABLE IF NOT EXISTS close_contacts (
    user_id INTEGER NOT NULL,
    peer_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, peer_id),
    FOREIGN KEY (user_id, peer_id) REFERENCES contacts(user_id, peer_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS group_invites (
    owner INTEGER PRIMARY KEY REFERENCES users(id),
    token TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS network_requests (
    id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL REFERENCES users(id),
    applicant INTEGER NOT NULL REFERENCES users(id),
    token TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'skipped', 'joined')),
    UNIQUE (token, applicant),
    CHECK (owner <> applicant)
);
CREATE UNIQUE INDEX IF NOT EXISTS pending_network_request ON network_requests(owner, applicant)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS blocks (
    owner INTEGER NOT NULL REFERENCES users(id),
    peer INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (owner, peer), CHECK (owner <> peer)
);
CREATE TABLE IF NOT EXISTS former_contacts (
    owner INTEGER NOT NULL REFERENCES users(id),
    peer INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (owner, peer)
);

CREATE TABLE IF NOT EXISTS drafts (
    owner INTEGER PRIMARY KEY REFERENCES users(id),
    token TEXT NOT NULL,
    cell TEXT,
    kind TEXT,
    content TEXT,
    caption TEXT
);

CREATE TABLE IF NOT EXISTS draft_parents (
    owner INTEGER PRIMARY KEY REFERENCES drafts(owner) ON DELETE CASCADE,
    screen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pings (
    id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL REFERENCES users(id),
    cell TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    caption TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS pings_by_owner ON pings (owner, id);
CREATE TABLE IF NOT EXISTS active_pings (
    ping_id INTEGER PRIMARY KEY REFERENCES pings(id),
    expires_at INTEGER NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS public_pings (ping_id INTEGER PRIMARY KEY REFERENCES active_pings(ping_id));

CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY,
    ping_id INTEGER NOT NULL REFERENCES public_pings(ping_id),
    author INTEGER NOT NULL REFERENCES users(id),
    viewer INTEGER NOT NULL REFERENCES users(id),
    state TEXT NOT NULL CHECK (state IN ('waiting', 'accepted', 'skipped', 'revoked')),
    UNIQUE (ping_id, viewer)
);
CREATE INDEX IF NOT EXISTS meetings_pair ON meetings(author, viewer);

CREATE TABLE IF NOT EXISTS deliveries (
    ping_id INTEGER NOT NULL REFERENCES pings(id),
    recipient INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'details', 'accepted', 'declined')),
    clarification TEXT,
    PRIMARY KEY (ping_id, recipient)
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY,
    happened_at INTEGER NOT NULL,
    actor INTEGER NOT NULL REFERENCES users(id),
    action TEXT NOT NULL,
    ping_id INTEGER REFERENCES pings(id)
);
CREATE INDEX IF NOT EXISTS activity_by_actor ON activity_log (actor, id);
CREATE INDEX IF NOT EXISTS activity_by_time ON activity_log (happened_at);

CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY);

CREATE TABLE IF NOT EXISTS bot_welcome (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    text TEXT NOT NULL,
    photo TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_previews (
    ping_id INTEGER NOT NULL,
    recipient INTEGER NOT NULL,
    viewed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ping_id, recipient),
    FOREIGN KEY (ping_id, recipient) REFERENCES deliveries(ping_id, recipient)
);

CREATE TABLE IF NOT EXISTS reply_drafts (
    owner INTEGER PRIMARY KEY REFERENCES users(id),
    ping_id INTEGER NOT NULL,
    recipient INTEGER NOT NULL,
    FOREIGN KEY (ping_id, recipient) REFERENCES deliveries(ping_id, recipient)
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    method TEXT NOT NULL,
    payload TEXT NOT NULL,
    due_at INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS outbox_by_chat ON outbox (json_extract(payload, '$.chat_id'), id);

CREATE TABLE IF NOT EXISTS outbox_pairs (
    message INTEGER PRIMARY KEY REFERENCES outbox(id) ON DELETE CASCADE,
    first_user INTEGER NOT NULL,
    second_user INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS queued_by_pair ON outbox_pairs(first_user, second_user);

CREATE TABLE IF NOT EXISTS polling_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    update_id INTEGER NOT NULL,
    received_at INTEGER NOT NULL
);
"""


def open_database(path: str) -> sqlite3.Connection:
    import sqlite3

    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    from .admin_data import migrate_welcome

    with db:
        migrate_welcome(db)
    return db


def queue(db: sqlite3.Connection, method: str, *, peer=None, **payload) -> None:
    inserted = db.execute(
        "INSERT INTO outbox (method, payload) VALUES (?, ?) RETURNING id",
        (method, json.dumps(payload, ensure_ascii=False)),
    ).fetchone()
    if peer is not None:
        pair = sorted((peer, payload["chat_id"]))
        db.execute("INSERT INTO outbox_pairs VALUES (?,?,?)", (inserted["id"], *pair))


def message_payload(chat_id: int, text: str, buttons=None, *, parse_mode: str | None = None, back=None) -> dict:
    payload = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if back is not None:
        buttons = [*(buttons or []), navigation_row(back)]
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return payload


def send(db: sqlite3.Connection, chat_id: int, text: str, buttons=None, *, peer=None, parse_mode: str | None = None, back="menu") -> None:
    queue(db, "sendMessage", peer=peer, **message_payload(chat_id, text, buttons, parse_mode=parse_mode, back=back))


def fits(text, limit):
    return len(text.encode("utf-16-le")) // 2 <= limit


def queue_ping(db, recipient, ping, heading, buttons, back, *, peer=None):
    media = ping["kind"]
    content = ping["content"] if media == "text" else ping["caption"]
    combined = f"{heading}\n\n{content}" if content else heading
    if not fits(combined, 4096 if media == "text" else 1024):
        send(db, recipient, heading, peer=peer)
        combined = content
    if media == "text":
        send(db, recipient, combined, buttons, peer=peer, back=back)
    else:
        queue(
            db, {"voice": "sendVoice", "video": "sendVideo"}[media],
            chat_id=recipient, peer=peer, **{media: ping["content"]}, caption=combined,
            reply_markup={"inline_keyboard": [*buttons, navigation_row(back)]},
        )


def remember_update(db: sqlite3.Connection, update_id: int) -> None:
    db.execute(
        """
        INSERT INTO polling_cursor VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            update_id = excluded.update_id, received_at = excluded.received_at
        """,
        (update_id, int(time.time())),
    )


def last_update(db: sqlite3.Connection) -> int | None:
    # Telegram may choose a new, unrelated update ID after a week without updates.
    row = db.execute(
        "SELECT update_id FROM polling_cursor WHERE received_at > ?",
        (int(time.time()) - 6 * 24 * 3600,),
    ).fetchone()
    return row["update_id"] if row else None
