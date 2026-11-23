import pytest

from parser import detect_log_structure, parse_with_detected_structure

JSON_LINES = "\n".join([
    '{"timestamp": "2026-08-24 12:00:00", "level": "INFO", "message": "worker started"}',
    '{"timestamp": "2026-08-24 12:00:05", "level": "WARN", "message": "High CPU: 89%"}',
    '{"timestamp": "2026-08-24 12:00:10", "level": "ERROR", "message": "pool saturated: 20/20"}',
])
CSV = "\n".join([
    "2026-08-24 12:05:00,INFO,dispatcher active",
    "2026-08-24 12:05:05,WARN,Disk reaching capacity: 87%",
    "2026-08-24 12:05:10,ERROR,Payment gateway HTTP 504",
])
BRACKETED = "\n".join([
    "[2026-08-24T12:10:00Z] [INFO] Worker node initialized (PID 5012)",
    "[2026-08-24T12:10:05Z] [WARN] Heap memory alert: 86% utilized",
    "[2026-08-24T12:10:10Z] [ERROR] OutOfMemoryError: Java heap space exhausted",
])


@pytest.mark.parametrize("text,expected_format", [
    (JSON_LINES, "json_lines"), (CSV, "csv"), (BRACKETED, None),
])
def test_format_detected_and_all_events_parsed(text, expected_format):
    structure = detect_log_structure(text.splitlines())
    if expected_format:
        assert structure["format"] == expected_format
    events = parse_with_detected_structure(text, structure)
    assert [e["level"] for e in events] == ["INFO", "WARN", "ERROR"]
