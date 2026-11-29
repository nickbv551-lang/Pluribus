import asyncio
import hashlib
import hmac
import json
import re
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from js import AbortSignal, Object, fetch
from pyodide.ffi import create_proxy, to_js
from workers import Blob, DurableObject, FormData, Response, WorkerEntrypoint

from admin_auth import AUTH_SCHEMA, LOGIN_TTL, SESSION_TTL, AdminAuth
from pluribus.active import NOTICE_METHOD, active_notice
from pluribus.admin_data import activity_filters, activity_page, migrate_welcome, save_welcome, welcome_settings
from pluribus.bot import Bot, COMMANDS, fits, welcome_messages
from pluribus.sharing import share_controls
from pluribus.storage import SCHEMA, queue


HOURS_48 = 48 * 3600
LOGIN_COOKIE = "__Host-pluribus-login"
SESSION_COOKIE = "__Host-pluribus-session"
MAX_WELCOME_PHOTO = 5 * 1024 * 1024


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def fetchone(self):
        rows = self.cursor.next()
        return None if rows.done else rows.value

    def fetchall(self):
        return self.cursor.toArray()


class Database:
    def __init__(self, sql):
        self.sql = sql

    def execute(self, query, params=()):
        return Cursor(self.sql.exec(query, *params))


class TelegramFailure(Exception):
    def __init__(self, code=0, retry_after=0):
        self.code = code
        self.retry_after = retry_after


def admin_key(env):
    key = getattr(env, "PLURIBUS_ADMIN_KEY", "") or ""
    return key if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key) else ""


def admin_telegram_id(env):
    value = getattr(env, "PLURIBUS_ADMIN_TELEGRAM_ID", "") or ""
    if re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) < 2**52:
        return int(value)
    return None


def read_cookie(request, name):
    try:
        value = SimpleCookie(request.headers.get("Cookie") or "").get(name)
    except CookieError:
        return ""
    return value.value if value else ""


def cookie(name, token, ttl):
    return {"Set-Cookie": f"{name}={token}; Path=/; Max-Age={ttl}; Secure; HttpOnly; SameSite=Strict"}


def telegram_token(env):
    token = getattr(env, "TELEGRAM_BOT_TOKEN", "") or ""
    return token if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) else ""


def webhook_secret(token):
    return hmac.new(token.encode(), b"pluribus-telegram-webhook", hashlib.sha256).hexdigest()


def matches(actual, expected):
    return hmac.compare_digest(actual.encode(), expected.encode())


async def telegram(token, method, *, form=None, **payload):
    options = {"method": "POST", "signal": AbortSignal.timeout(12000 if form else 7000)}
    if form is None:
        options["headers"] = {"Content-Type": "application/json"}
        options["body"] = json.dumps(payload, ensure_ascii=False)
    else:
        options["body"] = form.js_object
    try:
        response = await fetch(
            f"https://api.telegram.org/bot{token}/{method}",
            to_js(options, dict_converter=Object.fromEntries),
        )
        data = (await response.json()).to_py()
    except Exception:
        raise TelegramFailure() from None
    if not data.get("ok"):
        raise TelegramFailure(
            data.get("error_code", response.status), data.get("parameters", {}).get("retry_after", 0),
        )
    return data["result"]


