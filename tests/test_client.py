"""Client tests against a local stub HTTP server."""

import gzip
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from jiten_sync.client import EXPORT_PATH, IMPORT_PATH, ME_PATH, JitenClient, JitenError


class StubHandler(BaseHTTPRequestHandler):
    # Set per test: (status, body, extra headers)
    response = (200, {}, {})
    requests: list = []

    def log_message(self, *_args):
        pass

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length else b""
        encoding = self.headers.get("Content-Encoding")
        decoded = gzip.decompress(raw_body) if encoding == "gzip" else raw_body
        StubHandler.requests.append({
            "method": self.command, "path": self.path, "key": self.headers.get("X-Api-Key"),
            "user_agent": self.headers.get("User-Agent"),
            "content_encoding": encoding, "raw_len": len(raw_body),
            "body": json.loads(decoded) if decoded else None,
        })
        status, payload, headers = StubHandler.response
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _reply
    do_POST = _reply


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), StubHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        StubHandler.requests = []
        self.client = JitenClient(self.base + "/", "ak_test")

    def respond(self, status, body, headers=None):
        StubHandler.response = (status, body, headers or {})

    def test_me(self):
        self.respond(200, {"id": "abc", "userName": "tester", "email": "x"})
        user = self.client.me()
        self.assertEqual((user.id, user.username), ("abc", "tester"))
        self.assertEqual(StubHandler.requests[0]["path"], ME_PATH)
        self.assertEqual(StubHandler.requests[0]["key"], "ak_test")
        from jiten_sync import __version__
        self.assertEqual(StubHandler.requests[0]["user_agent"], f"JitenSync/{__version__}")

    def test_me_without_key_makes_no_request(self):
        with self.assertRaises(JitenError) as ctx:
            JitenClient(self.base, " ").me()
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(StubHandler.requests, [])

    def test_export(self):
        raw = b'{"cards":[{"word":"\\u732b"}]}'
        self.respond(200, raw)
        got = self.client.export()
        self.assertEqual(got, raw)
        self.assertEqual(StubHandler.requests[0]["path"], EXPORT_PATH)
        self.assertEqual(StubHandler.requests[0]["key"], "ak_test")

    def test_gzip_response_is_decompressed(self):
        raw = b'{"cards":[{"word":"\\u732b"}]}'
        self.respond(200, gzip.compress(raw), headers={"Content-Encoding": "gzip"})
        self.assertEqual(self.client.export(), raw)
        self.respond(200, gzip.compress(b'{"id":"1","userName":"u"}'), headers={"Content-Encoding": "gzip"})
        self.assertEqual(self.client.me().username, "u")

    def test_export_without_key_makes_no_request(self):
        with self.assertRaises(JitenError) as ctx:
            JitenClient(self.base, " ").export()
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(StubHandler.requests, [])

    def test_import_body(self):
        self.respond(200, {"imported": 1, "updated": 0})
        result = self.client.import_cards([{"Card": {"Word": "猫"}, "ReviewLogs": []}], parse_words=True)
        self.assertEqual(result["imported"], 1)
        sent = StubHandler.requests[0]
        self.assertEqual((sent["method"], sent["path"]), ("POST", IMPORT_PATH))
        self.assertIsNone(sent["content_encoding"])
        self.assertEqual(sent["body"], {"cards": [{"Card": {"Word": "猫"}, "ReviewLogs": []}],
                                        "overwrite": True, "parseWords": True})

    def test_import_batch_id_and_deck_name(self):
        self.respond(200, {"imported": 1})
        self.client.import_cards([{"Card": {"Word": "猫"}, "ReviewLogs": []}], parse_words=False,
                                 batch_id="11111111-2222-3333-4444-555555555555", deck_name="Mining")
        sent = StubHandler.requests[0]
        self.assertEqual(sent["body"]["batchId"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(sent["body"]["deckName"], "Mining")

    def test_large_import_is_gzipped_and_resolve_is_not(self):
        self.respond(200, {"imported": 50})
        entries = [{"Card": {"Word": f"言葉{i}", "Reading": f"ことば{i}"}, "ReviewLogs": []} for i in range(50)]
        self.client.import_cards(entries, parse_words=False)
        sent_import = StubHandler.requests[-1]
        self.assertEqual(sent_import["content_encoding"], "gzip")
        self.assertEqual(len(sent_import["body"]["cards"]), 50)
        plain_len = len(json.dumps(sent_import["body"], ensure_ascii=False).encode("utf-8"))
        self.assertLess(sent_import["raw_len"], plain_len)

        self.respond(200, {"resolved": []})
        self.client.resolve_words([(f"言葉{i}", f"ことば{i}") for i in range(80)], parse_words=False)
        self.assertIsNone(StubHandler.requests[-1]["content_encoding"])

    def test_resolve_words(self):
        self.respond(200, {"resolved": [{"word": "九", "reading": "く", "wordId": 1578150, "readingIndex": 0, "forms": []}]})
        result = self.client.resolve_words([("九", "く"), ("謎語", "")], parse_words=False)
        self.assertEqual(result, {("九", "く"): (1578150, 0), ("謎語", ""): None})
        self.assertEqual(StubHandler.requests[0]["body"],
                         {"pairs": [{"word": "九", "reading": "く"}, {"word": "謎語", "reading": ""}], "parseWords": False})

    def test_resolve_words_batches_at_the_server_limit(self):
        self.respond(200, {"resolved": []})
        self.client.resolve_words([(f"w{i}", "") for i in range(1200)], parse_words=True)  # 500 per request when parsing
        self.assertEqual([len(r["body"]["pairs"]) for r in StubHandler.requests], [500, 500, 200])

    def test_requests_are_spaced_out(self):
        import time
        self.respond(200, {"id": "u", "userName": "t"})
        client = JitenClient(self.base, "ak_test", min_interval=0.3)
        start = time.monotonic()
        client.me(); client.me(); client.me()
        self.assertGreaterEqual(time.monotonic() - start, 0.55)

    def test_redirect_is_not_followed_with_the_key(self):
        self.respond(302, "", {"Location": self.base + "/elsewhere"})
        with self.assertRaises(JitenError) as ctx:
            self.client.me()
        self.assertEqual(ctx.exception.kind, "config")
        self.assertEqual([r["path"] for r in StubHandler.requests], [ME_PATH])  # /elsewhere never requested

    def test_key_only_goes_over_https_or_to_this_computer(self):
        from jiten_sync.client import JitenClient, address_problem
        self.assertIsNone(address_problem("https://api.jiten.moe"))
        self.assertIsNone(address_problem("http://localhost:5000"))
        self.assertIsNone(address_problem("http://127.0.0.1:5000"))
        self.assertIsNotNone(address_problem("http://api.jiten.moe"))
        self.assertIsNotNone(address_problem("http://localhost.evil.example"))
        self.assertIsNotNone(address_problem("ftp://api.jiten.moe"))
        self.assertIsNotNone(address_problem("not a url"))
        with self.assertRaises(JitenError) as ctx:
            JitenClient("http://192.0.2.1", "ak_test").me()
        self.assertEqual(ctx.exception.kind, "config")

    def test_error_kinds(self):
        cases = [(401, "auth"), (403, "auth"), (400, "bad_request"), (500, "server"), (502, "server")]
        for status, kind in cases:
            with self.subTest(status=status):
                self.respond(status, "No cards provided.")
                with self.assertRaises(JitenError) as ctx:
                    self.client.import_cards([], parse_words=False)
                self.assertEqual(ctx.exception.kind, kind)
                self.assertEqual(ctx.exception.status, status)

    def test_bad_request_shows_server_detail(self):
        self.respond(400, {"title": "Bad", "detail": "No valid words found."})
        with self.assertRaises(JitenError) as ctx:
            self.client.import_cards([], parse_words=False)
        self.assertIn("No valid words found.", str(ctx.exception))

    def test_rate_limited_with_retry_after(self):
        self.respond(429, b"Too many requests. Please try again later.", {"Retry-After": "42"})
        with self.assertRaises(JitenError) as ctx:
            self.client.me()
        self.assertEqual((ctx.exception.kind, ctx.exception.retry_after), ("rate_limited", 42))

    def test_rate_limited_retry_after_is_capped(self):
        self.respond(429, b"Too many requests.", {"Retry-After": "99999999"})
        with self.assertRaises(JitenError) as ctx:
            self.client.me()
        self.assertEqual((ctx.exception.kind, ctx.exception.retry_after), ("rate_limited", 24 * 3600))

    def test_network_error(self):
        client = JitenClient("http://127.0.0.1:1", "ak_test", timeout=2)
        with self.assertRaises(JitenError) as ctx:
            client.me()
        self.assertEqual(ctx.exception.kind, "network")

    def test_non_json_response(self):
        self.respond(200, b"<html>maintenance</html>")
        with self.assertRaises(JitenError) as ctx:
            self.client.me()
        self.assertEqual(ctx.exception.kind, "server")

    def test_truncated_gzip_is_network_error(self):
        self.respond(200, b"\x1f\x8b\x08\x00truncated", {"Content-Encoding": "gzip"})
        with self.assertRaises(JitenError) as ctx:
            self.client.me()
        self.assertEqual(ctx.exception.kind, "network")

    def test_malformed_api_key_is_auth_error(self):
        for bad in ("ak_日本語", "ak_abc\ndef", "ak_with space"):
            client = JitenClient(self.base, bad)
            with self.assertRaises(JitenError) as ctx:
                client.me()
            self.assertEqual(ctx.exception.kind, "auth")

    def test_null_reading_in_resolve_response(self):
        self.respond(200, {"resolved": [{"word": "猫", "reading": None, "wordId": 42, "readingIndex": 0}]})
        self.assertEqual(self.client.resolve_words([("猫", "")], False), {("猫", ""): (42, 0)})

    def test_export_rejects_empty_or_html_200_response(self):
        for body in (b"", b"<html>maintenance</html>", b"123"):
            self.respond(200, body)
            with self.assertRaises(JitenError) as ctx:
                self.client.export()
            self.assertEqual(ctx.exception.kind, "server")

    def test_address_problem_rejects_query_fragment_userinfo_and_bad_port(self):
        from jiten_sync.client import address_problem
        for bad in (
            "https://api.jiten.moe?foo=1",
            "https://api.jiten.moe#frag",
            "https://user:pass@api.jiten.moe",
            "https://api.jiten.moe:99999",
        ):
            self.assertIsNotNone(address_problem(bad), bad)


if __name__ == "__main__":
    unittest.main()
