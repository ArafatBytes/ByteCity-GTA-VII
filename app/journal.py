"""Append-only JSONL journal: one line per session creation, processed event, given-up seq."""
import json
import logging
import os

log = logging.getLogger("nightwatch.journal")
enabled = True  # session.restore() switches this off while replaying
_fh = None


def _path():
    d = os.environ.get("JOURNAL_DIR", "data")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "journal.jsonl")


def append(rec):
    global _fh
    if not enabled:
        return
    try:
        if _fh is None:
            p = _path()
            torn = False
            if os.path.exists(p) and os.path.getsize(p) > 0:
                with open(p, "rb") as f:
                    f.seek(-1, 2)
                    torn = f.read(1) != b"\n"
            _fh = open(p, "a", encoding="utf-8")
            if torn:  # crash mid-write: start a fresh line
                _fh.write("\n")
        _fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
        _fh.flush()
    except Exception:
        log.exception("journal write failed")


def read():
    p = _path()
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                log.warning("skipping unreadable journal line")


def close():
    global _fh
    if _fh:
        _fh.close()
    _fh = None