def json_reply(data, status=200, headers=None):
    return Response.json(data, status=status, headers={"Cache-Control": "no-store", **(headers or {})})


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        url = urlsplit(request.url)
        method = request.method
        if url.path == "/healthz" and method == "GET":
            return json_reply({"ok": True})

        if url.path == "/telegram" and method == "POST":
            token = telegram_token(self.env)
            provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
            if not token or not matches(provided, webhook_secret(token)):
                return json_reply({"error": "Forbidden"}, 403)
            payload = await request.text()
            try:
                update = json.loads(payload)
                update_id = update["update_id"]
                if type(update_id) is not int or not 0 <= update_id < 2**53:
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                return json_reply({"error": "Invalid update"}, 400)
            await self.env.PLURIBUS.getByName("pluribus").ingest(payload)
            callback = update.get("callback_query")
            if callback:
                try:
                    await telegram(token, "answerCallbackQuery", callback_query_id=callback["id"])
                except TelegramFailure:
                    pass
            return json_reply({"ok": True})

        db = self.env.PLURIBUS.getByName("pluribus")
        if url.path in {"/admin/login", "/admin/login/start", "/admin/login/finish", "/admin/logout"}:
            return await self.login(request, url, db)
        if url.path not in {
            "/admin/status", "/admin/connect", "/admin/welcome", "/admin/welcome/preview", "/admin/activity",
        }:
            return json_reply({"error": "Not found"}, 404)
        return await self.admin(request, url, db)

    async def login(self, request, url, db):
        origin = request.headers.get("Origin")
        same_origin = f"{url.scheme}://{url.netloc}"
        if (origin and origin != same_origin) or (request.method == "POST" and origin != same_origin):
            return json_reply({"error": "Forbidden origin"}, 403)
        if url.path == "/admin/login" and request.method == "GET":
            return json_reply(json.loads(await db.login_state(read_cookie(request, SESSION_COOKIE))))
        if request.method != "POST":
            return json_reply({"error": "Method not allowed"}, 405)

        if url.path == "/admin/login/start":
            result = json.loads(await db.begin_login())
            if not result:
                return json_reply({"error": "Вход через Telegram пока недоступен."}, 503)
            browser_token = result.pop("browser")
            return json_reply(result, headers=cookie(LOGIN_COOKIE, browser_token, LOGIN_TTL))
        if url.path == "/admin/login/finish":
            state, token = json.loads(await db.finish_login(read_cookie(request, LOGIN_COOKIE)))
            headers = cookie(SESSION_COOKIE, token, SESSION_TTL) if token else None
            return json_reply({"state": state}, headers=headers)
        if url.path == "/admin/logout":
            await db.logout(read_cookie(request, SESSION_COOKIE))
            return json_reply({"ok": True}, headers=cookie(SESSION_COOKIE, "", 0))
        return json_reply({"error": "Method not allowed"}, 405)

    async def admin(self, request, url, db):
        origin = request.headers.get("Origin")
        allowed_origin = self.env.ADMIN_ORIGIN
        same_origin = f"{url.scheme}://{url.netloc}"
        if origin and origin not in {allowed_origin, same_origin}:
            return json_reply({"error": "Forbidden origin"}, 403)
        cors = {
            "Access-Control-Allow-Origin": allowed_origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization",
            "Vary": "Origin",
        }
        if request.method == "OPTIONS":
            return Response(None, status=204, headers=cors)

        if getattr(self.env, "PLURIBUS_ADMIN_TELEGRAM_ID", ""):
            if request.method == "POST" and origin != same_origin:
                return json_reply({"error": "Forbidden origin"}, 403)
            if origin not in {None, same_origin} or not await db.has_session(read_cookie(request, SESSION_COOKIE)):
                return json_reply({"error": "Войдите через Telegram."}, 401, cors)
        else:
            key = admin_key(self.env)
            if not key:
                return json_reply({"error": "В Cloudflare нужно задать секрет PLURIBUS_ADMIN_KEY."}, 503, cors)
            authorization = request.headers.get("Authorization") or ""
            if not matches(authorization, f"Bearer {key}"):
                return json_reply({"error": "Проверьте ключ доступа."}, 401, cors)
        token = telegram_token(self.env)
        callback_url = f"https://{url.netloc}/telegram"

        if url.path == "/admin/activity" and request.method == "GET":
            try:
                filters = activity_filters(url.query)
            except ValueError:
                return json_reply({"error": "Проверьте фильтры журнала."}, 400, cors)
            return json_reply(json.loads(await db.activity(json.dumps(filters))), headers=cors)

        if url.path == "/admin/welcome" and request.method == "GET":
            return json_reply(json.loads(await db.welcome()), headers=cors)

        if url.path in {"/admin/welcome", "/admin/welcome/preview"} and request.method == "POST":
            return await self.edit_welcome(request, db, cors, preview=url.path.endswith("/preview"))

        if url.path == "/admin/status" and request.method == "GET":
            status = json.loads(await db.stats())
            status["tokenConfigured"] = bool(token)
            status["webhook"] = "unconfigured"
            if token:
                try:
                    info = await telegram(token, "getWebhookInfo")
                except TelegramFailure:
                    status["webhook"] = "unavailable"
                else:
                    current_url = info.get("url")
                    if current_url == callback_url:
                        status["webhook"] = "connected"
                    elif current_url:
                        status["webhook"] = "other"
                    status["pendingUpdates"] = info.get("pending_update_count", 0)
                    status["lastTelegramError"] = info.get("last_error_date")
            return json_reply(status, headers=cors)

        if url.path == "/admin/connect" and request.method == "POST":
            if not token:
                message = "В Cloudflare нужно задать секрет TELEGRAM_BOT_TOKEN."
                return json_reply({"error": message}, 503, cors)
            try:
                current = (await telegram(token, "getWebhookInfo")).get("url")
                if current and current != callback_url:
                    message = "Бот уже подключён к другому адресу. Сначала отключите прежний webhook."
                    return json_reply({"error": message}, 409, cors)
                me = await telegram(token, "getMe")
                await telegram(token, "setMyCommands", commands=COMMANDS)
                await db.set_username(me["username"])
                await telegram(
                    token, "setWebhook", url=callback_url, secret_token=webhook_secret(token),
                    max_connections=1, allowed_updates=["message", "callback_query"],
                )
            except TelegramFailure as error:
                message = (
                    "Telegram отклонил токен." if error.code in {401, 404}
                    else "Telegram временно не подтвердил подключение. Попробуйте снова."
                )
                return json_reply({"error": message}, 502, cors)
            return json_reply({"username": me["username"]}, headers=cors)

        return json_reply({"error": "Method not allowed"}, 405, cors)

    async def edit_welcome(self, request, db, cors, *, preview):
        size = request.headers.get("Content-Length") or ""
        if size.isdecimal() and int(size) > MAX_WELCOME_PHOTO + 65536:
            return json_reply({"error": "Фото должно быть меньше 5 МБ."}, 413, cors)
        try:
            form = await request.form_data()
        except (TypeError, ValueError, OSError):
            return json_reply({"error": "Форму приветствия не удалось прочитать."}, 400, cors)
        text = form.get("text")
        if not isinstance(text, str) or not text.strip() or not fits(text.strip(), 3000):
            return json_reply({"error": "Введите приветствие длиной до 3000 символов."}, 400, cors)
        text = text.strip()
        remove = form.get("remove") == "1"
        # A missing FormData field can be JavaScript null rather than Python None.
        upload = form["photo"] if "photo" in form else None
        if upload is not None and (
            remove or not isinstance(upload, Blob) or not 0 < upload.size <= MAX_WELCOME_PHOTO
            or upload.content_type not in {"image/jpeg", "image/png"}
        ):
            return json_reply({"error": "Выберите фото JPG или PNG до 5 МБ."}, 400, cors)

        owner = admin_telegram_id(self.env)
        token = telegram_token(self.env)
        if (upload is not None or preview) and not (owner and token):
            message = "Для фото и предпросмотра подключите бота и укажите Telegram ID администратора."
            return json_reply({"error": message}, 503, cors)

        photo = "" if remove else None
        if upload is not None:
            try:
                result = await telegram(token, "sendPhoto", form=FormData({"chat_id": str(owner), "photo": upload}))
            except TelegramFailure:
                message = "Telegram не принял фото. Проверьте файл и убедитесь, что открыт чат с ботом."
                return json_reply({"error": message}, 502, cors)
            photo = result["photo"][-1]["file_id"]

        if preview:
            # Telegram already delivered the uploaded photo to the administrator.
            error = await db.preview_welcome(text, "" if upload is not None else photo)
            if error:
                if error in {400, 403}:
                    message = "Telegram не принял предпросмотр. Откройте чат с ботом, нажмите /start и проверьте фото."
                elif error == 429:
                    message = "Telegram ограничил частоту отправки. Подождите немного и попробуйте снова."
                else:
                    message = "Telegram пока не подтвердил отправку. Попробуйте немного позже."
                return json_reply({"error": message}, 502, cors)
            return json_reply({"ok": True}, headers=cors)
        await db.set_welcome(text, photo)
        return json_reply(json.loads(await db.welcome()), headers=cors)


