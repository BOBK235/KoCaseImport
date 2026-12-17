"""Bound decoded bytes, including compressed responses."""
import json
import time


def bounded_json(response, maximum=4 << 20):
    deadline = time.monotonic() + 30
    raw = bytearray()
    for part in response.iter_content(32768):
        if time.monotonic() > deadline or len(raw) + len(part) > maximum:
            raise ValueError('JSON response limit')
        raw.extend(part)
    return json.loads(raw)
