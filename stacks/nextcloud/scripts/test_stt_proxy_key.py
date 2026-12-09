#!/usr/bin/env python3
"""Access-key check of stt-prompt-proxy.py. Run: python3 test_stt_proxy_key.py

A fake upstream records what reaches it. With STT_API_KEY set, a request without
the key, or with a wrong key, must get 401 and never reach the upstream (and so
never reach ffmpeg). With the right key it is forwarded. With no key set, today's
behaviour holds."""
import http.client
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN = []


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        SEEN.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, fmt, *args):
        pass


def start_proxy(port, up_port, key):
    env = dict(os.environ, LISTEN_PORT=str(port), UPSTREAM="http://127.0.0.1:%d" % up_port)
    env.pop("STT_API_KEY", None)
    if key:
        env["STT_API_KEY"] = key
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "stt-prompt-proxy.py")],
                         env=env, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            http.client.HTTPConnection("127.0.0.1", port, timeout=1).connect()
            return p
        except OSError:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError("proxy did not start")


def get(port, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", "/v1/models", headers=headers or {})
    r = c.getresponse()
    return r.status, r.read()


class KeyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.up_port = cls.up.server_address[1]
        cls.keyed = start_proxy(19041, cls.up_port, "s3cret")
        cls.open_ = start_proxy(19042, cls.up_port, "")

    @classmethod
    def tearDownClass(cls):
        cls.keyed.kill()
        cls.open_.kill()
        cls.up.shutdown()

    def setUp(self):
        del SEEN[:]

    def test_no_key_refused_and_not_forwarded(self):
        self.assertEqual(get(19041)[0], 401)
        self.assertEqual(SEEN, [])

    def test_wrong_key_refused_and_not_forwarded(self):
        self.assertEqual(get(19041, {"Authorization": "Bearer nope"})[0], 401)
        self.assertEqual(get(19041, {"Authorization": "s3cret"})[0], 401)
        self.assertEqual(SEEN, [])

    def test_right_key_forwarded(self):
        self.assertEqual(get(19041, {"Authorization": "Bearer s3cret"}), (200, b"ok"))
        self.assertEqual(SEEN, ["/v1/models"])

    def test_no_key_configured_is_unchanged(self):
        self.assertEqual(get(19042), (200, b"ok"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
