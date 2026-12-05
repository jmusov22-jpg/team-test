import json
import os
import sqlite3
import hashlib
import hmac
import secrets
import base64
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
MAX_REQUEST_SIZE = 16 * 1024 * 1024
MAX_TEXT_LENGTH = 5000
DB_PATH = Path(os.environ.get("TEAMCHAT_DB", str(ROOT / "teamchat.db")))
DEMO_CHAT_IDS = {"olena", "andrii", "iryna", "maksym", "sofia"}


class ServiceError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


def init_database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                active_chat_id TEXT
            );

            CREATE TABLE IF NOT EXISTS profile (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                avatar TEXT NOT NULL DEFAULT 'В',
                color TEXT NOT NULL DEFAULT 'blue',
                code TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                initials TEXT NOT NULL DEFAULT '',
                avatar TEXT,
                color TEXT NOT NULL DEFAULT 'blue',
                status TEXT NOT NULL DEFAULT 'offline',
                is_group INTEGER NOT NULL DEFAULT 0,
                phone TEXT,
                email TEXT,
                code TEXT
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                sender TEXT NOT NULL CHECK (sender IN ('you', 'contact')),
                author TEXT,
                text TEXT NOT NULL,
                translated_text TEXT,
                audio_url TEXT,
                time TEXT,
                datetime TEXT,
                edited INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS group_members (
                group_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                PRIMARY KEY (group_id, member_id),
                FOREIGN KEY (group_id) REFERENCES chats(id) ON DELETE CASCADE,
                FOREIGN KEY (member_id) REFERENCES chats(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id, id);

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS user_states (
                user_id INTEGER PRIMARY KEY,
                state_json TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                group_id TEXT,
                group_name TEXT,
                group_member_emails TEXT,
                FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (recipient_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_direct_messages_recipient
            ON direct_messages(recipient_id, id);
            """
        )
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(direct_messages)").fetchall()
        }
        if "group_id" not in columns:
            connection.execute("ALTER TABLE direct_messages ADD COLUMN group_id TEXT")
        if "group_name" not in columns:
            connection.execute("ALTER TABLE direct_messages ADD COLUMN group_name TEXT")
        if "group_member_emails" not in columns:
            connection.execute("ALTER TABLE direct_messages ADD COLUMN group_member_emails TEXT")


def get_database():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def load_state():
    with get_database() as connection:
        profile_row = connection.execute("SELECT * FROM profile WHERE id = 1").fetchone()
        chat_rows = connection.execute("SELECT * FROM chats ORDER BY rowid").fetchall()
        if profile_row is None and not chat_rows:
            return None

        profile = {
            "name": "Мій профіль",
            "phone": "",
            "email": "",
            "avatar": "В",
            "color": "blue",
            "code": "",
        }
        if profile_row:
            profile = {
                "name": profile_row["name"],
                "phone": profile_row["phone"],
                "email": profile_row["email"],
                "avatar": profile_row["avatar"],
                "color": profile_row["color"],
                "code": profile_row["code"],
            }

        chats = []
        for chat_row in chat_rows:
            chat = {
                "id": chat_row["id"],
                "name": chat_row["name"],
                "initials": chat_row["initials"],
                "color": chat_row["color"],
                "status": chat_row["status"],
            }
            if chat_row["avatar"]:
                chat["avatar"] = chat_row["avatar"]
            if chat_row["phone"]:
                chat["phone"] = chat_row["phone"]
            if chat_row["email"]:
                chat["email"] = chat_row["email"]
            if chat_row["code"]:
                chat["code"] = chat_row["code"]
            if chat_row["is_group"]:
                chat["isGroup"] = True
                member_rows = connection.execute(
                    """
                    SELECT c.id, c.name, c.initials, c.avatar, c.color, c.status
                    FROM group_members gm
                    JOIN chats c ON c.id = gm.member_id
                    WHERE gm.group_id = ?
                    """,
                    (chat["id"],),
                ).fetchall()
                chat["members"] = [
                    {
                        "id": member["id"],
                        "name": member["name"],
                        "initials": member["initials"],
                        "avatar": member["avatar"] if member["avatar"] else None,
                        "color": member["color"],
                        "status": member["status"],
                    }
                    for member in member_rows
                ]

            message_rows = connection.execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY id",
                (chat["id"],),
            ).fetchall()
            chat["messages"] = [
                {
                    key: value
                    for key, value in {
                        "sender": message["sender"],
                        "author": message["author"],
                        "text": message["text"],
                        "translatedText": message["translated_text"],
                        "audioUrl": message["audio_url"],
                        "time": message["time"],
                        "datetime": message["datetime"],
                        "edited": bool(message["edited"]),
                    }.items()
                    if value is not None and value != "" and not (key == "edited" and not value)
                }
                for message in message_rows
            ]
            chats.append(chat)

        state_row = connection.execute("SELECT active_chat_id FROM app_state WHERE id = 1").fetchone()
        return {
            "chats": chats,
            "profile": profile,
            "activeChatId": state_row["active_chat_id"] if state_row else None,
        }


def save_state(state):
    if not isinstance(state, dict):
        raise ServiceError("Стан чату має бути JSON-об’єктом.", 400)
    chats = state.get("chats")
    profile = state.get("profile")
    if not isinstance(chats, list) or not isinstance(profile, dict):
        raise ServiceError("Некоректна структура стану чату.", 400)

    with get_database() as connection:
        connection.execute("BEGIN")
        connection.execute("DELETE FROM group_members")
        connection.execute("DELETE FROM messages")
        connection.execute("DELETE FROM chats")
        connection.execute("DELETE FROM profile")

        connection.execute(
            """
            INSERT INTO profile (id, name, phone, email, avatar, color, code)
            VALUES (1, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(profile.get("name", "Мій профіль"))[:40],
                str(profile.get("phone", ""))[:100],
                str(profile.get("email", ""))[:254],
                str(profile.get("avatar", "В"))[:4],
                str(profile.get("color", "blue"))[:20],
                str(profile.get("code", ""))[:24],
            ),
        )

        for chat in chats:
            if not isinstance(chat, dict) or not isinstance(chat.get("id"), str) or not isinstance(chat.get("name"), str):
                raise ServiceError("Некоректний формат чату.", 400)
            connection.execute(
                """
                INSERT INTO chats (id, name, initials, avatar, color, status, is_group, phone, email, code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat["id"][:100],
                    chat["name"][:40],
                    str(chat.get("initials", chat["name"][:2]))[:10],
                    chat.get("avatar") if isinstance(chat.get("avatar"), str) else None,
                    str(chat.get("color", "blue"))[:20],
                    str(chat.get("status", "offline"))[:20],
                    1 if chat.get("isGroup") else 0,
                    str(chat.get("phone", ""))[:100] if chat.get("phone") is not None else None,
                    str(chat.get("email", ""))[:254] if chat.get("email") is not None else None,
                    str(chat.get("code", ""))[:24] if chat.get("code") is not None else None,
                ),
            )

            messages = chat.get("messages", [])
            if not isinstance(messages, list):
                raise ServiceError("Некоректний формат повідомлень.", 400)
            for message in messages:
                if not isinstance(message, dict) or message.get("sender") not in ("you", "contact"):
                    raise ServiceError("Некоректний формат повідомлення.", 400)
                text = message.get("text")
                if not isinstance(text, str):
                    raise ServiceError("Текст повідомлення має бути рядком.", 400)
                connection.execute(
                    """
                    INSERT INTO messages
                    (chat_id, sender, author, text, translated_text, audio_url, time, datetime, edited)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chat["id"],
                        message["sender"],
                        str(message["author"])[:100] if isinstance(message.get("author"), str) else None,
                        text[:MAX_TEXT_LENGTH],
                        str(message["translatedText"])[:MAX_TEXT_LENGTH] if isinstance(message.get("translatedText"), str) else None,
                        str(message["audioUrl"])[:16 * 1024 * 1024] if isinstance(message.get("audioUrl"), str) else None,
                        str(message["time"])[:30] if isinstance(message.get("time"), str) else None,
                        str(message["datetime"])[:100] if isinstance(message.get("datetime"), str) else None,
                        1 if message.get("edited") else 0,
                    ),
                )

        for chat in chats:
            members = chat.get("members", []) if chat.get("isGroup") else []
            if isinstance(members, list):
                for member in members:
                    if isinstance(member, dict) and isinstance(member.get("id"), str):
                        connection.execute(
                            "INSERT OR IGNORE INTO group_members (group_id, member_id) VALUES (?, ?)",
                            (chat["id"], member["id"]),
                        )

        active_chat_id = state.get("activeChatId")
        if not isinstance(active_chat_id, str):
            active_chat_id = None
        connection.execute("DELETE FROM app_state")
        connection.execute(
            "INSERT INTO app_state (id, active_chat_id) VALUES (1, ?)",
            (active_chat_id,),
        )


init_database()


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120000)
    return "pbkdf2_sha256$120000$" + base64.urlsafe_b64encode(salt).decode("ascii") + "$" + base64.urlsafe_b64encode(digest).decode("ascii")


def verify_password(password, encoded):
    try:
        algorithm, rounds, salt_text, digest_text = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_text)
        expected = base64.urlsafe_b64decode(digest_text)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + 7 * 24 * 60 * 60
    with get_database() as connection:
        connection.execute(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user_id, expires_at),
        )
    return token


