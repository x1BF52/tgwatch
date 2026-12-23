from __future__ import annotations

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tgwatch_cli import __version__
from tgwatch_cli.notify import (
    check_webhook_auth_conflicts,
    send_webhook,
    validate_webhook_headers,
    validate_webhook_url,
)


class _MockWebhookHandler(BaseHTTPRequestHandler):
    requests_seen: list[dict] = []
    retry_counter: dict[str, int] = {}

    def log_message(self, fmt, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length)
        self.requests_seen.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": json.loads(raw.decode("utf-8")),
            }
        )

        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/push")
            self.end_headers()
            return

        if self.path == "/retry429":
            cnt = self.retry_counter.get("429", 0)
            self.retry_counter["429"] = cnt + 1
            if cnt == 0:
                self.send_response(429)
                self.send_header("Retry-After", "1")
                self.send_header("X-Request-Id", "deadbeef")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"rate limited"}')
                return

        if self.path == "/bad502":
            self.send_response(502)
            self.send_header("X-Request-Id", "cafe1234")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"upstream delivery failed"}')
            return

        self.send_response(200)
        self.send_header("X-Request-Id", "aabbccdd")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


class TestNotify(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), _MockWebhookHandler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        _MockWebhookHandler.requests_seen.clear()
        _MockWebhookHandler.retry_counter.clear()

    def test_direct_ignores_env_proxy_and_captures_request_id(self) -> None:
        old_http = os.environ.get("HTTP_PROXY")
        old_https = os.environ.get("HTTPS_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        try:
            res = send_webhook(
                url=f"http://127.0.0.1:{self.port}/push",
                title="标题",
                body="正文",
                bearer_token="my_token",
                max_retries=0,
            )
        finally:
            if old_http is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_http
            if old_https is None:
                os.environ.pop("HTTPS_PROXY", None)
            else:
                os.environ["HTTPS_PROXY"] = old_https

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["request_id"], "aabbccdd")
        req = _MockWebhookHandler.requests_seen[0]
        self.assertEqual(req["headers"]["user-agent"], f"tgwatch/{__version__}")
        self.assertEqual(req["headers"]["authorization"], "Bearer my_token")

    def test_redirect_blocked_and_502_not_retried_with_req_id(self) -> None:
        res_redir = send_webhook(
            url=f"http://127.0.0.1:{self.port}/redirect",
            title="t",
            body="b",
            max_retries=0,
        )
        self.assertFalse(res_redir["ok"])
        self.assertIn("302", res_redir["error"])

        _MockWebhookHandler.requests_seen.clear()
        res_502 = send_webhook(
            url=f"http://127.0.0.1:{self.port}/bad502",
            title="t",
            body="b",
            max_retries=2,
        )
        self.assertFalse(res_502["ok"])
        self.assertEqual(res_502["status"], 502)
        self.assertEqual(res_502["request_id"], "cafe1234")
        # 502 不应盲目重试
        self.assertEqual(len(_MockWebhookHandler.requests_seen), 1)

    def test_retry_on_429_and_auth_conflicts(self) -> None:
        sleeps: list[float] = []
        res = send_webhook(
            url=f"http://127.0.0.1:{self.port}/retry429",
            title="t",
            body="b",
            max_retries=1,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(sleeps), 1)

        # /hook/ 与 bearer 冲突
        self.assertTrue(check_webhook_auth_conflicts("https://push.example/hook/abcdef", "tok"))
        self.assertEqual(check_webhook_auth_conflicts("https://push.example/hook/abcdef", ""), "")
        # Bearer 与 X-Push-Token 共存冲突
        self.assertTrue(
            check_webhook_auth_conflicts("https://push.example/push", "tok", {"X-Push-Token": "other"})
        )

        ok_u, _ = validate_webhook_url("http://user:pass@example.com/push")
        self.assertFalse(ok_u)
        _, hdr_err = validate_webhook_headers({"Host": "evil.com"})
        self.assertTrue(bool(hdr_err))
        _, empty_hdr_err = validate_webhook_headers({"Authorization": ""})
        self.assertTrue(bool(empty_hdr_err))


if __name__ == "__main__":
    unittest.main()
