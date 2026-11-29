import secrets
import time
from urllib.parse import urlencode

from .admin_data import log_activity
from .matrix import button, label, marked_label
from .storage import send


INVITATION_TTL = 7 * 24 * 3600
PAGE_SIZE = 6


def share_button(url):
    return {"text": "Поделиться ссылкой", "url": "https://t.me/share/url?" + urlencode({"url": url})}


class Network:
    def __init__(self, db, username):
        self.db = db
        self.username = username

    def menu(self, owner):
        total = self.db.execute("SELECT COUNT(*) AS n FROM contacts WHERE user_id = ?", (owner,)).fetchone()["n"]
        send(self.db, owner, f"Моя сеть · {total}\n\nВ «Близких» можно отметить знакомых личной звездой.", [
            [button("Близкие", "net:people")],
            [button("Пригласить одного", "invite"), button("Пригласить нескольких", "net:group")],
            [button("Заявки", "net:requests")],
        ])

    def navigate(self, owner, arguments):
        action, _, value = arguments.partition(":")
        if action == "group":
            self.group_link(owner)
        elif action == "revoke":
            removed = self.db.execute("DELETE FROM group_invites WHERE owner = ? AND token = ? RETURNING owner",
                                      (owner, value)).fetchone()
            text = "Ссылка закрыта. Уже поданные заявки ждут твоего решения." if removed else "Эта ссылка уже закрыта."
            send(self.db, owner, text, [[button("Моя сеть", "network")]])
        elif action == "ask":
            self.group_offer(owner, value, submit=True)
        elif action in {"people", "requests"} and (not value or self.valid_number(value)):
            if action == "people":
                self.people(owner, int(value or 0))
            else:
                self.requests(owner, int(value or 0))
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
                self.people(owner, int(page))

    @staticmethod
    def valid_number(value):
        return value.isascii() and value.isdecimal() and len(value) <= 16 and int(value) < 2**53

    def people(self, owner, offset):
        people = self.db.execute("""
            SELECT u.*, f.peer_id IS NOT NULL AS starred FROM contacts c JOIN users u ON u.id = c.peer_id
            LEFT JOIN close_contacts f ON f.user_id = c.user_id AND f.peer_id = c.peer_id
            WHERE c.user_id = ? ORDER BY u.name COLLATE NOCASE, u.id LIMIT ? OFFSET ?
        """, (owner, PAGE_SIZE + 1, offset)).fetchall()
        rows = []
        for person in people[:PAGE_SIZE]:
            action = "unstar" if person["starred"] else "star"
            rows.append([button(marked_label(person, person["starred"]), f'net:{action}:{person["id"]}:{offset}')])
        nav = []
        if offset:
            nav.append(button("‹ Назад", f"net:people:{max(0, offset - PAGE_SIZE)}"))
        if len(people) > PAGE_SIZE:
            nav.append(button("Дальше ›", f"net:people:{offset + PAGE_SIZE}"))
        if nav:
            rows.append(nav)
        rows.append([button("Моя сеть", "network")])
        prompt = ("Здесь все знакомые из твоей сети. Нажми на имя, чтобы поставить или снять ⭐. "
                  "Отметку видишь только ты.") if people else "В твоей сети пока никого нет. Пригласи знакомого через «Моя сеть»."
        send(self.db, owner, f"Близкие\n\n{prompt}", rows)

    def group_link(self, owner):
        self.db.execute("INSERT OR IGNORE INTO group_invites VALUES (?, ?)", (owner, secrets.token_urlsafe(16)))
        token = self.db.execute("SELECT token FROM group_invites WHERE owner = ?", (owner,)).fetchone()["token"]
        url = f"https://t.me/{self.username}?start=group_{token}"
        send(self.db, owner, "Перешли эту ссылку нескольким знакомым. Каждый сможет подать заявку, "
             f"а ты решишь, кого добавить. Ссылка действует, пока ты её не закроешь.\n\n{url}",
             [[share_button(url)], [button("Закрыть ссылку", f"net:revoke:{token}")], [button("Заявки", "net:requests")]])

    def group_offer(self, applicant, token, submit=False):
        inviter = self.db.execute("SELECT u.* FROM group_invites g JOIN users u ON u.id = g.owner WHERE token = ?",
                                  (token,)).fetchone()
        if not inviter:
            send(self.db, applicant, "Эта ссылка закрыта. Попроси знакомого прислать действующее приглашение.")
            return
        owner = inviter["id"]
        if owner == applicant:
            send(self.db, applicant, "Это твоя ссылка. Перешли её своим знакомым.")
            return
        if self.db.execute("SELECT 1 FROM contacts WHERE user_id = ? AND peer_id = ?", (owner, applicant)).fetchone():
            send(self.db, applicant, f'{label(inviter)} уже в твоей сети.')
            return
        if not submit:
            send(self.db, applicant, f'{label(inviter)} приглашает тебя в свою сеть. Хочешь отправить заявку?',
                 [[button("Попроситься в сеть", f"net:ask:{token}")]])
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
        rows.append([button("Моя сеть", "network")])
        send(self.db, owner, "Заявки в твою сеть. Выбери имя." if found else "Открытых заявок пока нет.", rows)

    def review(self, owner, request_id, action):
        person = self.db.execute("""
            SELECT u.* FROM network_requests r JOIN users u ON u.id = r.applicant
            WHERE r.id = ? AND r.owner = ? AND r.status = 'pending'
        """, (request_id, owner)).fetchone()
        if not person:
            send(self.db, owner, "Эта заявка уже закрыта или недоступна.")
        elif action == "review":
            send(self.db, owner, f'{label(person)} хочет добавиться в твою сеть.', [
                [button("Добавить", f"net:approve:{request_id}"), button("Пропустить", f"net:skip:{request_id}")],
            ])
        elif action == "skip":
            self.db.execute("UPDATE network_requests SET status = 'skipped' WHERE id = ?", (request_id,))
            send(self.db, owner, "Заявка пропущена.", [[button("Заявки", "net:requests")]])
        else:
            inviter = self.db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
            self.connect(person["id"], inviter)

    def create_invitation(self, owner):
        token = secrets.token_urlsafe(16)
        now = int(time.time())
        self.db.execute("DELETE FROM invitations WHERE expires_at <= ?", (now,))
        self.db.execute("INSERT INTO invitations VALUES (?, ?, ?)", (token, owner, now + INVITATION_TTL))
        url = f"https://t.me/{self.username}?start=join_{token}"
        send(self.db, owner, f"Отправьте эту ссылку знакомому. Она действует 7 дней.\n\n{url}", [[share_button(url)]])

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
        self.db.execute("DELETE FROM invitations WHERE token = ?", (token,))
        self.connect(owner, inviter)

    def connect(self, owner, inviter):
        peer = inviter["id"]
        self.db.execute("""UPDATE network_requests SET status = 'joined' WHERE status = 'pending' AND
                           ((owner = ? AND applicant = ?) OR (owner = ? AND applicant = ?))""", (owner, peer, peer, owner))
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
