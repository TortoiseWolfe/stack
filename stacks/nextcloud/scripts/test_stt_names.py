"""Name step of stt-prompt-proxy.py. Run: python3 -m unittest test_stt_names (from this folder)."""
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("STT_API_KEY", "x")
spec = importlib.util.spec_from_file_location("stt_proxy", os.path.join(HERE, "stt-prompt-proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


def mic(name, on, off=None):
    """One stretch of a microphone as the recording's tag holds it (reports arrive late)."""
    start = [on + proxy.NAME_LEAD, name, 1]
    return [start] if off is None else [start, [off + proxy.NAME_TRIM, name, 0]]


def said(text, start, each=0.4):
    """Words spoken one after another from start."""
    return [{"text": w, "start": start + i * each, "end": start + i * each + each - 0.05}
            for i, w in enumerate(text.split())]


def reply(*runs):
    """A verbose_json answer as the model gives it without voice guessing: one segment per run, plus words."""
    words = [w for run in runs for w in run]
    return {"text": " ".join(w["text"] for w in words), "words": words,
            "segments": [{"id": i, "start": run[0]["start"], "end": run[-1]["end"],
                          "text": " ".join(w["text"] for w in run)} for i, run in enumerate(runs)]}


def lines(doc):
    return [(s.get("speaker"), s["text"]) for s in doc["segments"]]


EVENTS = mic("Ann", 1, 9) + mic("Ben", 11, 20) + mic("Ann", 22, 30)


class Names(unittest.TestCase):
    def test_each_line_gets_the_microphone_that_was_on(self):
        doc = reply(said("one two three.", 2), said("four five.", 12), said("six seven.", 23))
        out, names = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(lines(out), [("Ann", "one two three."), ("Ben", "four five."), ("Ann", "six seven.")])
        self.assertEqual(names, ["Ann", "Ben"])

    def test_two_people_in_one_model_line_are_split(self):
        doc = reply(said("yes we can.", 7) + said("no we cannot.", 12))
        out, _ = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(lines(out), [("Ann", "yes we can."), ("Ben", "no we cannot.")])

    def test_words_are_the_transcribers_own(self):
        doc = reply(said("Well, the site's up.", 2), said("Is it? Yes.", 12))
        before = " ".join(s["text"] for s in doc["segments"])
        out, _ = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(" ".join(s["text"] for s in out["segments"]), before)
        self.assertEqual(out["text"], before)
        self.assertNotIn("words", out)

    def test_voice_labels_are_never_read(self):
        doc = reply(said("one two.", 2))
        doc["segments"][0]["speaker"] = "7"
        out, _ = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(lines(out), [("Ann", "one two.")])

    def test_talked_over_stays_with_who_was_already_talking(self):
        events = mic("Ann", 0, 10) + mic("Ben", 6, 14)
        doc = reply(said("we should ship it", 2), said("before the meeting.", 7))
        out, _ = proxy.name_the_speakers(doc, events)
        self.assertEqual({name for name, _ in lines(out)}, {"Ann"})

    def test_word_nobody_was_heard_near_has_no_name(self):
        doc = reply(said("one two.", 2), said("three.", 60))
        out, _ = proxy.name_the_speakers(doc, mic("Ann", 1, 9))
        self.assertEqual(lines(out), [("Ann", "one two."), (None, "three.")])

    def test_word_just_outside_a_microphone_takes_the_nearest(self):
        doc = reply(said("one.", 10))
        out, _ = proxy.name_the_speakers(doc, mic("Ann", 1, 9))
        self.assertEqual(lines(out), [("Ann", "one.")])

    def test_word_times_that_do_not_match_name_whole_lines(self):
        doc = reply(said("one two.", 2))
        doc["words"] = doc["words"][:1]
        out, _ = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(lines(out), [("Ann", "one two.")])

    def test_no_events_changes_nothing(self):
        doc = reply(said("one two.", 2))
        out, names = proxy.name_the_speakers(doc, [])
        self.assertEqual((lines(out), names), ([(None, "one two.")], []))

    def test_name_is_cleaned_and_bad_events_are_skipped(self):
        events = [["x", "Ann", 1], [1], None] + mic("Ann:\nBee", 1, 9)
        out, _ = proxy.name_the_speakers(reply(said("one.", 2)), events)
        self.assertEqual(lines(out), [("Ann Bee", "one.")])

    def test_late_reports_are_moved_back(self):
        (start, end), = proxy.speaking_intervals(mic("Ann", 5, 8), 99)["Ann"]
        self.assertAlmostEqual(start, 5.0)
        self.assertAlmostEqual(end, 8.0)

    def test_microphone_left_on_runs_to_the_end(self):
        self.assertEqual(proxy.speaking_intervals(mic("Ann", 5), 99), {"Ann": [[5.0, 99]]})


class Request(unittest.TestCase):
    """What the transcriber is asked, with and without talking marks."""

    def sent(self, events, response_format="verbose_json"):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        raw = os.path.join(tmp, "upload.bin")
        parts = [('name="model"', "m"), ('name="response_format"', response_format), ('name="diarize"', "true"),
                 ('name="file"; filename="a.ogg"', "audio")]
        with open(raw, "wb") as f:
            for disp, value in parts:
                f.write(f"--B\r\nContent-Disposition: form-data; {disp}\r\n\r\n{value}\r\n".encode())
            f.write(b"--B--\r\n")
        h = proxy.Handler.__new__(proxy.Handler)

        def transcode(_src, dst):
            with open(dst, "wb") as out:
                out.write(b"wav")
            return 3

        h._transcode = transcode
        with mock.patch.object(proxy, "read_speaking_tag", return_value=events):
            path, _ = h._rebuild(tmp, raw, "multipart/form-data; boundary=B", 0)
        with open(path, "rb") as f:
            return f.read(), h._events

    def test_marked_recording_asks_for_word_times_and_no_voice_guessing(self):
        body, events = self.sent(EVENTS)
        self.assertIn(b'name="diarize"\r\n\r\nfalse\r\n', body)
        self.assertIn(b'name="timestamp_granularities[]"\r\n\r\nword\r\n', body)
        self.assertNotIn(b"true", body)
        self.assertEqual(events, EVENTS)

    def test_unmarked_recording_is_asked_as_before(self):
        body, events = self.sent([])
        self.assertIn(b'name="diarize"\r\n\r\ntrue\r\n', body)
        self.assertNotIn(b"timestamp_granularities", body)
        self.assertFalse(events)

    def test_plain_text_request_is_left_alone(self):
        body, events = self.sent(EVENTS, "json")
        self.assertNotIn(b"timestamp_granularities", body)
        self.assertFalse(events)


class Reply(unittest.TestCase):
    """The reply Talk receives, not only the object name_the_speakers returns."""

    def forward(self, events):
        sent = json.dumps(reply(said("one two.", 2), said("three.", 12))).encode()

        class Reply200:
            status = 200

            def read(self, _n):
                return sent

            def getheaders(self):
                return []

        class Upstream:
            def __init__(self, *a, **k):
                pass

            def putrequest(self, *a, **k):
                pass

            def putheader(self, *a):
                pass

            def endheaders(self):
                pass

            def send(self, _chunk):
                pass

            def getresponse(self):
                return Reply200()

            def close(self):
                pass

        h = proxy.Handler.__new__(proxy.Handler)
        h.path, h.headers, h.wfile = "/v1/audio/transcriptions", {}, io.BytesIO()
        h._events = events
        h.send_response = h.send_header = lambda *a: None
        h.end_headers = lambda: None
        err = io.StringIO()
        with mock.patch.object(proxy.http.client, "HTTPConnection", Upstream), mock.patch.object(proxy.sys, "stderr", err):
            h._forward("POST", io.BytesIO(b""), 0, None)
        return json.loads(h.wfile.getvalue()), err.getvalue()

    def test_names_reach_the_reply(self):
        doc, _ = self.forward(EVENTS)
        self.assertEqual(lines(doc), [("Ann", "one two."), ("Ben", "three.")])

    def test_log_says_how_many_spoke_and_not_who(self):
        _, logged = self.forward(EVENTS)
        self.assertIn("speaker names: 2 people", logged)
        self.assertNotIn("Ann", logged)
        self.assertNotIn("Ben", logged)

    def test_a_failure_in_the_name_step_logs_no_name(self):
        with mock.patch.object(proxy, "name_the_speakers", side_effect=KeyError("Ann")):
            doc, logged = self.forward(EVENTS)
        self.assertIn("speaker names skipped: KeyError", logged)
        self.assertNotIn("Ann", logged)
        self.assertEqual(doc["text"], "one two. three.")


if __name__ == "__main__":
    unittest.main()
