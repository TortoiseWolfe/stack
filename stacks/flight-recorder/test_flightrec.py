"""python3 -m unittest, run in a container: the scrubber, the size and day limits, the alerts, the pull API."""
import json
import os
import random
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import flightrec


class Scrub(unittest.TestCase):
    def test_made_up_secrets_are_gone(self):
        fakes = {
            "API_KEY=zq9FAKEfake1234": "zq9FAKEfake1234",
            'password: "not a real one"': "not a real one",
            '{"client_secret":"abc123def456"}': "abc123def456",
            "Authorization: Bearer abcdef123456789": "abcdef123456789",
            "postgres://app:hunter2hunter2@db:5432/x": "hunter2hunter2",
            "sending with re_FAKEFAKE_1234567890abcd": "re_FAKEFAKE_1234567890abcd",
            "occ user:add --password Sw0rdfishFake": "Sw0rdfishFake",
            "MYSQL_PWD => s3cretFake": "s3cretFake",
            "unlabelled 9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee": "9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee",
            "mail to someone@example.org bounced": "someone@example.org",
        }
        for line, value in fakes.items():
            self.assertNotIn(value, flightrec.scrub(line), line)

    def test_secrets_in_addresses_slashes_and_escaped_json_are_gone(self):
        token = "9f8e7d6c5b4a" * 3
        base64ish = "wJalr9XUtn" + "FEMI/K7MDENG/bPxRfiCY" + "fakeFAKEkey"
        cases = {
            "GET /reset/" + token + " 200": token,
            "signed with " + base64ish + " ok": "K7MDENG",
            r'{"msg":"{\"password\":\"made up words\"}"}': "up words",
            r'password="ab\"cdFAKE" next': "cdFAKE",
            r'{\"token\":\"ab\\\"zzFAKE\"} ok': "zzFAKE",
            'password="half a phrase that was cut': "a phrase",
        }
        for line, value in cases.items():
            self.assertNotIn(value, flightrec.scrub(line), line)
        path = "open /var/www/html/data/appdata_abc/preview/files failed"
        self.assertEqual(flightrec.scrub(path), path)

    def test_padding_and_line_breaks_do_not_hide_a_secret_from_the_scrubber(self):
        wide = " " * 200
        cases = {
            "password" + wide + "=" + wide + "paddedFAKE": "paddedFAKE",
            "token" + wide + "is" + wide + "spokenFAKE": "spokenFAKE",
            "Authorization Bearer" + wide + "carriedFAKE": "carriedFAKE",
            'secret="first part\nsecondFAKE line" after': "secondFAKE",
            "secret: 'first part\nthirdFAKE line'": "thirdFAKE",
            "postgres://app:" + "longwordFAKE" * 40 + "@db/x": "longwordFAKE",
        }
        for line, value in cases.items():
            self.assertNotIn(value, flightrec.scrub(line), line[:40])

    def test_an_open_quote_does_not_uncover_the_next_secret(self):
        for quote in ("'", '"'):
            for value in ("hunter2", "!hunter2"):
                for between in ("\n", " "):
                    line = f"secret={quote}abc{between}user password={quote}{value}{quote}"
                    self.assertNotIn("hunter2", flightrec.scrub(line), line)

    def test_no_quoting_trick_shows_a_labelled_secret(self):
        cases = [
            'secret="a\nhiddenFAKE"after',
            "secret='a\nit's hiddenFAKE'",
            "secret='abc\nuser password='!my hiddenFAKE phrase'",
            "secret='abc\nuser password=',hiddenFAKE'",
            'secret="abc\nuser password="!hiddenFAKE\nnext line',
        ]
        for line in cases:
            self.assertNotIn("hiddenFAKE", flightrec.scrub(line), line)

    def test_random_mixes_of_quotes_never_show_a_labelled_secret(self):
        pick = random.Random(20261224).choice
        for _ in range(4000):
            line, values = "", []
            for n in range(pick((1, 2, 3, 4))):
                value = f"zzFAKE{n}zz"
                quote = pick(("'", '"', ""))
                lead = pick(("", "!", ",", "my ", " ", "a\n")) if quote else ""
                line += pick(("", " ", "\n", "'", '"', "abc ", "x=", ")", "it's ", "; "))
                line += pick(("password", "secret", "api_key", "token")) + pick(("=", ": ", " => ", " is ", "  =  "))
                # A value that runs onto a second line is always closed: see the known miss below.
                line += quote + lead + value + (quote if "\n" in lead else pick((quote, "")))
                values.append(value)
            shown = [v for v in values if v in flightrec.scrub(line)]
            self.assertEqual(shown, [], repr(line))

    def test_a_quote_inside_a_value_does_not_end_it(self):
        for line in ("password='it''s hiddenFAKE'", "password='it'\"'\"'s hiddenFAKE'", "password='ab'!hiddenFAKE'",
                     'password="ab""hiddenFAKE"', "password='ab'.hiddenFAKE'",
                     "password=ab,hiddenFAKE", "password=ab;hiddenFAKE", "password=ab&hiddenFAKE"):
            self.assertNotIn("hiddenFAKE", flightrec.scrub(line), line)

    def test_a_value_over_two_lines_that_never_closes_is_a_known_miss(self):
        self.assertIn("cutFAKE", flightrec.scrub('password="first\ncutFAKE'))

    def test_a_very_long_line_does_not_stall(self):
        for piece in ("a", "a.", "a/", "A1/", "eyJ-", "password", "password ", "a://a:", "x@", "\\\"",
                      "password" + " " * 500, "password" * 8 + " " * 4000, "password=\"", "secret='x", "password=", "token='\\"):
            line = (piece * 65536)[:65536]
            start = time.monotonic()
            flightrec.scrub(line)
            self.assertLess(time.monotonic() - start, 2.0, piece)

    def test_ordinary_lines_survive(self):
        for line in ("Exited with code 137 after 12 seconds", "GET /status.php 200 3ms",
                     "nextcloud_app.1.abc restarted"):
            self.assertEqual(flightrec.scrub(line), line)

    def test_short_unlabelled_value_is_a_known_miss(self):
        self.assertIn("kitten7", flightrec.scrub("trying kitten7 again"))

    def test_event_keeps_only_named_attributes(self):
        rec, _ = flightrec.to_record({"timeNano": 10 ** 18, "Type": "container", "Action": "die", "Actor": {
            "ID": "a" * 64, "Attributes": {"name": "web.1", "exitCode": "1",
                                           "traefik.http.middlewares.x.basicauth.users": "u:$apr1$abc$defghijklmnop"}}})
        self.assertEqual(rec["exit"], "1")
        self.assertNotIn("apr1", json.dumps(rec))