class PluribusStore(DurableObject):
    def __init__(self, ctx, env):
        self.ctx = ctx
        self.env = env
        self.db = Database(ctx.storage.sql)
        self.alarm_lock = asyncio.Lock()
        self.db.execute(SCHEMA)
        self.transaction(lambda: migrate_welcome(self.db))
        self.db.execute(AUTH_SCHEMA)
        self.auth = AdminAuth(self.db, admin_telegram_id(env))
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS seen_updates (id INTEGER PRIMARY KEY, received_at INTEGER NOT NULL)",
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS seen_updates_by_time ON seen_updates(received_at)")

    async def set_username(self, username):
        self.db.execute(
            "INSERT INTO settings VALUES ('username', ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (username,),
        )
        await self.schedule_outbox()

    def username(self):
        row = self.db.execute("SELECT value FROM settings WHERE name = 'username'").fetchone()
        return row["value"] if row else ""

    def welcome_video(self):
        row = self.db.execute("SELECT value FROM settings WHERE name = 'welcome_video'").fetchone()
        return json.loads(row["value"]) if row and row["value"].startswith("{") else None

    def transaction(self, operation):
        callback = create_proxy(operation)
        try:
            return self.ctx.storage.transactionSync(callback)
        finally:
            callback.destroy()

    def login_state(self, token):
        enabled = bool(getattr(self.env, "PLURIBUS_ADMIN_TELEGRAM_ID", ""))
        return json.dumps({
            "enabled": enabled,
            "ready": self.auth.owner is not None and bool(self.username()) and bool(telegram_token(self.env)),
            "authenticated": self.auth.owner is not None and self.auth.valid(token),
        })

    def begin_login(self):
        username = self.username()
        if self.auth.owner is None or not username or not telegram_token(self.env):
            return "{}"
        browser, telegram_code, code = json.loads(self.transaction(lambda: json.dumps(self.auth.start())))
        return json.dumps({
            "browser": browser, "url": f"https://t.me/{username}?start=admin_{telegram_code}",
            "code": code, "expiresIn": LOGIN_TTL,
        })

    def finish_login(self, token):
        if self.auth.owner is None:
            return json.dumps(("denied", ""))
        return self.transaction(lambda: json.dumps(self.auth.finish(token)))

    def has_session(self, token):
        return self.auth.owner is not None and self.auth.valid(token)

    def logout(self, token):
        self.auth.logout(token)

    def welcome(self):
        current = welcome_settings(self.db)
        return json.dumps({"text": current["text"], "hasPhoto": bool(current["photo"])}, ensure_ascii=False)

    def set_welcome(self, text, photo):
        save_welcome(self.db, text, photo)

    async def preview_welcome(self, text, photo):
        current = welcome_settings(self.db)
        draft = {"text": text, "photo": current["photo"] if photo is None else photo}
        token = telegram_token(self.env)
        try:
            for method, payload in welcome_messages(self.auth.owner, draft):
                await telegram(token, method, **payload)
        except TelegramFailure as error:
            return error.code or 502
        return 0

    def activity(self, filters):
        return json.dumps(activity_page(self.db, json.loads(filters)), ensure_ascii=False)

    def stats(self):
        totals = dict(self.db.execute(
            """
            SELECT (SELECT COUNT(*) FROM users) AS users,
                   (SELECT COUNT(*) / 2 FROM contacts) AS connections,
                   (SELECT COUNT(*) FROM pings) AS pings,
                   (SELECT COUNT(*) FROM outbox) AS queued,
                   (SELECT MAX(received_at) FROM seen_updates) AS lastUpdate
            """,
        ).fetchone())
        totals["responses"] = {
            row["status"]: row["total"]
            for row in self.db.execute("SELECT status, COUNT(*) AS total FROM deliveries GROUP BY status").fetchall()
        }
        totals["username"] = self.username()
        return json.dumps(totals)

    async def ingest(self, payload):
        update = json.loads(payload)
        username = self.username()
        if not username:
            raise RuntimeError("Pluribus bot setup is incomplete")

        def apply():
            now = int(time.time())
            self.db.execute("DELETE FROM seen_updates WHERE received_at < ?", (now - HOURS_48,))
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO seen_updates VALUES (?, ?) RETURNING id", (update["update_id"], now),
            ).fetchone()
            if inserted:
                commands = json.dumps(COMMANDS, ensure_ascii=False)
                changed = self.db.execute(
                    """INSERT INTO settings VALUES ('telegram_commands', ?)
                       ON CONFLICT(name) DO UPDATE SET value = excluded.value
                       WHERE settings.value <> excluded.value RETURNING name""", (commands,),
                ).fetchone()
                if changed:
                    queue(self.db, "setMyCommands", commands=COMMANDS)
            if inserted and not self.auth.telegram_update(update):
                Bot(self.db, username, welcome_video=self.welcome_video(),
                    share_page=getattr(self.env, "SHARE_PAGE_URL", "")).handle_update(update)

        self.transaction(apply)
        await self.schedule_outbox()

    async def schedule_outbox(self):
        # An earlier message may delay later messages for the same recipient.
        next_message = self.db.execute(
            """
            SELECT MIN(due_at) AS due_at FROM outbox AS message
            WHERE NOT EXISTS (
                SELECT 1 FROM outbox AS earlier WHERE earlier.id < message.id
                AND json_extract(earlier.payload, '$.chat_id') = json_extract(message.payload, '$.chat_id')
            )
            """,
        ).fetchone()
        if next_message["due_at"] is None:
            return
        now_ms = int(time.time() * 1000)
        deadline = max(now_ms + 1, next_message["due_at"] * 1000)
        scheduled = await self.ctx.storage.getAlarm()
        if scheduled is None or scheduled > deadline:
            await self.ctx.storage.setAlarm(deadline)

    async def alarm(self, *args):
        if not telegram_token(self.env):
            return
        async with self.alarm_lock:
            await self.deliver_outbox()
            await self.schedule_outbox()

    async def prepare_share(self, token, row, payload):
        chat_id = payload["chat_id"]
        try:
            prepared = await telegram(token, "savePreparedInlineMessage", user_id=chat_id,
                                      result=payload["result"], allow_user_chats=True,
                                      allow_group_chats=True, allow_channel_chats=True)
        except TelegramFailure as error:
            if error.code not in {400, 403, 404}:
                raise
            prepared = None
        controls = share_controls(chat_id, payload["controls"], self.env.SHARE_PAGE_URL, prepared)
        self.db.execute("UPDATE outbox SET method='sendMessage', payload=? WHERE id=?",
                        (json.dumps(controls, ensure_ascii=False), row["id"]))

    async def deliver_outbox(self):
        token = telegram_token(self.env)
        if not token:
            return
        for _ in range(12):
            row = self.db.execute(
                """
                SELECT * FROM outbox AS message WHERE due_at <= ? AND NOT EXISTS (
                    SELECT 1 FROM outbox AS earlier WHERE earlier.id < message.id
                    AND json_extract(earlier.payload, '$.chat_id') = json_extract(message.payload, '$.chat_id')
                )
                ORDER BY id LIMIT 1
                """,
                (int(time.time()),),
            ).fetchone()
            if not row:
                break
            try:
                payload = json.loads(row["payload"])
                if row["method"] == "prepareShare":
                    await self.prepare_share(token, row, payload)
                    continue
                method = row["method"]
                if method == NOTICE_METHOD:
                    method, payload = "sendMessage", active_notice(self.db, **payload)
                if payload is not None:
                    await telegram(token, method, **payload)
            except TelegramFailure as error:
                print(f"Outbox message {row['id']}: Telegram status {error.code}.")
                if not error.code or error.code == 429 or error.code >= 500:
                    delay = max(error.retry_after, min(60, 2 ** min(6, row["attempts"] + 1)))
                    due_at = int(time.time()) + delay
                    self.db.execute(
                        "UPDATE outbox SET due_at = ?, attempts = attempts + 1 WHERE id = ?",
                        (due_at, row["id"]),
                    )
                    if error.code == 429:
                        self.db.execute("UPDATE outbox SET due_at = ? WHERE due_at < ?", (due_at, due_at))
                        break
                    continue
            self.db.execute("DELETE FROM outbox WHERE id = ?", (row["id"],))
