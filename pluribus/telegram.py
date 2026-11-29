import json
import logging
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .active import NOTICE_METHOD, active_notice


class TelegramError(Exception):
    def __init__(self, method: str, code: int, retry_after: int = 0):
        super().__init__(f"{method}: Telegram API {code or 'unavailable'}")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str, endpoint: str = "https://api.telegram.org"):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Проверьте формат переменной TELEGRAM_BOT_TOKEN.")
        self.url = f"{endpoint}/bot{token}/"

    def call(self, method: str, **payload):
        request = Request(
            self.url + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=payload.get("timeout", 0) + 15) as response:
                data = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    data = json.load(error)
                except (ValueError, OSError):
                    raise TelegramError(method, error.code) from None
            retry_after = data.get("parameters", {}).get("retry_after", 0)
            raise TelegramError(method, error.code, retry_after) from None
        except (URLError, OSError, ValueError):
            raise TelegramError(method, 0) from None

        if not data.get("ok"):
            raise TelegramError(
                method, data.get("error_code", 0), data.get("parameters", {}).get("retry_after", 0)
            )
        return data["result"]


def flush_outbox(db, api: Telegram, limit: int = 20) -> None:
    rows = db.execute(
        """
        SELECT * FROM outbox AS message
        WHERE due_at <= ? AND NOT EXISTS (
            SELECT 1 FROM outbox AS earlier
            WHERE earlier.due_at > ? AND earlier.id < message.id
              AND json_extract(earlier.payload, '$.chat_id') =
                  json_extract(message.payload, '$.chat_id')
        )
        ORDER BY id LIMIT ?
        """,
        (int(time.time()), int(time.time()), limit),
    ).fetchall()

    for row in rows:
        try:
            method, payload = row["method"], json.loads(row["payload"])
            if method == NOTICE_METHOD:
                method, payload = "sendMessage", active_notice(db, **payload)
            if payload is not None:
                api.call(method, **payload)
        except TelegramError as error:
            logging.warning("Сообщение в очереди %s. %s", row["id"], error)
            if error.code == 0 or error.code == 429 or error.code >= 500:
                delay = max(error.retry_after, min(60, 2 ** min(6, row["attempts"] + 1)))
                due_at = int(time.time()) + delay
                with db:
                    db.execute(
                        "UPDATE outbox SET due_at = ?, attempts = attempts + 1 WHERE id = ?",
                        (due_at, row["id"]),
                    )
                    if error.code == 429:
                        db.execute("UPDATE outbox SET due_at = ? WHERE due_at < ?", (due_at, due_at))
                return
        with db:
            db.execute("DELETE FROM outbox WHERE id = ?", (row["id"],))