class Limits(unittest.TestCase):
    def test_size_limit_holds(self):
        with tempfile.TemporaryDirectory() as root:
            store = flightrec.Store(root, 30, 1024 * 1024)
            for i in range(6000):
                store.add({"n": i, "pad": "x" * 400})
            total = sum(os.path.getsize(os.path.join(root, f)) for f in store.files())
            self.assertLessEqual(total, 1024 * 1024 + store.segment)
            data, _ = store.after("", limit=10 ** 7)
            self.assertGreater(json.loads(data.splitlines()[0])["n"], 0)

    def test_old_days_are_dropped(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "events-20200101-00001.jsonl"), "w") as fh:
                fh.write("{}\n")
            store = flightrec.Store(root, 30, 1024 * 1024)
            store.add({"n": 1})
            self.assertNotIn("events-20200101-00001.jsonl", store.files())


class Alerts(unittest.TestCase):
    def rec(self, at, **kw):
        return {"ts": flightrec.iso(at), **kw}

    def test_three_services_stopping_together(self):
        now = time.time()
        w = flightrec.Watcher(now=lambda: now)
        for name in ("a", "b"):
            w.feed(self.rec(now - 5, kind="event", type="container", action="die", service=name))
        self.assertTrue(w.judge()["restarts"][0])
        w.feed(self.rec(now - 4, kind="event", type="container", action="die", service="c"))
        up, msg = w.judge()["restarts"]
        self.assertFalse(up)
        self.assertIn("No deploy seen", msg)

    def test_one_service_looping_is_not_a_group(self):
        now = time.time()
        w = flightrec.Watcher(now=lambda: now)
        for i in range(6):
            w.feed(self.rec(now - i, kind="event", type="container", action="die", service="a"))
        self.assertTrue(w.judge()["restarts"][0])

    def test_silence_and_disk(self):
        clock = [time.time()]
        w = flightrec.Watcher(now=lambda: clock[0])
        w.feed(self.rec(clock[0] - 120, kind="reading", disk_used_gb=50.0, disk_free_gb=30))
        self.assertTrue(w.judge()["disk"][0])
        w.feed(self.rec(clock[0] - 60, kind="reading", disk_used_gb=32.0, disk_free_gb=48))
        up, msg = w.judge()["disk"]
        self.assertFalse(up)
        self.assertIn("shrank 18.0 GB", msg)
        self.assertTrue(w.judge()["alive"][0])
        clock[0] += 400
        self.assertFalse(w.judge()["alive"][0])


