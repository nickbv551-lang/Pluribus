import secrets
import time
from html import escape

from .admin_data import log_activity, welcome_settings
from .active import ActivePings, duration_buttons
from .guide import show_guide
from .matrix import ACTIONS, CELLS, MATRIX, MATRIX_LABELS, button, chat_button, label
from .storage import last_update, message_payload, queue, remember_update, send


RESPONSES = {
    "accept": "accepted",
    "decline": "declined",
    "details": "details",
}
CONTACT_PAGE_SIZE = 6
INVITATION_TTL = 7 * 24 * 3600

COMMANDS = [
    {"command": "start", "description": "Открыть меню Pluribus"},
    {"command": "ping", "description": "Создать пинг"},
    {"command": "browse", "description": "Пинги моей сети"},
    {"command": "mine", "description": "Мои активные пинги"},
    {"command": "help", "description": "Как это работает"},
    {"command": "network", "description": "Моя сеть"},
    {"command": "cancel", "description": "Отменить текущее действие"},
]


def response_buttons(ping_id, preview=False):
    return [[
        button("Посмотреть", f"view:{ping_id}") if preview else button("Принять", f"accept:{ping_id}"),
        button("Отказаться", f"decline:{ping_id}"),
    ]]


def ping_heading(ping_id, sender, cell):
    return f"Пинг №{ping_id} от {label(sender)}\n{cell} · {CELLS[cell]}"


def fits(text, limit):
    return len(text.encode("utf-16-le")) // 2 <= limit


def welcome_messages(owner, welcome):
    if welcome["photo"]:
        yield "sendPhoto", {"chat_id": owner, "photo": welcome["photo"]}
    widths = tuple(map(len, ACTIONS))
    header = " " * 11 + " ".join(ACTIONS)
    rows = [
        f"{subject:11}" + " ".join(f"{row + str(column):^{width}}" for column, width in enumerate(widths, 1))
        for (row, _), subject in zip(MATRIX, MATRIX_LABELS)
    ]
    matrix = "\n".join(line.rstrip() for line in [header, *rows])
    yield "sendMessage", message_payload(
        owner,
        f"{escape(welcome['text'])}\n\n<b>Матрица намерений</b>\n<pre>{matrix}</pre>",
        [
            [button("Создать пинг", "new"), button("Пинги моей сети", "browse:all")],
            [button("Мои пинги", "mine"), button("Моя сеть", "network")],
            [button("Как это работает", "help")],
        ],
        parse_mode="HTML",
    )


