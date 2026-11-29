import secrets
from html import escape

from .admin_data import log_activity, welcome_settings
from .active import MODES, ActivePings, duration_buttons, number
from .guide import show_guide
from .matrix import ACTIONS, CELLS, MATRIX, MATRIX_LABELS, button, chat_button, label, navigation_row, ping_heading, response_buttons
from .network import Network
from .storage import last_update, message_payload, queue, remember_update, send


RESPONSES = {
    "accept": "accepted",
    "decline": "declined",
    "details": "details",
}
CONTACT_PAGE_SIZE = 6

COMMANDS = [
    {"command": "start", "description": "Открыть меню Pluribus"},
    {"command": "menu", "description": "Главное меню"},
    {"command": "ping", "description": "Создать пинг"},
    {"command": "browse", "description": "Поиск пингов"},
    {"command": "mine", "description": "Мои активные пинги"},
    {"command": "help", "description": "Как это работает"},
    {"command": "circle", "description": "Мой круг"},
    {"command": "cancel", "description": "Отменить текущее действие"},
]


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
            [button("Создать пинг", "new"), button("Поиск пингов", "browse:all")],
            [button("Мои пинги", "mine"), button("Мой круг", "network")],
            [button("Как это работает", "help")],
        ],
        parse_mode="HTML",
    )


