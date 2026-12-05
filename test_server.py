import json
import os
import threading
import unittest
import tempfile
from io import BytesIO
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server


class AiServiceEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        server.DB_PATH = Path(cls.temp_directory.name) / "test-teamchat.db"
        server.init_database()
        cls.http_server = ThreadingHTTPServer(("127.0.0.1", 0), server.TeamChatRequestHandler)
        cls.thread = threading.Thread(target=cls.http_server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.http_server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.http_server.shutdown()
        cls.http_server.server_close()
        cls.thread.join()
        cls.temp_directory.cleanup()

    def post(self, path, payload):
        request = Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            response = urlopen(request, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def request_json(self, path, method="GET", payload=None, cookie=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        request = Request(
            f"{self.base_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            response = urlopen(request, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read().decode("utf-8")), response.headers

    def register(self, name, email):
        status, result, headers = self.request_json(
            "/api/register",
            "POST",
            {"name": name, "email": email, "password": "test-password"},
        )
        self.assertEqual(status, 201)
        return result["user"], headers["Set-Cookie"].split(";", 1)[0]

    def test_improve_and_translate_return_expected_fields(self):
        with patch.object(server, "call_ai", return_value="Оброблений текст") as call_ai:
            status, improve_result = self.post("/api/improve", {"text": "покращи це", "language": "uk"})
            self.assertEqual((status, improve_result), (200, {"suggestion": "Оброблений текст"}))
            self.assertIn("Покращи", call_ai.call_args.args[0])

            status, translation_result = self.post("/api/translate", {"text": "hello", "targetLanguage": "uk"})
            self.assertEqual((status, translation_result), (200, {"translation": "Оброблений текст"}))
            self.assertIn("Переклади", call_ai.call_args.args[0])

    def test_empty_text_returns_readable_client_error(self):
        with patch.object(server, "call_ai") as call_ai:
            status, result = self.post("/api/translate", {"text": "  "})

        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "Введіть текст для обробки.")
        call_ai.assert_not_called()

    def test_missing_api_key_returns_configuration_error(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            status, result = self.post("/api/improve", {"text": "текст"})

        self.assertEqual(status, 503)
        self.assertIn("OPENAI_API_KEY", result["error"])

    def test_provider_key_is_sent_from_server(self):
        response_body = json.dumps({
            "choices": [{"message": {"content": "Готовий текст"}}],
        }).encode("utf-8")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
            with patch.object(server, "urlopen", return_value=BytesIO(response_body)) as urlopen_mock:
                result = server.call_ai("system prompt", "user text")

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(result, "Готовий текст")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")

    def test_accounts_have_private_state_and_can_deliver_messages(self):
        first_user, first_cookie = self.register("Перший", "first@example.com")
        second_user, second_cookie = self.register("Другий", "second@example.com")
        first_state = {
            "activeChatId": "second",
            "profile": {"name": "Перший", "email": "first@example.com"},
            "chats": [
                {
                    "id": "second",
                    "name": "Другий",
                    "email": "second@example.com",
                    "messages": [],
                },
                {
                    "id": "olena",
                    "name": "Демо-бот",
                    "messages": [],
                },
            ],
        }

        status, result, _ = self.request_json("/api/state", "PUT", first_state, first_cookie)
        self.assertEqual((status, result), (200, {"saved": True}))
        status, second_state, _ = self.request_json("/api/state", cookie=second_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(second_state["chats"], [])
        status, loaded_first_state, _ = self.request_json("/api/state", cookie=first_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(loaded_first_state["profile"]["name"], "Перший")
        self.assertEqual([chat["id"] for chat in loaded_first_state["chats"]], ["second"])

        status, _, _ = self.request_json("/api/state")
        self.assertEqual(status, 401)

        status, sent, _ = self.request_json(
            "/api/messages",
            "POST",
            {"email": second_user["email"], "text": "Доброго дня"},
            first_cookie,
        )
        self.assertEqual(status, 201)
        status, inbox, _ = self.request_json("/api/messages?after=0", cookie=second_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(inbox["messages"]), 1)
        self.assertEqual(inbox["messages"][0]["text"], "Доброго дня")
        self.assertEqual(inbox["messages"][0]["senderId"], first_user["id"])
        self.assertEqual(inbox["messages"][0]["id"], sent["id"])

        status, result, _ = self.request_json(
            "/api/messages",
            "POST",
            {"email": "unknown@example.com", "text": "Куди це піде?"},
            first_cookie,
        )
        self.assertEqual(status, 404)
        self.assertIn("не знайдено", result["error"])

    def test_registered_contact_lookup_and_bidirectional_reply(self):
        first_user, first_cookie = self.register("Марія", "maria@example.com")
        second_user, second_cookie = self.register("Іван", "ivan@example.com")

        status, lookup, _ = self.request_json(
            f"/api/users/lookup?email={second_user['email']}",
            cookie=first_cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(lookup["user"]["email"], second_user["email"])

        status, first_sent, _ = self.request_json(
            "/api/messages",
            "POST",
            {"email": second_user["email"], "text": "Привіт!"},
            first_cookie,
        )
        self.assertEqual(status, 201)
        status, second_inbox, _ = self.request_json("/api/messages?after=0", cookie=second_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(second_inbox["messages"][-1]["text"], "Привіт!")

        status, reply, _ = self.request_json(
            "/api/messages",
            "POST",
            {"email": first_user["email"], "text": "Вітаю тебе!"},
            second_cookie,
        )
        self.assertEqual(status, 201)
        status, first_inbox, _ = self.request_json("/api/messages?after=0", cookie=first_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(first_inbox["messages"][-1]["text"], "Вітаю тебе!")
        self.assertEqual(first_inbox["messages"][-1]["senderId"], second_user["id"])

    def test_group_messages_are_delivered_to_all_members(self):
        first_user, first_cookie = self.register("Олена", "olena@example.com")
        second_user, second_cookie = self.register("Богдан", "bohdan@example.com")
        third_user, third_cookie = self.register("Дарина", "daryna@example.com")

        status, sent, _ = self.request_json(
            "/api/messages",
            "POST",
            {
                "emails": [second_user["email"], third_user["email"]],
                "groupId": "group-team",
                "groupName": "Команда",
                "text": "Привіт усій групі!",
            },
            first_cookie,
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(sent["ids"]), 2)

        status, second_inbox, _ = self.request_json("/api/messages?after=0", cookie=second_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(second_inbox["messages"][0]["groupId"], "group-team")
        self.assertEqual(second_inbox["messages"][0]["groupName"], "Команда")
        self.assertEqual(second_inbox["messages"][0]["text"], "Привіт усій групі!")

        status, third_inbox, _ = self.request_json("/api/messages?after=0", cookie=third_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(third_inbox["messages"][0]["groupId"], "group-team")
        self.assertEqual(third_inbox["messages"][0]["groupMemberEmails"], [
            second_user["email"],
            third_user["email"],
        ])


if __name__ == "__main__":
    unittest.main()
