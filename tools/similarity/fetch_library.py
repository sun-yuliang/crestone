"""Stage pinned, public Gomocup artifacts offline. Never load or execute their contents."""

import argparse
import hashlib
import json
import re
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

MANIFEST = Path(__file__).with_name("gomocup.json")
MAX_ARCHIVE = 512 << 20
MAX_MEMBER = 384 << 20


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(name, target, checksum):
    if target.exists():
        if digest(target) != checksum:
            raise ValueError(f"Unexpected archive digest for {name}")
        return
    url = f"https://download.gomocup.com/ai/{name}.zip"
    with tempfile.NamedTemporaryFile(dir=target.parent, delete_on_close=False) as tmp:
        with urllib.request.urlopen(url, timeout=90) as src:
            while block := src.read(1 << 20):
                if tmp.tell() + len(block) > MAX_ARCHIVE:
                    raise ValueError("Oversized archive")
                tmp.write(block)
        tmp.close()
        if digest(Path(tmp.name)) != checksum:
            raise ValueError(f"Unexpected archive digest for {name}")
        Path(tmp.name).replace(target)


def stage(root, entries):
    archives = {}
    for entry in entries:
        for relative in entry["files"]:
            name, member = relative.split("/", 1)
            if (
                not re.fullmatch(r"[A-Z0-9_]+(?:\.[A-Z0-9]+)*", name)
                or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", member)
                or ".." in PurePosixPath(member).parts
            ):
                raise ValueError("Invalid manifest member")
            checksum = entry["archive_sha256"]
            expected, members = archives.setdefault(name, (checksum, set()))
            if expected != checksum:
                raise ValueError("Inconsistent release pin")
            members.add(member)

    root.mkdir(parents=True, exist_ok=True)
    for name, (checksum, members) in archives.items():
        archive = root / f"{name}.zip"
        download(name, archive, checksum)
        with zipfile.ZipFile(archive) as package:
            for member in sorted(members):
                info = package.getinfo(member)
                target = root / name / member
                if not target.resolve().is_relative_to(root) or info.file_size > MAX_MEMBER or info.is_dir():
                    raise ValueError("Invalid output member")
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, delete_on_close=False) as tmp:
                    with package.open(info) as src:
                        shutil.copyfileobj(src, tmp, length=1 << 20)
                    tmp.close()
                    Path(tmp.name).replace(target)
        print(f"{name}: verified {len(members)} file(s)", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Dedicated local cache outside Git")
    args = parser.parse_args()
    stage(args.root.resolve(), json.loads(MANIFEST.read_text(encoding="utf-8")))
