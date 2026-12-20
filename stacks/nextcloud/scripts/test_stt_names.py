"""Name step of stt-prompt-proxy.py. Run: python3 -m unittest test_stt_names (from this folder)."""
import importlib.util
import os
import unittest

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

    def test_unclear_label_keeps_number(self):
        # label 0 talks half in Ann's time and half in Bob's: no clear winner
        doc = {"segments": [seg(1, 9, "0"), seg(11, 19, "0")]}
        out, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(mapping, {})
        self.assertEqual(out["segments"][0]["speaker"], "0")

    def test_one_name_never_goes_to_two_labels(self):
        doc = {"segments": [seg(1, 5, "0"), seg(5, 9, "1")]}
        _, mapping = proxy.name_the_speakers(doc, EVENTS)
        self.assertEqual(len(set(mapping.values())), len(mapping))

    def test_name_is_cleaned(self):
        self.assertEqual(proxy._clean_name("A\nB: C"), "A B C")
        self.assertEqual(len(proxy._clean_name("x" * 200)), proxy.NAME_MAX_LEN)

    def test_open_speaking_runs_to_end(self):
        iv = proxy.speaking_intervals([[5.0, "Ann", 1]], 50.0)
        self.assertEqual(iv["Ann"][0][1], 50.0 + proxy.NAME_PAD)


if __name__ == "__main__":
    unittest.main()