class Bot:
    def __init__(self, db, username, *, welcome_video=None):
        self.db = db
        self.username = username
        self.active = ActivePings(db)
        self.welcome_video = welcome_video

    def process_update(self, update):
        with self.db:
            update_id = update["update_id"]
            previous_id = last_update(self.db)
            if previous_id is not None and update_id <= previous_id:
                return
            self.handle_update(update)
            remember_update(self.db, update_id)

    def handle_update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message") if callback else update.get("message")
        if message and message["chat"]["type"] == "private":
            person = callback["from"] if callback else message["from"]
            owner = person["id"]
            self.db.execute(
                """
                INSERT INTO users VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name = excluded.name, username = excluded.username
                """,
                (owner, person["first_name"].strip()[:64] or "Участник", person.get("username")),
            )
            if callback:
                self.callback(owner, callback.get("data", ""))
            else:
                self.message(owner, message)

    def message(self, owner, message):
        text = message.get("text", "")
        parts = text.split(maxsplit=1)
        command = parts[0].split("@", 1)[0] if parts and parts[0].startswith("/") else ""
        if command == "/start":
            self.start(owner, parts[1] if len(parts) == 2 else "")
        elif command == "/ping":
            self.start_ping(owner)
        elif command == "/network":
            self.network(owner)
        elif command == "/browse":
            self.active.matrix(owner, "all")
        elif command == "/mine":
            self.active.mine(owner)
        elif command == "/help":
            show_guide(self.db, owner)
        elif command == "/cancel":
            self.clear_drafts(owner)
            send(self.db, owner, "Действие отменено. Чтобы открыть меню, нажмите /start.")
        elif self.db.execute("SELECT 1 FROM reply_drafts WHERE owner = ?", (owner,)).fetchone():
            self.send_clarification(owner, text)
        else:
            self.save_content(owner, message)

    def start(self, owner, payload):
        show_video = self.welcome_video and not self.db.execute(
            "SELECT 1 FROM activity_log WHERE actor = ? AND action = 'start' LIMIT 1",
            (owner,),
        ).fetchone()
        log_activity(self.db, owner, "start")
        if show_video:
            queue(self.db, "sendVideo", chat_id=owner, supports_streaming=True, **self.welcome_video)
        invited = payload.startswith("join_")
        if show_video or not invited:
            self.menu(owner)
        if invited:
            self.offer_invitation(owner, payload[5:])

    def callback(self, owner, data):
        action, _, arguments = data.partition(":")
        if action == "new":
            self.start_ping(owner)
        elif action == "network":
            self.network(owner)
        elif action == "invite":
            self.create_invitation(owner)
        elif action == "join":
            self.accept_invitation(owner, arguments)
        elif action == "menu":
            self.menu(owner)
        elif action == "help":
            show_guide(self.db, owner, arguments)
        elif action in {"browse", "results", "mine", "manage", "term", "close"}:
            self.active.navigate(owner, action, arguments)
        elif action in {"cell", "audience", "send", "cancel", "mode", "duration", "publish"}:
            token, _, value = arguments.partition(":")
            self.edit_draft(owner, action, token, value)
        elif (action == "view" or action in RESPONSES) and arguments.isascii() and arguments.isdecimal():
            self.respond(owner, int(arguments), action)
        elif action == "reply":
            ping_id, _, recipient = arguments.partition(":")
            if all(value.isascii() and value.isdecimal() for value in (ping_id, recipient)):
                self.start_clarification(owner, int(ping_id), int(recipient))

    def menu(self, owner):
        for method, payload in welcome_messages(owner, welcome_settings(self.db)):
            queue(self.db, method, **payload)

    def contacts(self, owner, peer=None):
        return self.db.execute(
            """
            SELECT users.* FROM contacts JOIN users ON users.id = contacts.peer_id
            WHERE user_id = ? AND (? IS NULL OR peer_id = ?)
            ORDER BY users.name COLLATE NOCASE, users.id
            """,
            (owner, peer, peer),
        ).fetchall()

    def network(self, owner):
        total = self.db.execute(
            "SELECT COUNT(*) AS total FROM contacts WHERE user_id = ?", (owner,),
        ).fetchone()["total"]
        send(
            self.db, owner,
            f"Участников в вашей сети: {total}. Приглашение можно использовать один раз.",
            [[button("Создать ссылку-приглашение", "invite")]],
        )

    def create_invitation(self, owner):
        token = secrets.token_urlsafe(16)
        now = int(time.time())
        self.db.execute("DELETE FROM invitations WHERE expires_at <= ?", (now,))
        self.db.execute("INSERT INTO invitations VALUES (?, ?, ?)", (token, owner, now + INVITATION_TTL))
        url = f"https://t.me/{self.username}?start=join_{token}"
        send(self.db, owner, f"Отправьте эту ссылку знакомому. Она действует 7 дней.\n\n{url}")

    def invitation(self, token):
        return self.db.execute(
            """
            SELECT users.* FROM invitations JOIN users ON users.id = invitations.owner
            WHERE token = ? AND expires_at > ?
            """,
            (token, int(time.time())),
        ).fetchone()

    def offer_invitation(self, owner, token):
        inviter = self.invitation(token)
        if not inviter:
            send(self.db, owner, "Приглашение уже использовано или истекло. Попросите новую ссылку.")
        elif inviter["id"] == owner:
            send(self.db, owner, "Это ваше приглашение. Отправьте ссылку знакомому.")
        else:
            send(
                self.db, owner,
                f'{label(inviter)} приглашает вас в свою сеть. После добавления вы сможете '
                "отправлять друг другу пинги.",
                [[button("Добавить в сеть", f"join:{token}")]],
            )

    def accept_invitation(self, owner, token):
        inviter = self.invitation(token)
        if not inviter or inviter["id"] == owner:
            self.offer_invitation(owner, token)
            return
        peer = inviter["id"]
        self.db.execute("DELETE FROM invitations WHERE token = ?", (token,))
        added = self.db.execute(
            "INSERT OR IGNORE INTO contacts VALUES (?, ?), (?, ?) RETURNING user_id",
            (owner, peer, peer, owner),
        ).fetchall()
        send(
            self.db, owner, f'{label(inviter)} в вашей сети.',
            [[button("Создать пинг", "new")]],
        )
        if added:
            log_activity(self.db, owner, "joined")
            person = self.db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
            send(self.db, peer, f'{label(person)} добавился в вашу сеть.')

    def clear_drafts(self, owner):
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        self.db.execute("DELETE FROM reply_drafts WHERE owner = ?", (owner,))

    def start_ping(self, owner):
        self.clear_drafts(owner)
        token = secrets.token_urlsafe(9)
        self.db.execute("INSERT INTO drafts (owner, token) VALUES (?, ?)", (owner, token))
        rows = [
            [button(f"{row}{column} {action}", f"cell:{token}:{row}{column}")
             for column, action in enumerate(ACTIONS, 1)]
            for row, _ in MATRIX
        ]
        rows.append([button("Отменить", f"cancel:{token}")])
        send(
            self.db, owner,
            "Выберите одно намерение.\n\nA — ресурс\nB — информация\nC — состояние",
            rows,
        )

    def edit_draft(self, owner, action, token, value):
        draft = self.db.execute(
            "SELECT * FROM drafts WHERE owner = ? AND token = ?", (owner, token),
        ).fetchone()
        if not draft:
            send(self.db, owner, "Этот черновик уже закрыт. Новый пинг можно создать через /ping.")
        elif action == "cancel":
            self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
            send(self.db, owner, "Пинг отменён. Чтобы начать заново, нажмите /ping.")
        elif action == "cell" and not draft["cell"] and value in CELLS:
            self.db.execute("UPDATE drafts SET cell = ? WHERE owner = ?", (value, owner))
            send(self.db, owner, f"{value} · {CELLS[value]}\n\nОтправьте текст, голосовое или видео.")
        elif action == "duration" and draft["kind"]:
            send(self.db, owner, "На сколько оставить пинг в сети? Обычно — на 3 часа.",
                 duration_buttons(f"publish:{token}") + [[button("Назад", f"mode:{token}")]])
        elif action == "publish" and draft["kind"]:
            self.active.publish(owner, draft, value)
        elif action == "mode" and draft["kind"]:
            self.show_mode(owner, draft)
        elif action == "audience" and draft["kind"] and value.isascii() and value.isdecimal():
            self.show_audience(owner, draft, int(value))
        elif action == "send" and draft["kind"]:
            self.publish(owner, draft, value)

    def save_content(self, owner, message):
        draft = self.db.execute("SELECT * FROM drafts WHERE owner = ?", (owner,)).fetchone()
        if not draft or not draft["cell"]:
            send(self.db, owner, "Чтобы начать, нажмите /ping и выберите намерение.")
            return
        if draft["kind"]:
            self.show_mode(owner, draft)
            return
        if message.get("text", "").strip():
            kind, content, caption = "text", message["text"], ""
        elif message.get("voice"):
            kind, content, caption = "voice", message["voice"]["file_id"], message.get("caption", "")
        elif message.get("video"):
            kind, content, caption = "video", message["video"]["file_id"], message.get("caption", "")
        else:
            send(self.db, owner, "Для пинга подойдёт текст, голосовое сообщение или обычное видео.")
            return
        self.db.execute(
            "UPDATE drafts SET kind = ?, content = ?, caption = ? WHERE owner = ?",
            (kind, content, caption, owner),
        )
        self.show_mode(owner, draft)

    def show_mode(self, owner, draft):
        token = draft["token"]
        send(self.db, owner, "Как поделиться пингом? Активный пинг появится в матрице знакомых.", [
            [button("Отправить сейчас", f"audience:{token}:0")],
            [button("Оставить активным в моей сети", f"duration:{token}")],
            [button("Отменить", f"cancel:{token}")],
        ])

    def show_audience(self, owner, draft, page=0):
        token = draft["token"]
        contacts = self.contacts(owner)
        if not contacts:
            send(
                self.db, owner, "Пинг сохранён. Добавьте знакомого в сеть и обновите список.",
                [
                    [button("Создать ссылку-приглашение", "invite")],
                    [button("Обновить список", f"audience:{token}:0")],
                    [button("Отменить", f"cancel:{token}")],
                ],
            )
            return

        end_page = (len(contacts) - 1) // CONTACT_PAGE_SIZE
        page = min(page, end_page)
        first = page * CONTACT_PAGE_SIZE
        rows = [[button(f"Отправить в мою сеть ({len(contacts)})", f"send:{token}:network")]]
        rows.extend(
            [button(label(peer), f'send:{token}:{peer["id"]}')]
            for peer in contacts[first:first + CONTACT_PAGE_SIZE]
        )
        navigation = []
        if page > 0:
            navigation.append(button("‹ Назад", f"audience:{token}:{page - 1}"))
        if page < end_page:
            navigation.append(button("Далее ›", f"audience:{token}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([button("Отменить", f"cancel:{token}")])
        send(self.db, owner, "Кому отправить пинг? Нажатие сразу отправит его выбранной аудитории.", rows)

    def publish(self, owner, draft, audience):
        if audience == "network":
            recipients = self.contacts(owner)
        elif audience.isascii() and audience.isdecimal():
            recipients = self.contacts(owner, int(audience))
        else:
            return
        if not recipients:
            self.show_audience(owner, draft)
            return

        ping_id = self.db.execute(
            "INSERT INTO pings (owner, cell, kind, content, caption) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (owner, draft["cell"], draft["kind"], draft["content"], draft["caption"]),
        ).fetchone()["id"]
        log_activity(self.db, owner, "sent", ping_id)
        sender = self.db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
        heading = ping_heading(ping_id, sender, draft["cell"])
        buttons = response_buttons(ping_id, preview=True)
        for peer in recipients:
            recipient = peer["id"]
            self.db.execute(
                "INSERT INTO deliveries (ping_id, recipient) VALUES (?, ?)", (ping_id, recipient),
            )
            self.db.execute(
                "INSERT INTO delivery_previews (ping_id, recipient) VALUES (?, ?)", (ping_id, recipient),
            )
            send(self.db, recipient, heading, buttons)
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        send(self.db, owner, f"Пинг №{ping_id} поставлен в очередь. Получателей: {len(recipients)}.")

    def queue_ping(self, recipient, ping, heading, buttons):
        media = ping["kind"]
        content = ping["content"] if media == "text" else ping["caption"]
        combined = f"{heading}\n\n{content}" if content else heading
        if not fits(combined, 4096 if media == "text" else 1024):
            send(self.db, recipient, heading)
            combined = content
        if media == "text":
            send(self.db, recipient, combined, buttons)
        else:
            queue(
                self.db, {"voice": "sendVoice", "video": "sendVideo"}[media],
                chat_id=recipient, **{media: ping["content"]}, caption=combined,
                reply_markup={"inline_keyboard": buttons},
            )

    def respond(self, recipient, ping_id, action):
        active = self.active.is_published(ping_id)
        if active and not self.active.prepare_response(recipient, ping_id, action):
            return
        sender = self.db.execute(
            """
            SELECT users.*, pings.cell, pings.kind, pings.content, pings.caption,
                   deliveries.status, delivery_previews.viewed
            FROM deliveries
            JOIN pings ON pings.id = deliveries.ping_id
            JOIN users ON users.id = pings.owner
            LEFT JOIN delivery_previews USING (ping_id, recipient)
            WHERE deliveries.ping_id = ? AND deliveries.recipient = ?
            """,
            (ping_id, recipient),
        ).fetchone()
        if not sender:
            return
        if sender["status"] in {"accepted", "declined"}:
            send(self.db, recipient, "Этот отклик уже учтён.")
            return

        if action == "view":
            if sender["viewed"] == 0 or active:
                self.db.execute(
                    "UPDATE delivery_previews SET viewed = 1 WHERE ping_id = ? AND recipient = ?",
                    (ping_id, recipient),
                )
                heading = ping_heading(ping_id, sender, sender["cell"])
                buttons = response_buttons(ping_id)
                if active:
                    buttons[0][0] = button("Откликнуться", f"accept:{ping_id}")
                self.queue_ping(recipient, sender, heading, buttons)
                if not sender["viewed"]:
                    log_activity(self.db, recipient, "viewed", ping_id)
            elif sender["viewed"]:
                send(self.db, recipient, "Этот пинг уже открыт.")
            return

        status = RESPONSES[action]
        if status == "accepted" and sender["viewed"] == 0:
            send(self.db, recipient, "Сначала нажмите «Посмотреть».")
            return
        # Only messages sent before previews offered to request details.
        if status == "details" and sender["viewed"] is not None:
            return
        if sender["status"] == status:
            send(self.db, recipient, "Этот отклик уже учтён.")
            return

        self.db.execute(
            "UPDATE deliveries SET status = ? WHERE ping_id = ? AND recipient = ?",
            (status, ping_id, recipient),
        )
        log_activity(self.db, recipient, status, ping_id)
        peer = self.db.execute("SELECT * FROM users WHERE id = ?", (recipient,)).fetchone()
        if status == "details":
            send(
                self.db, sender["id"], f'{label(peer)} просит подробности к пингу №{ping_id}.',
                [[button("Ответить", f"reply:{ping_id}:{recipient}")]],
            )
            send(self.db, recipient, "Запрос подробностей отправлен автору.")
        elif status == "accepted":
            send(
                self.db, sender["id"], f'{label(peer)} принял(а) пинг №{ping_id}.',
                [[chat_button(peer)]],
            )
            send(self.db, recipient, "Пинг принят. Договориться о звонке можно в чате.", [[chat_button(sender)]])
        else:
            send(self.db, recipient, "Пинг отклонён.")

    def pending_clarification(self, owner, ping_id, recipient):
        return self.db.execute(
            """
            SELECT 1 FROM deliveries JOIN pings ON pings.id = deliveries.ping_id
            WHERE pings.owner = ? AND ping_id = ? AND recipient = ?
              AND status = 'details' AND clarification IS NULL
            """,
            (owner, ping_id, recipient),
        ).fetchone()

    def start_clarification(self, owner, ping_id, recipient):
        if not self.pending_clarification(owner, ping_id, recipient):
            send(self.db, owner, "Запрос подробностей уже закрыт.")
            return
        self.db.execute(
            """
            INSERT INTO reply_drafts VALUES (?, ?, ?)
            ON CONFLICT(owner) DO UPDATE SET ping_id = excluded.ping_id, recipient = excluded.recipient
            """,
            (owner, ping_id, recipient),
        )
        send(self.db, owner, f"Напишите подробности к пингу №{ping_id} одним сообщением. Отмена — /cancel.")

    def send_clarification(self, owner, text):
        reply = self.db.execute("SELECT * FROM reply_drafts WHERE owner = ?", (owner,)).fetchone()
        ping_id, recipient = reply["ping_id"], reply["recipient"]
        if not text.strip():
            send(self.db, owner, "Подробности можно отправить текстом.")
            return
        self.db.execute("DELETE FROM reply_drafts WHERE owner = ?", (owner,))
        if not self.pending_clarification(owner, ping_id, recipient):
            send(self.db, owner, "Запрос подробностей уже закрыт.")
            return
        self.db.execute(
            "UPDATE deliveries SET clarification = ? WHERE ping_id = ? AND recipient = ?",
            (text, ping_id, recipient),
        )
        heading = f"Подробности к пингу №{ping_id}"
        if fits(f"{heading}\n\n{text}", 4096):
            text = f"{heading}\n\n{text}"
        else:
            send(self.db, recipient, heading)
        send(self.db, recipient, text, response_buttons(ping_id))
        send(self.db, owner, "Подробности отправлены.")
