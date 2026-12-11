"""Key check of stt-prompt-proxy.py. Run: python3 -m unittest test_stt_key (from this folder)."""
import http.client
import importlib.util
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))


def load(key):
    os.environ["STT_API_KEY"] = key
    spec = importlib.util.spec_from_file_location("stt_proxy", os.path.join(HERE, "stt-prompt-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Upstream(BaseHTTPRequestHandler):
    seen = 0

    def do_GET(self):
        Upstream.seen += 1
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


class KeyCheck(unittest.TestCase):
    def setUp(self):
        self.up = HTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        os.environ["UPSTREAM"] = "http://127.0.0.1:%d" % self.up.server_port
        Upstream.seen = 0

    def tearDown(self):
        self.up.shutdown()

    def serve(self, key):
        mod = load(key)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def get(self, port, auth=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/v1/models", headers={"Authorization": auth} if auth else {})
        return c.getresponse().status

    def test_no_key_set_is_open(self):
        self.assertEqual(self.get(self.serve("")), 200)

    def test_keyless_request_refused_and_never_reaches_upstream(self):
        port = self.serve("s3cret")
        self.assertEqual(self.get(port), 401)
        self.assertEqual(Upstream.seen, 0)

    def test_wrong_key_refused(self):
        self.assertEqual(self.get(self.serve("s3cret"), "Bearer nope"), 401)

    def test_right_key_passes(self):
        self.assertEqual(self.get(self.serve("s3cret"), "Bearer s3cret"), 200)
        self.assertEqual(Upstream.seen, 1)


if __name__ == "__main__":
    unittest.main()