class Bot:
    def __init__(self, db, username, *, welcome_video=None, share_page=""):
        self.db = db
        self.username = username
        self.active = ActivePings(db)
        self.network = Network(db, username, welcome_video, share_page)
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
        elif command in {"/circle", "/network"}:
            self.network.menu(owner)
        elif command == "/browse":
            self.active.matrix(owner, "all")
        elif command == "/mine":
            self.active.mine(owner)
        elif command == "/help":
            show_guide(self.db, owner)
        elif command in {"/menu", "/cancel"}:
            self.home(owner)
        elif self.db.execute("SELECT 1 FROM reply_drafts WHERE owner = ?", (owner,)).fetchone():
            self.send_clarification(owner, text)
        else:
            self.save_content(owner, message)

    def start(self, owner, payload):
        log_activity(self.db, owner, "start")
        if self.welcome_video:
            queue(self.db, "sendVideo", chat_id=owner, supports_streaming=True, **self.welcome_video)
        invited = payload.startswith(("join_", "group_"))
        if self.welcome_video or not invited:
            self.menu(owner)
        if payload.startswith("join_"):
            self.network.offer(owner, payload[5:], submit=False, legacy=True)
        elif payload.startswith("group_"):
            self.network.group_offer(owner, payload[6:])

    def callback(self, owner, data):
        action, _, arguments = data.partition(":")
        if action == "new":
            self.start_ping(owner, arguments)
        elif action == "network":
            self.network.menu(owner)
        elif action == "invite":
            self.network.share_menu(owner)
        elif action == "join":
            self.network.offer(owner, arguments, submit=True, legacy=True)
        elif action == "net":
            self.network.navigate(owner, arguments)
        elif action == "menu":
            self.home(owner)
        elif action == "help":
            show_guide(self.db, owner, arguments)
        elif action == "open":
            ping, _, listing = arguments.partition(":")
            parts = listing.split(":")
            if number(ping) and len(parts) == 3 and parts[0] in MODES and parts[1] in CELLS and number(parts[2]):
                self.respond(owner, int(ping), "view", back=f"results:{listing}")
        elif action in {"browse", "results", "mine", "manage", "term", "close"}:
            self.active.navigate(owner, action, arguments)
        elif action in {"cell", "pick", "compose", "replace", "audience", "send", "cancel", "mode", "duration", "publish", "public"}:
            token, _, value = arguments.partition(":")
            self.edit_draft(owner, action, token, value)
        elif (action == "view" or action in RESPONSES) and arguments.isascii() and arguments.isdecimal():
            self.respond(owner, int(arguments), action)
        elif action == "reply":
            ping_id, _, recipient = arguments.partition(":")
            if all(value.isascii() and value.isdecimal() for value in (ping_id, recipient)):
                self.start_clarification(owner, int(ping_id), int(recipient))

    def home(self, owner):
        self.clear_drafts(owner)
        self.menu(owner)

    def menu(self, owner):
        for method, payload in welcome_messages(owner, welcome_settings(self.db)):
            queue(self.db, method, **payload)

    def contacts(self, owner, peer=None):
        return self.db.execute(
            """
            SELECT users.*, EXISTS (
                SELECT 1 FROM close_contacts f WHERE f.user_id = contacts.peer_id AND f.peer_id = contacts.user_id
            ) AS marked_sender FROM contacts JOIN users ON users.id = contacts.peer_id
            WHERE user_id = ? AND (? IS NULL OR peer_id = ?)
            ORDER BY users.name COLLATE NOCASE, users.id
            """,
            (owner, peer, peer),
        ).fetchall()

    def clear_drafts(self, owner):
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        self.db.execute("DELETE FROM reply_drafts WHERE owner = ?", (owner,))

    def start_ping(self, owner, parent=""):
        self.clear_drafts(owner)
        token = secrets.token_urlsafe(9)
        self.db.execute("INSERT INTO drafts (owner, token) VALUES (?, ?)", (owner, token))
        if parent == "mine" or (parent.startswith("browse:") and parent.removeprefix("browse:") in MODES):
            self.db.execute("INSERT INTO draft_parents VALUES (?,?)", (owner, parent))
        self.choose_cell(owner, token)

    def choose_cell(self, owner, token):
        rows = [
            [button(f"{row}{column} {action}", f"cell:{token}:{row}{column}")
             for column, action in enumerate(ACTIONS, 1)]
            for row, _ in MATRIX
        ]
        send(
            self.db, owner,
            "Выберите одно намерение.\n\nA — ресурс\nB — информация\nC — состояние",
            rows, back=f"cancel:{token}",
        )

    def compose(self, owner, draft):
        token = draft["token"]
        rows = []
        prompt = "Отправьте текст, голосовое или видео."
        if draft["kind"]:
            prompt = "Сообщение уже добавлено. Можно продолжить с ним или заменить его."
            rows = [[button("Продолжить", f"mode:{token}"), button("Заменить сообщение", f"replace:{token}")]]
        send(self.db, owner, f'{draft["cell"]} · {CELLS[draft["cell"]]}\n\n{prompt}', rows, back=f"pick:{token}")

    def edit_draft(self, owner, action, token, value):
        draft = self.db.execute(
            "SELECT * FROM drafts WHERE owner = ? AND token = ?", (owner, token),
        ).fetchone()
        if action == "cancel":
            parent = None
            if draft:
                parent = self.db.execute("SELECT screen FROM draft_parents WHERE owner=?", (owner,)).fetchone()
                self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
            if parent:
                self.callback(owner, parent["screen"])
            else:
                self.menu(owner)
        elif not draft:
            send(self.db, owner, "Этот черновик уже закрыт. Новый пинг можно создать через /ping.")
        elif action == "pick":
            self.choose_cell(owner, token)
        elif action == "cell" and value in CELLS:
            # Rotate the token so older send buttons cannot submit a reclassified draft.
            new_token = secrets.token_urlsafe(9)
            updated = self.db.execute("UPDATE drafts SET cell=?, token=? WHERE owner=? RETURNING *",
                                      (value, new_token, owner)).fetchone()
            self.compose(owner, updated)
        elif action == "compose" and draft["cell"]:
            self.compose(owner, draft)
        elif action == "replace" and draft["cell"]:
            new_token = secrets.token_urlsafe(9)
            updated = self.db.execute("UPDATE drafts SET kind=NULL, content=NULL, caption=NULL, token=? "
                                      "WHERE owner=? RETURNING *", (new_token, owner)).fetchone()
            self.compose(owner, updated)
        elif action == "duration" and draft["kind"]:
            send(self.db, owner, "На сколько оставить пинг активным? Обычно — на 3 часа.",
                 duration_buttons(f'{"public" if value == "public" else "publish"}:{token}'), back=f"mode:{token}")
        elif action in {"publish", "public"} and draft["kind"]:
            self.active.publish(owner, draft, value, public=action == "public")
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
        send(self.db, owner, "Кому показать пинг? Получатели увидят уведомление с твоим именем и ячейкой.", [
            [button("Отправить сейчас", f"audience:{token}:0")],
            [button("Только моему кругу", f"duration:{token}")],
            [button("Всем в боте", f"duration:{token}:public")],
        ], back=f"compose:{token}")

    def show_audience(self, owner, draft, page=0):
        token = draft["token"]
        contacts = self.contacts(owner)
        if not contacts:
            send(
                self.db, owner, "Пинг сохранён. Добавьте знакомого в круг и обновите список.",
                [
                    [button("Пригласить", "invite")],
                    [button("Обновить список", f"audience:{token}:0")],
                ], back=f"mode:{token}",
            )
            return

        end_page = (len(contacts) - 1) // CONTACT_PAGE_SIZE
        page = min(page, end_page)
        first = page * CONTACT_PAGE_SIZE
        rows = [[button(f"Отправить в мой круг ({len(contacts)})", f"send:{token}:network")]]
        rows.extend(
            [button(label(peer), f'send:{token}:{peer["id"]}')]
            for peer in contacts[first:first + CONTACT_PAGE_SIZE]
        )
        navigation = []
        if page > 0:
            navigation.append(button("‹ Предыдущая страница", f"audience:{token}:{page - 1}"))
        if page < end_page:
            navigation.append(button("Далее ›", f"audience:{token}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        send(self.db, owner, "Кому отправить пинг? Нажатие сразу отправит его выбранной аудитории.", rows, back=f"mode:{token}")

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
        buttons = response_buttons(ping_id, preview=True)
        for peer in recipients:
            recipient = peer["id"]
            self.db.execute(
                "INSERT INTO deliveries (ping_id, recipient) VALUES (?, ?)", (ping_id, recipient),
            )
            self.db.execute(
                "INSERT INTO delivery_previews (ping_id, recipient) VALUES (?, ?)", (ping_id, recipient),
            )
            send(self.db, recipient, ping_heading(ping_id, sender, draft["cell"], peer["marked_sender"]), buttons, peer=owner)
        self.db.execute("DELETE FROM drafts WHERE owner = ?", (owner,))
        send(self.db, owner, f"Пинг №{ping_id} поставлен в очередь. Получателей: {len(recipients)}.")

    def queue_ping(self, recipient, ping, heading, buttons, back):
        media = ping["kind"]
        content = ping["content"] if media == "text" else ping["caption"]
        combined = f"{heading}\n\n{content}" if content else heading
        if not fits(combined, 4096 if media == "text" else 1024):
            send(self.db, recipient, heading, peer=ping["id"])
            combined = content
        if media == "text":
            send(self.db, recipient, combined, buttons, peer=ping["id"], back=back)
        else:
            queue(
                self.db, {"voice": "sendVoice", "video": "sendVideo"}[media],
                chat_id=recipient, peer=ping["id"], **{media: ping["content"]}, caption=combined,
                reply_markup={"inline_keyboard": [*buttons, navigation_row(back)]},
            )

    def respond(self, recipient, ping_id, action, back="menu"):
        active = self.active.is_published(ping_id)
        if active and not self.active.prepare_response(recipient, ping_id, action):
            return
        sender = self.db.execute(
            """
            SELECT users.*, pings.cell, pings.kind, pings.content, pings.caption,
                   deliveries.status, delivery_previews.viewed, EXISTS (
                       SELECT 1 FROM close_contacts f WHERE f.user_id = deliveries.recipient AND f.peer_id = pings.owner
                   ) AS marked_sender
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
        connected = self.network.connected(recipient, sender["id"])
        if not active and not connected:
            send(self.db, recipient, "Этот пинг больше недоступен.")
            return
        if sender["status"] in {"accepted", "declined"}:
            send(self.db, recipient, "Этот отклик уже учтён.")
            return

        if self.db.execute("SELECT 1 FROM meetings WHERE ping_id=? AND viewer=? AND state='waiting'", (ping_id, recipient)).fetchone():
            send(self.db, recipient, "Отклик уже отправлен.")
            return
        if action == "view":
            if sender["viewed"] == 0 or active:
                self.db.execute(
                    "UPDATE delivery_previews SET viewed = 1 WHERE ping_id = ? AND recipient = ?",
                    (ping_id, recipient),
                )
                heading = ping_heading(ping_id, sender, sender["cell"], sender["marked_sender"])
                buttons = response_buttons(ping_id)
                if active:
                    buttons[0][0] = button("Откликнуться", f"accept:{ping_id}")
                if not connected:
                    buttons.append([button("Заблокировать", f'net:ban:{sender["id"]}')])
                self.queue_ping(recipient, sender, heading, buttons, back)
                if not sender["viewed"]:
                    log_activity(self.db, recipient, "viewed", ping_id)
            elif sender["viewed"]:
                send(self.db, recipient, "Этот пинг уже открыт.")
            return

        status = RESPONSES[action]
        if status == "accepted" and sender["viewed"] == 0:
            send(self.db, recipient, "Сначала нажмите «Посмотреть».")
            return
        if status == "accepted" and not connected:
            self.network.offer_meeting(sender["id"], recipient, ping_id)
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
                [[button("Ответить", f"reply:{ping_id}:{recipient}")]], peer=recipient,
            )
            send(self.db, recipient, "Запрос подробностей отправлен автору.")
        elif status == "accepted":
            send(
                self.db, sender["id"], f'{label(peer)} принял(а) пинг №{ping_id}.',
                [[chat_button(peer)]], peer=recipient,
            )
            send(self.db, recipient, "Пинг принят. Договориться о звонке можно в чате.", [[chat_button(sender)]], peer=sender["id"])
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
        send(self.db, owner, f"Напишите подробности к пингу №{ping_id} одним сообщением. Чтобы выйти, нажмите «В главное меню».")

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
            send(self.db, recipient, heading, peer=owner)
        send(self.db, recipient, text, response_buttons(ping_id), peer=owner)
        send(self.db, owner, "Подробности отправлены.")
