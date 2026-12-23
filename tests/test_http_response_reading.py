"""Regression tests for real HTTP socket responses in ai_client (Windows closed-socket bug)."""

import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

import ai_client
from safety_settings import PolicyStore, policy_scope


class _LocalAIHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.path == "/chunked":
            body = json.dumps({"choices": [{"message": {"content": "Ответ чанками"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            mid = len(body) // 2
            for part in (body[:mid], body[mid:]):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/large":
            # Larger than the 65536-byte read chunk size so multiple read iterations execute.
            payload = {"choices": [{"message": {"content": "Большой ответ"}}], "padding": "x" * 90000}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/error503":
            body = b'{"error":{"message":"upstream busy"}}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = json.dumps({"choices": [{"message": {"content": "Обычный ответ"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class RealHTTPResponseReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _LocalAIHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _cfg(self, path):
        return {
            "AI_CHAT_URL": f"http://127.0.0.1:{self.port}{path}",
            "AI_API_KEY": "sk-test-local-097",
        }

    def test_request_completion_handles_real_content_length_chunked_and_large_bodies(self):
        with tempfile.TemporaryDirectory() as td, policy_scope(PolicyStore(Path(td))):
            for path, expected in (
                ("/v1/chat/completions", "Обычный ответ"),
                ("/chunked", "Ответ чанками"),
                ("/large", "Большой ответ"),
            ):
                with self.subTest(path=path):
                    trace = ai_client.RequestTrace()
                    result = ai_client.request_completion(
                        self._cfg(path),
                        "gpt-6.2-sol",
                        [{"role": "user", "content": "Привет"}],
                        request_stage="selector",
                        trace=trace,
                    )
                    self.assertEqual(result, expected)
                    self.assertEqual(trace.stage, "selector_response")
                    self.assertEqual(trace.counts(), (1, 0, 0))

    def test_request_completion_handles_real_503_and_bodyless_http_error(self):
        with tempfile.TemporaryDirectory() as td, policy_scope(PolicyStore(Path(td))):
            with self.assertRaises(ai_client.TemporaryAIError):
                ai_client.request_completion(
                    self._cfg("/error503"),
                    "gpt-6.2-sol",
                    [{"role": "user", "content": "Привет"}],
                )
            bodyless = urllib.error.HTTPError("https://provider.invalid/v1", 503, "busy", {}, None)
            with patch("urllib.request.urlopen", side_effect=bodyless):
                with self.assertRaises(ai_client.TemporaryAIError):
                    ai_client.request_completion(
                        self._cfg("/error503"),
                        "gpt-6.2-sol",
                        [{"role": "user", "content": "Привет"}],
                    )


if __name__ == "__main__":
    unittest.main()
