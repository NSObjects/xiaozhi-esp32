"""Summarize one uninterrupted, timed Korvo2 Vision run from serial stdin."""

import argparse
import json
import math
import re
import sys
from collections import Counter

# Extract numeric telemetry only. Never print input lines from the serial port.
FRAME = re.compile(
    r"Vision: seq=(\d+) status=(-?\d+) bytes=(\d+) ms=(\d+) "
    r"capture_ms=(\d+) http_ms=(\d+) heap=(\d+) psram=(\d+) stack=(\d+)\b"
)


def distribution(samples):
    ordered = sorted(samples)
    if not ordered:
        return None
    return {f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] for p in (50, 95)}


def summarize(lines, seconds):
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("provide the positive measured duration in seconds")
    rows = []
    for line in lines:
        match = FRAME.search(line)
        if not match:
            if "Vision: seq=" in line:
                raise ValueError("incomplete telemetry or incompatible firmware")
            continue
        row = tuple(map(int, match.groups()))
        if rows and row[0] != rows[-1][0] + 1:
            raise ValueError("sequence gap or reconnect; isolate a complete continuous run")
        rows.append(row)
    if not rows:
        raise ValueError("no Vision frame telemetry")
    accepted = [row for row in rows if row[1] == 204]
    return {
        "seconds": seconds,
        "attempts": len(rows),
        "captured": sum(row[2] > 0 for row in rows),
        "accepted": len(accepted),
        "status_counts": dict(Counter(row[1] for row in rows)),
        "success_fraction": len(accepted) / len(rows),
        "accepted_fps": len(accepted) / seconds,
        "jpeg_bytes": distribution(row[2] for row in rows if row[2]),
        "elapsed_ms": distribution(row[3] for row in rows),
        "capture_ms": distribution(row[4] for row in rows),
        "http_ms": distribution(row[5] for row in rows if row[2]),
        "min_internal_bytes": min(row[6] for row in rows),
        "min_psram_bytes": min(row[7] for row in rows),
        "min_stack_bytes": min(row[8] for row in rows),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", required=True, type=float)
    args = parser.parse_args()
    try:
        print(json.dumps(summarize(sys.stdin, args.seconds), indent=2))
    except ValueError as err:
        parser.error(str(err))
