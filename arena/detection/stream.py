"""Bounded one-frame Gzip reader for large standalone (including tar member) networks."""

import zlib
from dataclasses import dataclass
from typing import BinaryIO

from .tensors import kata

BLOCK = 256 << 10


@dataclass
class GzipInput:
    prefix: bytes
    file: BinaryIO
    size: int

    def __len__(self):
        return self.size

    def blocks(self, budget):
        decoder = zlib.decompressobj(31)
        chunk = self.prefix
        while chunk:
            block = decoder.decompress(chunk, BLOCK)
            budget -= len(block)
            if budget < 0:
                raise OverflowError("Expansion limit exceeded")
            if block:
                yield block
            if decoder.eof:
                return
            chunk = decoder.unconsumed_tail or self.file.read(BLOCK)
        raise ValueError("Truncated frame")


def kata_stream(buffer, chunks):
    """Leave the last tensor and its marker pending until its successor arrives."""
    for chunk in chunks:
        buffer.extend(chunk)
        if len(buffer) >= (2 << 20):
            end = buffer.rfind(b"@BIN@")
            if end > buffer.find(b"@BIN@"):
                yield from kata(buffer[:end])
                buffer = buffer[end:]
    yield from kata(buffer)
