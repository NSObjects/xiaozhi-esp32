"""Check aggregate measurements without requiring a board."""

import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "vision_stats", Path(__file__).resolve().parents[1] / "vision_stats.py"
)
stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stats)

FRAME = ("I (123) Vision: seq={} status={} bytes={} ms=90 capture_ms=20 "
         "http_ms=70 heap=12345 psram=34567 stack=4096")


class VisionStatsTest(unittest.TestCase):
    def test_counts_latency_and_privacy(self):
        result = stats.summarize([
            "unrelated private line", FRAME.format(7, 204, 1200),
            FRAME.format(8, 429, 1900), FRAME.format(9, 0, 0),
        ], 4)
        self.assertEqual((result["attempts"], result["captured"], result["accepted"]), (3, 2, 1))
        self.assertEqual(result["accepted_fps"], 0.25)
        self.assertEqual(result["success_fraction"], 1 / 3)
        self.assertEqual(result["jpeg_bytes"], {"p50": 1200, "p95": 1900})
        self.assertNotIn("private", json.dumps(result))

    def test_missing_reset_and_truncated_input(self):
        frame = FRAME.format(1, 204, 1500)
        for lines in ([], [frame, frame], [frame, FRAME.format(3, 204, 20)], [frame[:-12]]):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                stats.summarize(lines, 30)
        with self.assertRaises(ValueError):
            stats.summarize([frame], 0)
