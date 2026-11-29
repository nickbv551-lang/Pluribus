import secrets
import time

from .admin_data import log_activity
from .matrix import button, chat_button, label, marked_label, navigation_row
from .sharing import INVITE, POST, cached_video, share_controls
from .storage import queue, send


PAGE_SIZE = 6


class Network:
    def __init__(self, db, username, welcome_video=None, share_page=""):
        self.db = db
        self.username = username
        self.welcome_video = welcome_video
        self.share_page = share_page

    def menu(self, owner):
        counts = self.db.execute("""
            SELECT (SELECT COUNT(DISTINCT actor) FROM activity_log WHERE action = 'start') AS total,
                   (SELECT COUNT(*) FROM contacts WHERE user_id = ?) AS members,
                   (SELECT COUNT(*) FROM close_contacts WHERE user_id = ?) AS favorites
        """, (owner, owner)).fetchone()
        send(self.db, owner, f'В боте — {counts["total"]} · В твоём круге — {counts["members"]} · Близких — {counts["favorites"]}', [
            [button("Список", "net:list"), button("Близкие", "net:favorites")],
            [button("Пригласить", "net:share"), button("Заявки в мой круг", "net:requests")],
            [button("Заблокированные", "net:blocked")],
        ])

    def navigate(self, owner, arguments):
        action, _, value = arguments.partition(":")
        if action == "share":
            self.share_menu(owner)
        elif action in {"group", "post"}:
            self.share_card(owner, personal=action == "group")
        elif action == "revoke":
            removed = self.db.execute("DELETE FROM group_invites WHERE owner = ? AND token = ? RETURNING owner",
                                      (owner, value)).fetchone()
            text = "Ссылка закрыта. Уже поданные заявки ждут твоего решения." if removed else "Эта ссылка уже закрыта."
            send(self.db, owner, text, back="net:share")
        elif action == "ask":
            self.group_offer(owner, value, submit=True)
        elif action in {"list", "favorites", "people", "blocked", "requests"} and (not value or self.valid_number(value)):
            if action != "requests":
                self.people(owner, int(value or 0), action)
            else:
                self.requests(owner, int(value or 0))
        elif action == "card":
            peer, _, context = value.partition(":")
            section, _, offset = context.partition(":")
            if self.valid_number(peer):
                parent = f"net:{section}:{offset}" if section in {"list", "favorites", "blocked"} and self.valid_number(offset) else "net:list"
                self.relationship(owner, int(peer), action, parent)
        elif action in {"remove", "removeok", "ban", "banok", "unban"} and self.valid_number(value):
            self.relationship(owner, int(value), action)
        elif action in {"yesmeet", "nomeet", "addmeet"} and self.valid_number(value):
            self.meeting_action(owner, int(value), action)
        elif action in {"review", "approve", "skip"} and self.valid_number(value):
            self.review(owner, int(value), action)
        elif action in {"star", "unstar"}:
            peer, _, page = value.partition(":")
            if self.valid_number(peer) and self.valid_number(page):
                if action == "star":
                    self.db.execute("""INSERT OR IGNORE INTO close_contacts
                                       SELECT user_id, peer_id FROM contacts WHERE user_id = ? AND peer_id = ?""",
                                    (owner, int(peer)))
                else:
                    self.db.execute("DELETE FROM close_contacts WHERE user_id = ? AND peer_id = ?", (owner, int(peer)))
                self.people(owner, int(page), "people")

    @staticmethod
    def valid_number(value):
        return value.isascii() and value.isdecimal() and len(value) <= 16 and int(value) < 2**53

    def people(self, owner, offset, section):
        titles = {"list": "Список", "favorites": "Близкие", "people": "Выбрать близких", "blocked": "Заблокированные"}
        if section == "blocked":
            query = "SELECT u.*, 0 AS starred FROM blocks b JOIN users u ON u.id = b.peer WHERE b.owner = ?"
        else:
            query = """SELECT u.*, f.peer_id IS NOT NULL AS starred FROM contacts c JOIN users u ON u.id = c.peer_id
                       LEFT JOIN close_contacts f ON f.user_id = c.user_id AND f.peer_id = c.peer_id WHERE c.user_id = ?"""
            if section == "favorites":
                query += " AND f.peer_id IS NOT NULL"
        people = self.db.execute(query + " ORDER BY u.name COLLATE NOCASE, u.id LIMIT ? OFFSET ?",
                                 (owner, PAGE_SIZE + 1, offset)).fetchall()
        rows = []
        for person in people[:PAGE_SIZE]:
            target = f'net:card:{person["id"]}:{section}:{offset}'
            if section == "people":
                action = "unstar" if person["starred"] else "star"
                target = f'net:{action}:{person["id"]}:{offset}'
            rows.append([button(marked_label(person, person["starred"]), target)])
        nav = []
        if offset:
            nav.append(button("‹ Предыдущая страница", f"net:{section}:{max(0, offset - PAGE_SIZE)}"))
        if len(people) > PAGE_SIZE:
            nav.append(button("Дальше ›", f"net:{section}:{offset + PAGE_SIZE}"))
        if nav:
            rows.append(nav)
        if section == "favorites":
            rows.append([button("Выбрать близких", "net:people")])
        parent = "net:favorites" if section == "people" else "network"
        prompt = "Нажми на имя." if len(people) else "Пока никого нет."
        if section == "people" and len(people):
            prompt = "Нажми на имя, чтобы поставить или снять личную ⭐."
        send(self.db, owner, titles[section] + "\n\n" + prompt, rows, back=parent)

    def blocked(self, owner, peer):
        return self.db.execute("SELECT 1 FROM blocks WHERE (owner=? AND peer=?) OR (owner=? AND peer=?)",
                               (owner, peer, peer, owner)).fetchone() is not None

    def connected(self, owner, peer):
        return self.db.execute("SELECT 1 FROM contacts WHERE user_id=? AND peer_id=?", (owner, peer)).fetchone() is not None

    def relationship(self, owner, peer, action, parent="net:list"):
        if owner == peer:
            return
        mine = self.db.execute("SELECT 1 FROM blocks WHERE owner=? AND peer=?", (owner, peer)).fetchone()
        if action == "unban":
            self.db.execute("DELETE FROM blocks WHERE owner=? AND peer=?", (owner, peer))
            self.people(owner, 0, "blocked")
            return
        if mine:
            person = self.db.execute("SELECT * FROM users WHERE id=?", (peer,)).fetchone()
            send(self.db, owner, label(person), [[button("Разблокировать", f"net:unban:{peer}")]], back=parent if parent.startswith("net:blocked") else "net:blocked")
            return
        if self.blocked(owner, peer):
            send(self.db, owner, "Карточка недоступна.")
            return
        connected = self.connected(owner, peer)
        known = self.db.execute("""
            SELECT 1 FROM former_contacts WHERE owner=? AND peer=?
            UNION ALL SELECT 1 FROM deliveries d JOIN pings p ON p.id=d.ping_id
                WHERE (d.recipient=? AND p.owner=?) OR (d.recipient=? AND p.owner=?)
            UNION ALL SELECT 1 FROM network_requests WHERE owner=? AND applicant=? LIMIT 1
        """, (owner, peer, owner, peer, peer, owner, owner, peer)).fetchone()
        if not connected and not known:
            send(self.db, owner, "Карточка недоступна.")
            return
        person = self.db.execute("SELECT * FROM users WHERE id=?", (peer,)).fetchone()
        if action in {"ban", "remove"}:
            if action == "remove" and not connected:
                return
            verb = "Заблокировать" if action == "ban" else "Удалить из круга"
            consequence = ("Вы больше не сможете видеть пинги друг друга или отправлять заявки."
                           if action == "ban" else "Связь и личные звёзды исчезнут у обоих. Публичные пинги останутся доступны.")
            send(self.db, owner, f"{verb} — {label(person)}? {consequence}",
                 [[button(verb, f"net:{action}ok:{peer}")]], back=f"net:card:{peer}")
        elif action in {"removeok", "banok"}:
            if action == "removeok" and not connected:
                return
            if action == "banok":
                self.db.execute("INSERT OR IGNORE INTO blocks VALUES (?,?)", (owner, peer))
            self.disconnect(owner, peer)
            rows = []
            if action == "removeok":
                rows.insert(0, [button("Заблокировать", f"net:ban:{peer}")])
            send(self.db, owner, "Связь удалена." if action == "removeok" else "Пользователь заблокирован.", rows, back="network")
        else:
            rows = []
            if connected:
                starred = self.db.execute("SELECT 1 FROM close_contacts WHERE user_id=? AND peer_id=?", (owner, peer)).fetchone()
                rows.extend([[chat_button(person)], [button("Убрать из близких" if starred else "Добавить в близкие",
                             f'net:{"unstar" if starred else "star"}:{peer}:0')],
                             [button("Удалить из моего круга", f"net:remove:{peer}")]])
            rows.append([button("Заблокировать", f"net:ban:{peer}")])
            send(self.db, owner, label(person), rows, back=parent)

    def disconnect(self, owner, peer):
        pair = (owner, peer, peer, owner)
        self.db.execute("""DELETE FROM outbox WHERE id IN
                           (SELECT message FROM outbox_pairs WHERE first_user=? AND second_user=?)""",
                        tuple(sorted((owner, peer))))
        self.db.execute("INSERT OR IGNORE INTO former_contacts VALUES (?,?),(?,?)", pair)
        self.db.execute("DELETE FROM close_contacts WHERE (user_id=? AND peer_id=?) OR (user_id=? AND peer_id=?)", pair)
        self.db.execute("DELETE FROM contacts WHERE (user_id=? AND peer_id=?) OR (user_id=? AND peer_id=?)", pair)
        self.db.execute("""UPDATE meetings SET state='revoked' WHERE (author=? AND viewer=?) OR (author=? AND viewer=?)""", pair)
        self.db.execute("""UPDATE network_requests SET status='skipped', token='retired:' || id
                           WHERE (owner=? AND applicant=?) OR (owner=? AND applicant=?)""", pair)
        self.db.execute("""UPDATE deliveries SET status='declined' WHERE status IN ('pending','details') AND
                           ((recipient=? AND ping_id IN (SELECT id FROM pings WHERE owner=?))
                           OR (recipient=? AND ping_id IN (SELECT id FROM pings WHERE owner=?)))""", pair)

    def share_menu(self, owner):
        send(self.db, owner, "Что отправить?", [
            [button("Пригласить в мой круг", "net:group")],
            [button("Поделиться ботом", "net:post")],
        ], back="network")

    def share_card(self, owner, personal):
        url = f"https://t.me/{self.username}"
        controls = []
        if personal:
            self.db.execute("INSERT OR IGNORE INTO group_invites VALUES (?, ?)", (owner, secrets.token_urlsafe(16)))
            token = self.db.execute("SELECT token FROM group_invites WHERE owner = ?", (owner,)).fetchone()["token"]
            url += f"?start=group_{token}"
            controls = [[button("Закрыть ссылку", f"net:revoke:{token}")], [button("Заявки в мой круг", "net:requests")]]
        controls.append(navigation_row("net:share"))
        caption = (INVITE if personal else POST) + "\n\n" + url
        markup = {"inline_keyboard": [[{"text": "Попроситься в круг" if personal else "Открыть бота", "url": url}]]}
        if self.welcome_video:
            queue(self.db, "sendVideo", chat_id=owner, **self.welcome_video,
                  supports_streaming=True, caption=caption, reply_markup=markup)
        else:
            send(self.db, owner, caption, markup["inline_keyboard"], back=None)
        if self.share_page and self.welcome_video:
            result = cached_video(self.welcome_video["video"], caption, markup, personal)
            queue(self.db, "prepareShare", chat_id=owner, result=result, controls=controls)
        else:
            queue(self.db, "sendMessage", **share_controls(owner, controls))

    def group_offer(self, applicant, token, submit=False):
        self.offer(applicant, token, submit, legacy=False)

    def offer(self, applicant, token, submit, legacy):
        if legacy:
            inviter = self.db.execute("""SELECT u.* FROM invitations i JOIN users u ON u.id=i.owner
                                         WHERE token=? AND expires_at>?""", (token, int(time.time()))).fetchone()
        else:
            inviter = self.db.execute("SELECT u.* FROM group_invites g JOIN users u ON u.id=g.owner WHERE token=?",
                                      (token,)).fetchone()
        if not inviter:
            send(self.db, applicant, "Эта ссылка закрыта. Попроси знакомого прислать действующее приглашение.")
            return
        owner = inviter["id"]
        if self.blocked(owner, applicant):
            send(self.db, applicant, "Приглашение недоступно.")
            return
        if owner == applicant:
            send(self.db, applicant, "Это твоя ссылка. Перешли её своим знакомым.")
            return
        if self.db.execute("SELECT 1 FROM contacts WHERE user_id = ? AND peer_id = ?", (owner, applicant)).fetchone():
            send(self.db, applicant, f'{label(inviter)} уже в твоём круге.')
            return
        if not submit:
            send(self.db, applicant, f'{label(inviter)} приглашает тебя в свой круг. Хочешь отправить заявку?',
                 [[button("Попроситься в круг", (f"join:{token}" if legacy else f"net:ask:{token}"))]])
            return
        self.request(applicant, owner, token)
        if legacy:
            self.db.execute("DELETE FROM invitations WHERE token=?", (token,))

    def request(self, applicant, owner, token):
        if self.connected(applicant, owner) or self.blocked(applicant, owner):
            send(self.db, applicant, "Заявка недоступна.")
            return
        new = self.db.execute("""INSERT OR IGNORE INTO network_requests (owner, applicant, token, status)
                                 VALUES (?, ?, ?, 'pending') RETURNING id""", (owner, applicant, token)).fetchone()
        if new:
            self.review(owner, new["id"], "review")
        send(self.db, applicant, "Заявка отправлена." if new else "Ты уже подавал заявку.")

    def requests(self, owner, cursor):
        found = self.db.execute("""
            SELECT r.id, u.name, u.username FROM network_requests r JOIN users u ON u.id = r.applicant
            WHERE r.owner = ? AND r.status = 'pending' AND (? = 0 OR r.id < ?) ORDER BY r.id DESC LIMIT ?
        """, (owner, cursor, cursor, PAGE_SIZE + 1)).fetchall()
        rows = [[button(label(row), f'net:review:{row["id"]}')] for row in found[:PAGE_SIZE]]
        if len(found) > PAGE_SIZE:
            rows.append([button("Ещё заявки", f'net:requests:{found[PAGE_SIZE - 1]["id"]}')])
        send(self.db, owner, "Заявки в твой круг. Выбери имя." if found else "Открытых заявок пока нет.", rows, back="network")

    def review(self, owner, request_id, action):
        person = self.db.execute("""
            SELECT u.* FROM network_requests r JOIN users u ON u.id = r.applicant
            WHERE r.id = ? AND r.owner = ? AND r.status = 'pending'
        """, (request_id, owner)).fetchone()
        if not person or self.blocked(owner, person["id"]):
            send(self.db, owner, "Эта заявка уже закрыта или недоступна.")
        elif action == "review":
            send(self.db, owner, f'{label(person)} хочет добавиться в твой круг.', [
                [button("Добавить", f"net:approve:{request_id}"), button("Пропустить", f"net:skip:{request_id}")],
                [button("Заблокировать", f'net:ban:{person["id"]}')],
            ], peer=person["id"], back="net:requests")
        elif action == "skip":
            self.db.execute("UPDATE network_requests SET status = 'skipped' WHERE id = ?", (request_id,))
            send(self.db, owner, "Заявка пропущена.", back="net:requests")
        else:
            inviter = self.db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
            self.connect(person["id"], inviter)

    def offer_meeting(self, author, viewer, ping_id):
        meeting = self.db.execute(
            """INSERT OR IGNORE INTO meetings(ping_id,author,viewer,state) VALUES (?,?,?,'waiting') RETURNING id""",
            (ping_id, author, viewer),
        ).fetchone()
        if meeting:
            person = self.db.execute("SELECT * FROM users WHERE id=?", (viewer,)).fetchone()
            mid = meeting["id"]
            send(self.db, author, f"{label(person)} откликается на твой пинг №{ping_id}. Принять отклик?", [
                [button("Принять", f"net:yesmeet:{mid}"), button("Пропустить", f"net:nomeet:{mid}")],
                [button("Заблокировать", f"net:ban:{viewer}")],
            ], peer=viewer)
        send(self.db, viewer, "Отклик отправлен. Если автор примет его, у вас появятся кнопки для знакомства.")

    def meeting_action(self, actor, mid, action):
        meeting = self.db.execute("SELECT * FROM meetings WHERE id=? AND (author=? OR viewer=?)",
                                  (mid, actor, actor)).fetchone()
        if not meeting:
            return
        author, viewer = meeting["author"], meeting["viewer"]
        other = viewer if actor == author else author
        if self.blocked(actor, other) or self.connected(actor, other):
            send(self.db, actor, "Это действие уже недоступно.")
            return
        if action == "addmeet":
            if meeting["state"] == "accepted":
                self.request(actor, other, f"meeting:{mid}")
            else:
                send(self.db, actor, "Для заявки нужен новый взаимно принятый пинг.")
            return
        if actor != author or meeting["state"] != "waiting":
            return
        ping = meeting["ping_id"]
        live = self.db.execute("""SELECT 1 FROM active_pings WHERE ping_id=? AND closed=0
                                  AND (expires_at=0 OR expires_at>?)""", (ping, int(time.time()))).fetchone()
        if not live:
            send(self.db, actor, "Срок пинга закончился или автор закрыл его.")
            return
        accepted = action == "yesmeet"
        self.db.execute("UPDATE meetings SET state=? WHERE id=?", ("accepted" if accepted else "skipped", mid))
        self.db.execute("UPDATE deliveries SET status=? WHERE ping_id=? AND recipient=?",
                        ("accepted" if accepted else "declined", ping, viewer))
        if not accepted:
            send(self.db, actor, "Отклик пропущен.")
            return
        log_activity(self.db, author, "accepted", ping)
        for recipient, peer in ((author, viewer), (viewer, author)):
            person = self.db.execute("SELECT * FROM users WHERE id=?", (peer,)).fetchone()
            send(self.db, recipient, f"Пинг №{ping} принят вами обоими. Твой собеседник — {label(person)}.", [
                [chat_button(person)], [button("Добавить в мой круг", f"net:addmeet:{mid}")],
                [button("Заблокировать", f"net:ban:{peer}")],
            ], peer=peer)

    def connect(self, owner, inviter):
        peer = inviter["id"]
        self.db.execute("""UPDATE meetings SET state='revoked' WHERE state='waiting' AND
                           ((author=? AND viewer=?) OR (author=? AND viewer=?))""", (owner, peer, peer, owner))
        self.db.execute("""UPDATE network_requests SET status = 'joined' WHERE status = 'pending' AND
                           ((owner = ? AND applicant = ?) OR (owner = ? AND applicant = ?))""", (owner, peer, peer, owner))
        added = self.db.execute(
            "INSERT OR IGNORE INTO contacts VALUES (?, ?), (?, ?) RETURNING user_id",
            (owner, peer, peer, owner),
        ).fetchall()
        send(
            self.db, owner, f'{label(inviter)} в вашем круге.',
            [[button("Создать пинг", "new")]], peer=peer,
        )
        if added:
            log_activity(self.db, owner, "joined")
            person = self.db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
            send(self.db, peer, f'{label(person)} добавился в ваш круг.', peer=owner)
