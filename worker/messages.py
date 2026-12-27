"""Optional, public Gomocup annotations. Never interpret these as referee commands."""

import re

ALLOWED = re.compile(
    r"""[a-zA-Z0-9 .,!?;:'"()/%+_=~\-"""
    r"\u3400-\u4dbf\u4e00-\u9fff〇，。！？、；：‘’“”（）《》【】…—～·％]+"
)
LINK = re.compile(r"(?:https?|ftp):|www\.|[a-z0-9-]\.[a-z]{2,}\b", re.IGNORECASE | re.ASCII)
COMMENT_FIELDS = {b"MESSAGE SAY ": "say", b"MESSAGE SAY_CN ": "say_cn"}


def search_stats(report, line):
    """Extract only bounded public counters, never arbitrary engine logs or PV text."""
    if not line[:14].lower().startswith(b"message depth "):
        return
    for key, value in re.findall(rb"\b(depth|nodes) (\d{1,12}(?:\.\d{1,3})?[kmg]?)(?=[\s-]|$)", line.lower()):
        scale = {b"k": 1000, b"m": 10**6, b"g": 10**9}.get(value[-1:], 1)
        count = int(float(value.rstrip(b"kmg")) * scale)
        if count <= (255 if key == b"depth" else 10**12):
            report[key.decode()] = count


def speech(text):
    """Validate the whole line, then take a prefix of at most 16 display units."""
    if not isinstance(text, str) or not ALLOWED.fullmatch(text) or LINK.search(text):
        return ""
    text = text.strip(" ")
    width = 0
    for i, char in enumerate(text):
        width += 1 if char.isascii() else 2
        if width > 16:
            return text[:i].rstrip(" ")
    return text


def collect(report, line):
    """Keep the first valid value of each type for this move only."""
    if line.startswith(b"MESSAGE WINRATE ") and "winrate" not in report:
        value = line.removeprefix(b"MESSAGE WINRATE ").strip(b" ")
        if re.fullmatch(rb"[0-9]{1,3}", value) and int(value) <= 100:
            report["winrate"] = int(value)
        return
    for prefix, key in COMMENT_FIELDS.items():
        if key not in report and line.startswith(prefix):
            if text := speech(line.removeprefix(prefix).decode("utf-8", "replace")):
                report[key] = text
            return