def get_session_user(handler):
    cookie_header = handler.headers.get("Cookie", "")
    token = None
    for item in cookie_header.split(";"):
        key, separator, value = item.strip().partition("=")
        if separator and key == "teamchat_session":
            token = value
            break
    if not token:
        return None

    with get_database() as connection:
        row = connection.execute(
            """
            SELECT u.id, u.name, u.email, s.expires_at
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
    if row and row["expires_at"] >= int(time.time()):
        return {"id": row["id"], "name": row["name"], "email": row["email"]}
    return None


def load_user_state(user):
    with get_database() as connection:
        row = connection.execute(
            "SELECT state_json FROM user_states WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
    if row:
        state = json.loads(row["state_json"])
        cleaned_state = remove_demo_chats(state)
        if cleaned_state != state:
            save_user_state(user, cleaned_state)
        return cleaned_state
    return {
        "chats": [],
        "profile": {
            "name": user["name"],
            "phone": "",
            "email": user["email"],
            "avatar": user["name"][:1].upper(),
            "color": "blue",
            "code": "",
        },
        "activeChatId": None,
    }


def save_user_state(user, state):
    if not isinstance(state, dict):
        raise ServiceError("Стан чату має бути JSON-об’єктом.", 400)
    if not isinstance(state.get("chats"), list) or not isinstance(state.get("profile"), dict):
        raise ServiceError("Некоректна структура стану чату.", 400)
    for chat in state["chats"]:
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), str) or not isinstance(chat.get("name"), str):
            raise ServiceError("Некоректний формат чату.", 400)
        messages = chat.get("messages", [])
        if not isinstance(messages, list):
            raise ServiceError("Некоректний формат повідомлень.", 400)
        for message in messages:
            if (
                not isinstance(message, dict)
                or message.get("sender") not in ("you", "contact")
                or not isinstance(message.get("text"), str)
            ):
                raise ServiceError("Некоректний формат повідомлення.", 400)

    encoded_state = json.dumps(remove_demo_chats(state), ensure_ascii=False)
    with get_database() as connection:
        connection.execute(
            """
            INSERT INTO user_states (user_id, state_json) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET state_json = excluded.state_json
            """,
            (user["id"], encoded_state),
        )


def remove_demo_chats(state):
    cleaned = dict(state)
    cleaned_chats = []
    for chat in state["chats"]:
        if chat.get("id") in DEMO_CHAT_IDS:
            continue
        if chat.get("isGroup") and isinstance(chat.get("members"), list):
            chat = dict(chat)
            chat["members"] = [
                member
                for member in chat["members"]
                if not isinstance(member, dict) or member.get("id") not in DEMO_CHAT_IDS
            ]
        cleaned_chats.append(chat)
    cleaned["chats"] = cleaned_chats
    return cleaned


def store_direct_message(sender, payload):
    if not isinstance(payload, dict):
        raise ServiceError("Запит має бути JSON-об’єктом.", 400)
    recipient_email = payload.get("email")
    recipient_emails = payload.get("emails")
    group_id = payload.get("groupId")
    group_name = payload.get("groupName")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ServiceError("Введіть текст повідомлення.", 400)
    text = text.strip()
    if len(text) > MAX_TEXT_LENGTH:
        raise ServiceError("Повідомлення не може перевищувати 5000 символів.", 413)

    if isinstance(recipient_emails, list):
        normalized_emails = list(dict.fromkeys(
            str(email).strip().lower()[:254]
            for email in recipient_emails
            if isinstance(email, str) and email.strip()
        ))
        if not normalized_emails:
            raise ServiceError("Укажіть зареєстрованих учасників групи.", 400)
        if not isinstance(group_id, str) or not group_id.strip():
            raise ServiceError("Для групового повідомлення потрібен ідентифікатор групи.", 400)
        if not isinstance(group_name, str) or not group_name.strip():
            group_name = "Група"
        group_name = group_name.strip()[:40]
        group_member_emails = json.dumps(normalized_emails, ensure_ascii=False)
    else:
        if not isinstance(recipient_email, str) or not recipient_email.strip():
            raise ServiceError("Для доставки потрібен імейл одержувача.", 400)
        normalized_emails = [recipient_email.strip().lower()[:254]]
        group_id = None
        group_name = None
        group_member_emails = None

    with get_database() as connection:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        message_ids = []
        delivered_emails = []
        for normalized_email in normalized_emails:
            recipient = connection.execute(
                "SELECT id FROM users WHERE email = ?",
                (normalized_email,),
            ).fetchone()
            if recipient is None:
                raise ServiceError(
                    f"Користувача {normalized_email} не знайдено. Він має спершу зареєструватися.",
                    404,
                )
            if recipient["id"] == sender["id"]:
                continue
            cursor = connection.execute(
                """
                INSERT INTO direct_messages
                (sender_id, recipient_id, text, created_at, group_id, group_name, group_member_emails)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sender["id"], recipient["id"], text, now, group_id, group_name, group_member_emails),
            )
            message_ids.append(cursor.lastrowid)
            delivered_emails.append(normalized_email)

        if not message_ids:
            raise ServiceError("Немає інших зареєстрованих учасників для доставки.", 400)
        return {
            "id": message_ids[0],
            "ids": message_ids,
            "datetime": now,
            "deliveredEmails": delivered_emails,
        }


