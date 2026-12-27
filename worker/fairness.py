"""Lightweight fingerprints of extracted, validated files. No participant code is loaded."""

import hashlib


def content_digest(hashes):
    # Order, compression, timestamps and filenames are irrelevant to exact reuse.
    return hashlib.sha256(b"".join(sorted(hashes))).hexdigest()


def fingerprint(folder):
    hashes = []
    for path in folder.rglob("*"):
        if path.is_file():
            with path.open("rb") as source:
                hashes.append(hashlib.file_digest(source, "sha256").digest())
    return content_digest(hashes)
