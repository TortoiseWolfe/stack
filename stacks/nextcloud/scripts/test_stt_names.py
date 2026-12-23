"""Name step of stt-prompt-proxy.py. Run: python3 -m unittest test_stt_names (from this folder)."""
import importlib.util
import io
import json
import os
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("STT_API_KEY", "x")
spec = importlib.util.spec_from_file_location("stt_proxy", os.path.join(HERE, "stt-prompt-proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


def seg(start, end, speaker):
    return {"start": start, "end": end, "speaker": speaker, "text": "x"}


EVENTS = [[1.0, "Ann", 1], [9.0, "Ann", 0], [11.0, "Bob", 1], [20.0, "Bob", 0],
          [22.0, "Ann", 1], [30.0, "Ann", 0]]


class Names(unittest.TestCase):
    def test_labels_become_names(self):
        doc = {"segments": [seg(1, 9, "0"), seg(11, 20, "1"), seg(22, 30, "0")]}
        out, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(mapping, {"0": "Ann", "1": "Bob"})
        self.assertEqual([s["speaker"] for s in out["segments"]], ["Ann", "Bob", "Ann"])

    def test_labels_swapped_still_right(self):
        doc = {"segments": [seg(1, 9, "1"), seg(11, 20, "0"), seg(22, 30, "1")]}
        _, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(mapping, {"1": "Ann", "0": "Bob"})

    def test_no_events_changes_nothing(self):
        doc = {"segments": [seg(1, 9, "0")]}
        out, mapping = proxy.name_the_speakers(doc, [])
        self.assertEqual(mapping, {})
        self.assertEqual(out["segments"][0]["speaker"], "0")

    def test_two_people_under_one_label_are_named_per_line(self):
        doc = {"segments": [seg(1, 9, "0"), seg(11, 19, "0")]}
        out, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(mapping, {})
        self.assertEqual([s["speaker"] for s in out["segments"]], ["Ann", "Bob"])

    def test_line_nobody_was_heard_in_keeps_number(self):
        doc = {"segments": [seg(40, 48, "0")]}
        out, _ = proxy.name_the_speakers(doc, EVENTS + [[31.0, "Ann", 1], [32.0, "Ann", 0]])
        self.assertEqual(out["segments"][0]["speaker"], "0")

    def test_three_voices_talking_over_each_other(self):
        events = [[0.0, "Ann", 1], [10.0, "Ann", 0], [7.0, "Bob", 1], [20.0, "Bob", 0],
                  [18.0, "Cam", 1], [30.0, "Cam", 0]]
        doc = {"segments": [seg(0, 9, "0"), seg(9, 19, "1"), seg(19, 30, "1")]}
        out, _ = proxy.name_the_speakers(doc, events)
        self.assertEqual([s["speaker"] for s in out["segments"]], ["Ann", "Bob", "Cam"])

    def test_count_is_people_who_talked(self):
        self.assertEqual(proxy.speaker_count(EVENTS), 2)
        self.assertEqual(proxy.speaker_count(EVENTS + [[50.0, "Late", 1], [51.0, "Quiet", 0]]), 3)

    def test_relabel_takes_most_overlap_and_keeps_words(self):
        doc = {"segments": [dict(seg(1, 9, "0"), text="a b"), seg(11, 20, "0"), seg(40, 41, "0")]}
        turns = [{"start": 0, "end": 10, "speaker": "SPEAKER_00"}, {"start": 10, "end": 21, "speaker": "SPEAKER_01"}]
        out = proxy.relabel_speakers(doc, turns)
        self.assertEqual([s["speaker"] for s in out["segments"]], ["0", "1", "0"])
        self.assertEqual(out["segments"][0]["text"], "a b")

    def test_words_are_untouched(self):
        doc = {"segments": [dict(seg(1, 9, "0"), text="the exact words")]}
        out, _ = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(out["segments"][0]["text"], "the exact words")

    def test_repeated_events_are_not_counted_twice(self):
        iv = proxy.speaking_intervals([[1.0, "Ann", 1], [2.0, "Ann", 0], [2.5, "Ann", 1], [4.0, "Ann", 0]], 10.0)
        self.assertEqual(len(iv["Ann"]), 1)

    def test_one_name_never_goes_to_two_labels(self):
        doc = {"segments": [seg(1, 5, "0"), seg(5, 9, "1")]}
        _, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(len(set(mapping.values())), len(mapping))

    def test_name_is_cleaned(self):
        self.assertEqual(proxy._clean_name("A\nB: C"), "A B C")
        self.assertEqual(len(proxy._clean_name("x" * 200)), proxy.NAME_MAX_LEN)

    def test_speaking_times_are_moved_back(self):
        iv = proxy.speaking_intervals([[10.0, "Ann", 1], [20.0, "Ann", 0]], 50.0)
        self.assertAlmostEqual(iv["Ann"][0][0], 10.0 + proxy.NAME_SHIFT - proxy.NAME_PAD)
        self.assertAlmostEqual(iv["Ann"][0][1], 20.0 + proxy.NAME_SHIFT + proxy.NAME_PAD)

    def test_open_speaking_runs_to_end(self):
        iv = proxy.speaking_intervals([[5.0, "Ann", 1]], 50.0)
        self.assertEqual(iv["Ann"][0][1], 50.0 + proxy.NAME_PAD)


class Reply(unittest.TestCase):
    """The reply Talk receives, not only the object name_the_speakers returns."""

    def test_lines_named_one_by_one_reach_the_reply(self):
        sent = json.dumps({"segments": [seg(1, 9, "0"), seg(11, 19, "0")]}).encode()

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
        h._events, h._wav = EVENTS, None
        h.send_response = h.send_header = lambda *a: None
        h.end_headers = lambda: None
        with mock.patch.object(proxy.http.client, "HTTPConnection", Upstream):
            h._forward("POST", io.BytesIO(b""), 0, None)
        names = [s["speaker"] for s in json.loads(h.wfile.getvalue())["segments"]]
        self.assertEqual(names, [EVENTS[0][1], EVENTS[2][1]])


if __name__ == "__main__":
    unittest.main()