def load_incoming_messages(user, after_id):
    with get_database() as connection:
        rows = connection.execute(
            """
            SELECT m.id, m.text, m.created_at, m.group_id, m.group_name, m.group_member_emails,
                   u.id AS sender_id, u.name AS sender_name, u.email AS sender_email
            FROM direct_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.recipient_id = ? AND m.id > ?
            ORDER BY m.id
            LIMIT 500
            """,
            (user["id"], after_id),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "text": row["text"],
            "datetime": row["created_at"],
            "senderId": row["sender_id"],
            "senderName": row["sender_name"],
            "senderEmail": row["sender_email"],
            "groupId": row["group_id"],
            "groupName": row["group_name"],
            "groupMemberEmails": json.loads(row["group_member_emails"]) if row["group_member_emails"] else [],
        }
        for row in rows
    ]


def find_registered_user(email):
    if not isinstance(email, str) or not email.strip():
        raise ServiceError("Введіть імейл користувача.", 400)
    normalized_email = email.strip().lower()[:254]
    with get_database() as connection:
        row = connection.execute(
            "SELECT id, name, email FROM users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
    if row is None:
        raise ServiceError("Користувача з таким імейлом не знайдено.", 404)
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
    }


def call_ai(system_prompt, text):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ServiceError(
            "AI-сервіс не налаштовано. Додайте OPENAI_API_KEY у середовище сервера.",
            503,
        )

    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    payload = {
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": text},
        ],
        "temperature": 0.3,
        "max_tokens": 1200,
    }
    request = Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        if error.code == 401:
            raise ServiceError("Ключ доступу до AI-сервісу недійсний.", 502) from error
        if error.code == 429:
            raise ServiceError("AI-сервіс перевантажений. Спробуйте трохи пізніше.", 503) from error
        raise ServiceError("AI-сервіс тимчасово недоступний. Спробуйте ще раз.", 502) from error
    except (URLError, TimeoutError, OSError) as error:
        raise ServiceError("Не вдалося з’єднатися з AI-сервісом. Перевірте сервер і повторіть спробу.", 502) from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ServiceError("AI-сервіс повернув некоректну відповідь.", 502) from error

    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        raise ServiceError("AI-сервіс повернув відповідь у неочікуваному форматі.", 502) from error

    if not isinstance(content, str) or not content.strip():
        raise ServiceError("AI-сервіс не повернув текст. Спробуйте ще раз.", 502)
    return content.strip()


class TeamChatRequestHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        parsed_path = urlsplit(self.path)
        if parsed_path.path == "/health":
            self._send_json({"status": "ok"})
            return
        if parsed_path.path == "/api/users/lookup":
            user = get_session_user(self)
            if user is None:
                self._send_json({"error": "Увійдіть у свій акаунт."}, 401)
                return
            try:
                email = parse_qs(parsed_path.query).get("email", [""])[0]
                self._send_json({"user": find_registered_user(email)})
            except ServiceError as error:
                self._send_json({"error": str(error)}, error.status_code)
            return
        if parsed_path.path == "/api/session":
            user = get_session_user(self)
            self._send_json({"authenticated": user is not None, "user": user})
            return
        if parsed_path.path in ("/api/state", "/api/messages"):
            user = get_session_user(self)
            if user is None:
                self._send_json({"error": "Увійдіть у свій акаунт."}, 401)
                return
        if parsed_path.path == "/api/state":
            try:
                self._send_json(load_user_state(user), 200)
            except Exception:
                self.log_error("Unexpected error while loading state")
                self._send_json({"error": "Не вдалося завантажити дані з бази."}, 500)
            return
        if parsed_path.path == "/api/messages":
            try:
                raw_after = parse_qs(parsed_path.query).get("after", ["0"])[0]
                after_id = int(raw_after)
                if after_id < 0:
                    raise ValueError
                self._send_json({"messages": load_incoming_messages(user, after_id)})
            except ValueError:
                self._send_json({"error": "Некоректний ідентифікатор повідомлення."}, 400)
            except Exception:
                self.log_error("Unexpected error while loading incoming messages")
                self._send_json({"error": "Не вдалося завантажити повідомлення."}, 500)
            return
        super().do_GET()

    def do_PUT(self):
        if urlsplit(self.path).path != "/api/state":
            self._send_json({"error": "Такий ресурс не знайдено."}, 404)
            return
        user = get_session_user(self)
        if user is None:
            self._send_json({"error": "Увійдіть у свій акаунт."}, 401)
            return
        try:
            state = self._read_json()
            save_user_state(user, state)
            self._send_json({"saved": True})
        except ServiceError as error:
            self._send_json({"error": str(error)}, error.status_code)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "Надішліть коректний JSON-запит."}, 400)
        except sqlite3.IntegrityError as error:
            self.log_error("Database integrity error: %s", error)
            self._send_json({"error": "Не вдалося зберегти стан через некоректні зв’язки даних."}, 400)
        except Exception:
            self.log_error("Unexpected error while saving state")
            self._send_json({"error": "Не вдалося зберегти дані в базу."}, 500)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/messages":
            user = get_session_user(self)
            if user is None:
                self._send_json({"error": "Увійдіть у свій акаунт."}, 401)
                return
            try:
                result = store_direct_message(user, self._read_json())
                self._send_json(result, 201)
            except ServiceError as error:
                self._send_json({"error": str(error)}, error.status_code)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "Надішліть коректний JSON-запит."}, 400)
            except Exception:
                self.log_error("Unexpected error while delivering a message")
                self._send_json({"error": "Не вдалося доставити повідомлення."}, 500)
            return
        if path in ("/api/register", "/api/login", "/api/logout"):
            try:
                if path == "/api/logout":
                    self._logout()
                    return

                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ServiceError("Запит має бути JSON-об’єктом.", 400)

                if path == "/api/register":
                    name = str(payload.get("name", "")).strip()[:40]
                    email = str(payload.get("email", "")).strip().lower()[:254]
                    password = payload.get("password")
                    if not name or not email or not isinstance(password, str):
                        raise ServiceError("Введіть ім’я, імейл і пароль.", 400)
                    if len(password) < 6:
                        raise ServiceError("Пароль має містити щонайменше 6 символів.", 400)
                    with get_database() as connection:
                        try:
                            cursor = connection.execute(
                                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                                (name, email, hash_password(password), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                            )
                            user_id = cursor.lastrowid
                        except sqlite3.IntegrityError as error:
                            raise ServiceError("Користувач із таким імейлом уже зареєстрований.", 409) from error
                    token = create_session(user_id)
                    self._send_json(
                        {"authenticated": True, "user": {"id": user_id, "name": name, "email": email}},
                        201,
                        [("Set-Cookie", f"teamchat_session={token}; HttpOnly; Path=/; SameSite=Lax; Max-Age={7 * 24 * 60 * 60}")],
                    )
                    return

                email = str(payload.get("email", "")).strip().lower()[:254]
                password = payload.get("password")
                if not email or not isinstance(password, str):
                    raise ServiceError("Введіть імейл і пароль.", 400)
                with get_database() as connection:
                    row = connection.execute(
                        "SELECT id, name, email, password_hash FROM users WHERE email = ?",
                        (email,),
                    ).fetchone()
                if row is None or not verify_password(password, row["password_hash"]):
                    raise ServiceError("Неправильний імейл або пароль.", 401)
                token = create_session(row["id"])
                self._send_json(
                    {"authenticated": True, "user": {"id": row["id"], "name": row["name"], "email": row["email"]}},
                    200,
                    [("Set-Cookie", f"teamchat_session={token}; HttpOnly; Path=/; SameSite=Lax; Max-Age={7 * 24 * 60 * 60}")],
                )
            except ServiceError as error:
                self._send_json({"error": str(error)}, error.status_code)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "Надішліть коректний JSON-запит."}, 400)
            except Exception:
                self.log_error("Unexpected error while handling authentication")
                self._send_json({"error": "Не вдалося обробити запит авторизації."}, 500)
            return

        routes = {
            "/api/improve": (
                "Покращи повідомлення українською, зберігаючи його зміст і тон. "
                "Поверни лише покращений текст.",
                "suggestion",
            ),
            "/api/translate": (
                "Переклади повідомлення українською. Збережи зміст і тон. "
                "Поверни лише переклад.",
                "translation",
            ),
        }
        route = routes.get(urlsplit(self.path).path)
        if route is None:
            self._send_json({"error": "Такий сервіс не знайдено."}, 404)
            return

        try:
            text = self._read_text()
            result = call_ai(route[0], text)
            self._send_json({route[1]: result})
        except ServiceError as error:
            self._send_json({"error": str(error)}, error.status_code)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "Надішліть коректний JSON-запит."}, 400)
        except Exception:
            self.log_error("Unexpected error while handling an AI request")
            self._send_json({"error": "Не вдалося обробити запит. Спробуйте ще раз."}, 500)

    def _read_text(self):
        payload = self._read_json()
        if not isinstance(payload, dict):
            raise ServiceError("Запит має бути JSON-об’єктом.", 400)
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ServiceError("Введіть текст для обробки.", 400)
        text = text.strip()
        if len(text) > MAX_TEXT_LENGTH:
            raise ServiceError("Текст не може перевищувати 5000 символів.", 413)
        return text

    def _read_json(self):
        try:
            content_length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise ServiceError("Некоректний розмір запиту.", 400) from error
        if content_length < 0:
            raise ServiceError("Некоректний розмір запиту.", 400)
        if content_length > MAX_REQUEST_SIZE:
            raise ServiceError("Запит завеликий.", 413)

        return json.loads(self.rfile.read(content_length).decode("utf-8"))

    def _logout(self):
        cookie_header = self.headers.get("Cookie", "")
        token = None
        for item in cookie_header.split(";"):
            key, separator, value = item.strip().partition("=")
            if separator and key == "teamchat_session":
                token = value
                break
        if token:
            with get_database() as connection:
                connection.execute("DELETE FROM sessions WHERE token = ?", (token,))
        self._send_json(
            {"authenticated": False},
            200,
            [("Set-Cookie", "teamchat_session=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0")],
        )

    def _send_json(self, payload, status=200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    init_database()
    server = ThreadingHTTPServer((host, port), TeamChatRequestHandler)
    print(f"TeamChat server running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping TeamChat server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