class Narrowed(unittest.TestCase):
    """With ONLY_LABEL set, every list and event request to Docker carries the filter."""

    def asked(self, call):
        seen = []

        class Stop(Exception):
            pass

        def fake(path, timeout=30):
            seen.append(json.loads(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["filters"][0]))
            raise Stop

        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"DATA": root, "ONLY_LABEL": "a=1"}), \
                mock.patch.object(flightrec, "docker_open", fake):
            with self.assertRaises(Stop):
                call(flightrec.Recorder())
        return seen[0]

    def test_container_list_and_events_are_filtered_by_label(self):
        self.assertEqual(self.asked(lambda r: r.containers())["label"], ["a=1"])
        self.assertEqual(self.asked(lambda r: r.events())["label"], ["a=1"])

    def test_log_lines_only_for_named_stacks(self):
        with tempfile.TemporaryDirectory() as root:
            for value, ours, theirs in (("", False, False), ("mine", True, False), ("*", True, True)):
                with mock.patch.dict(os.environ, {"DATA": root, "TAIL_STACKS": value}):
                    recorder = flightrec.Recorder()
                self.assertEqual((recorder.may_tail("mine"), recorder.may_tail("theirs")), (ours, theirs), value)

    def test_service_events_are_asked_for_by_name(self):
        self.assertEqual(self.asked(lambda r: r.service_events("frtest_")),
                         {"type": ["service"], "service": ["frtest_"]})


class AfterGap(unittest.TestCase):
    def test_a_stop_found_after_a_gap_is_named_by_program(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"DATA": root}):
            recorder = flightrec.Recorder()
        swarm = "shop_web.1." + "a1b2c" * 5
        recorder.state["running"] = {"1" * 64: swarm, "2" * 64: "plain"}
        added = []
        with mock.patch.object(recorder, "containers", lambda: {}), mock.patch.object(recorder, "add", added.append):
            recorder.catch_up()
        self.assertEqual([r["service"] for r in added], ["shop_web", "plain"])


class SelfCheck(unittest.TestCase):
    def test_waits_for_the_gatekeeper_to_answer(self):
        answers = [OSError(), OSError(), 403, 405]

        def fake(req, timeout):
            answer = answers.pop(0)
            if isinstance(answer, OSError):
                raise answer
            raise urllib.error.HTTPError(req.full_url, answer, "no", {}, None)

        with tempfile.TemporaryDirectory() as root, \
                mock.patch.dict(os.environ, {"DATA": root, "DOCKER_API": "http://gate:2375"}), \
                mock.patch.object(flightrec.time, "sleep", lambda s: None), \
                mock.patch.object(flightrec.urllib.request, "urlopen", fake):
            recorder = flightrec.Recorder()
            seen = []
            recorder.add = seen.append
            recorder.guard_check()
        self.assertEqual([(r["refused"], r["inspect"], r["kill"]) for r in seen], [(True, 403, 405)])


class Pull(unittest.TestCase):
    def test_token_and_cursor(self):
        with tempfile.TemporaryDirectory() as root:
            store = flightrec.Store(root, 30, 1024 * 1024)
            store.add({"n": 1})
            server = flightrec.serve(store, "t" * 40, 0)
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"{base}/lines", timeout=5)
            def get(after):
                req = urllib.request.Request(f"{base}/lines?after={after}", headers={"Authorization": "Bearer " + "t" * 40})
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.read(), r.headers["X-Next"]
            data, cursor = get("")
            self.assertEqual(json.loads(data)["n"], 1)
            self.assertEqual(get(cursor)[0], b"")
            store.add({"n": 2})
            self.assertEqual(json.loads(get(cursor)[0])["n"], 2)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
