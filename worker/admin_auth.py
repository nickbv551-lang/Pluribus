import hashlib
import re
import secrets
import time

from pluribus.bot import button
from pluribus.storage import send


LOGIN_TTL = 10 * 60
SESSION_TTL = 30 * 24 * 3600
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_logins (
    browser_hash TEXT PRIMARY KEY,
    telegram_hash TEXT UNIQUE NOT NULL,
    code TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    approved_by INTEGER
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    owner INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
"""


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class AdminAuth:
    def __init__(self, db, owner):
        self.db = db
        self.owner = owner

    def start(self):
        now = int(time.time())
        browser, telegram = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(1000000):06d}"
        self.db.execute("DELETE FROM admin_logins WHERE expires_at <= ?", (now,))
        self.db.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
        self.db.execute(
            "INSERT INTO admin_logins (browser_hash, telegram_hash, code, expires_at) VALUES (?, ?, ?, ?)",
            (digest(browser), digest(telegram), code, now + LOGIN_TTL),
        )
        return browser, telegram, code

    def telegram_update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message") if callback else update.get("message")
        if not message or message["chat"]["type"] != "private":
            return False
        person = callback["from"] if callback else message["from"]
        if message["chat"]["id"] != person["id"]:
            return False

        if callback:
            prefix = "admin_login:"
            action = callback.get("data", "")
        else:
            prefix = "/start admin_"
            action = message.get("text", "")
        if not action.startswith(prefix):
            return False

        token = action[len(prefix):]
        if not TOKEN.fullmatch(token):
            return True
        user = person["id"]
        if user != self.owner:
            send(self.db, user, "Вход доступен только администратору Pluribus.")
            return True
        login = self.db.execute(
            "SELECT code, approved_by FROM admin_logins WHERE telegram_hash = ? AND expires_at > ?",
            (digest(token), int(time.time())),
        ).fetchone()
        if not login or login["approved_by"] is not None:
            send(self.db, user, "Запрос уже обработан или истёк. Начните новый вход в панели.")
        elif callback:
            self.db.execute(
                "UPDATE admin_logins SET approved_by = ? WHERE telegram_hash = ?",
                (user, digest(token)),
            )
            send(self.db, user, "Вход подтверждён. Вернитесь в браузер.")
        else:
            send(
                self.db, user,
                "Подтвердите вход в админ-панель Pluribus, если вы сами начали вход "
                f"и в браузере показан код {login['code']}.",
                [[button("Подтвердить", f"admin_login:{token}")]],
            )
        return True

    def finish(self, browser):
        if not TOKEN.fullmatch(browser):
            return "expired", ""
        now = int(time.time())
        browser_hash = digest(browser)
        login = self.db.execute(
            "SELECT approved_by FROM admin_logins WHERE browser_hash = ? AND expires_at > ?",
            (browser_hash, now),
        ).fetchone()
        if not login:
            return "expired", ""
        user = login["approved_by"]
        if user is None:
            return "pending", ""
        self.db.execute("DELETE FROM admin_logins WHERE browser_hash = ?", (browser_hash,))
        if user != self.owner:
            return "denied", ""
        token = secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO admin_sessions VALUES (?, ?, ?)", (digest(token), user, now + SESSION_TTL))
        return "authenticated", token

    def valid(self, token):
        if not TOKEN.fullmatch(token):
            return False
        return self.db.execute(
            "SELECT 1 FROM admin_sessions WHERE token_hash = ? AND owner = ? AND expires_at > ?",
            (digest(token), self.owner, int(time.time())),
        ).fetchone() is not None

    def logout(self, token):
        if TOKEN.fullmatch(token):
            self.db.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (digest(token),))
