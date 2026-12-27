"""Lexical fingerprints of source submitted as data. No parser or user imports."""

import re
from array import array
from collections import deque

from .sketch import LIMIT, hash64, retain

SUFFIXES = {".py", ".lua", ".js", ".sh", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".rs", ".java"}
KEYWORDS = frozenset(
    b"if else elif for while return break continue do try catch except switch case throw class struct "
    b"void int char float double bool const auto static true false null def fn let var function in import "
    b"from not and or pass None True False self this public private namespace template new delete".split()
)


def lexer(comment):
    return re.compile(
        rb"""(?P<string>"(?:[^"\\\n]|\\.)*+"|'(?:[^'\\\n]|\\.)*+')|"""
        rb"(?P<comment>" + comment + rb")|(?P<word>[\w]+)|[^\s\w]",
        re.DOTALL,
    )


C_LIKE = lexer(rb"//[^\n]*|/\*.*?(?:\*/|\Z)")
HASH = lexer(rb"\#[^\n]*")
LUA = lexer(rb"--[^\n]*")


def signatures(data, suffix, target):
    """Use local identifier back-references and rightmost-minimum winnowing."""
    tokens = array("Q")
    last = {}
    pattern = LUA if suffix == ".lua" else HASH if suffix in (".py", ".sh", "") else C_LIKE
    for match in pattern.finditer(data):
        if match.lastgroup == "comment":
            continue
        value = match[0]
        if match.lastgroup == "word" and not value[:1].isdigit() and value not in KEYWORDS:
            index = len(tokens)
            distance = index - last.get(value, -32)
            last[value] = index
            tokens.append(distance if distance <= 16 else 0)
        else:
            tokens.append(hash64(value))
    if len(tokens) < 128:
        return
    view = memoryview(tokens).cast("B")
    minima = deque()
    for i in range(len(tokens) - 8):
        value = hash64(view[8 * i : 8 * (i + 9)])
        while minima and minima[-1][1] >= value:
            minima.pop()
        minima.append((i, value))
        if minima[0][0] <= i - 4:
            minima.popleft()
        if i >= 3:
            target.add(minima[0][1])
            if len(target) > 2 * LIMIT:
                retain(target)
