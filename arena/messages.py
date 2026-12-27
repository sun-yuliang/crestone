"""Keep annotations separate from move validation, clock totals and ratings."""

from django.conf import settings

from worker.gomoku import PLAY_FAULTS, PLAY_PASSED
from worker.messages import COMMENT_FIELDS, speech


def checked_practice(value):
    if (
        isinstance(value, dict)
        and value.keys() == PLAY_PASSED.keys()
        and all(isinstance(v, str) and v in PLAY_FAULTS | {"passed"} for v in value.values())
    ):
        return {stage: value[stage] for stage in PLAY_PASSED}


def play_report(source):
    if not isinstance(source, dict):
        return {}
    result = {}
    for key, limit in (("depth", 255), ("nodes", 10**12), ("winrate", 100)):
        value = source.get(key)
        if type(value) is int and 0 <= value <= limit:
            result[key] = value
    for key in COMMENT_FIELDS.values():
        if text := speech(source.get(key)):
            result[key] = text
    return result


def validated_reports(source, record):
    if not isinstance(source, dict):
        return {}
    reports = {}
    # Only accept absolute, one-based ply numbers with a verified move.
    start = len(record["opening"]) + 1
    for ply in range(start, start + len(record["moves"])):
        item = source.get(str(ply))
        if not isinstance(item, dict):
            continue
        report = {}
        rate = item.get("winrate")
        if type(rate) is int and 0 <= rate <= 100:
            report["winrate"] = rate
        for key in COMMENT_FIELDS.values():
            if text := speech(item.get(key)):
                report[key] = text
        if report:
            reports[str(ply)] = report
    return reports


def public_reports(record, black_id, white_id, *, en):
    """Select one author-provided comment per move and moderate it before serialization."""
    muted = settings.MUTED_ENGINES
    engines = (str(black_id), str(white_id))
    preferred, fallback = ("say", "say_cn") if en else ("say_cn", "say")
    reports = {}
    for ply, item in record.get("reports", {}).items():
        report = {"winrate": item["winrate"]} if "winrate" in item else {}
        comment = item.get(preferred) or item.get(fallback)
        if comment and "*" not in muted and engines[(int(ply) - 1) % 2] not in muted:
            text = "".join(c for c in comment.casefold() if c.isalnum())
            if not any(word in text for word in settings.BLOCKED_PHRASES):
                report["say"] = comment
        if report:
            reports[ply] = report
    return reports
