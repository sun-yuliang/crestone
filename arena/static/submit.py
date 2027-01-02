"""Crestone submission client. Prefer the latest Python 3.13.x. Standard library only."""

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import stat
import sys
import tarfile
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PROJECT = "gomoku-freestyle"
API = "/api/v2/submissions/"
MAX_SIZE = 256 << 20


def pack(stage, target):
    """Only pack an explicit, clean runtime directory. Set Unix modes on Windows too."""
    if (
        stage.is_symlink()
        or getattr(stage, "is_junction", lambda: False)()
        or not (stage / "pbrain").is_file()
        or stage.resolve() in target.resolve().parents
    ):
        raise SystemExit("Use a separate directory with a root pbrain and an output outside it.")
    if target.exists():
        raise SystemExit("Output already exists. Choose a new archive name.")
    paths = runtime_files(stage)
    with target.open("xb") as output:
        try:
            write_archive(stage, paths, output)
        except BaseException:
            output.close()
            target.unlink(missing_ok=True)
            raise


def runtime_files(stage):
    # Validate before descending: a Windows junction can point outside the package.
    pending = [stage]
    paths = []
    count = 0
    while pending:
        for path in pending.pop().iterdir():
            count += 1
            if count > 4096:
                raise SystemExit("Too many archive entries.")
            name = path.relative_to(stage)
            if (
                path.is_symlink()
                or getattr(path, "is_junction", lambda: False)()
                or len(name.parts) > 24
                or len(str(name)) > 512
                or "\\" in name.as_posix()
                or path.name.startswith(".")
            ):
                raise SystemExit("Remove links, hidden or invalid paths from the runtime directory.")
            if path.is_dir():
                pending.append(path)
            elif path.is_file():
                paths.append(path)
            else:
                raise SystemExit("Only regular files are supported.")
    return sorted(paths)


def write_archive(stage, paths, output):
    total = 0
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path in paths:
            name = path.relative_to(stage)
            info = tarfile.TarInfo(name.as_posix())
            info.size = path.stat().st_size
            total += info.size
            if total > 1 << 30:
                raise SystemExit("Uncompressed size exceeds 1 GiB.")
            with path.open("rb") as source:
                head = source.read(4)
                source.seek(0)
                executable = name.as_posix() == "pbrain" or head.startswith((b"#!", b"\x7fELF"))
                info.mode = 0o755 if executable or path.stat().st_mode & 0o111 else 0o644
                archive.addfile(info, source)
    if output.tell() > MAX_SIZE:
        raise SystemExit("Package exceeds 256 MiB.")


def multipart(source, original, prefix, suffix):
    """Keep the exact Content-Length and never send a changed file's closing boundary."""
    yield prefix
    remaining = original.st_size
    while remaining:
        block = source.read(min(remaining, 256 << 10))
        if not block:
            raise OSError("Truncated package")
        remaining -= len(block)
        yield block
    current = os.fstat(source.fileno())
    if current.st_size != original.st_size or current.st_mtime_ns != original.st_mtime_ns:
        raise OSError("Package changed during upload")
    yield suffix


def device_details():
    """Report only a short computer name and OS family for the approval screen."""
    system = {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(sys.platform, "Agent")
    if system == "Windows":
        version = sys.getwindowsversion()
        major, _, build = version.platform_version
        if version.product_type == 1 and major == 10:
            system = "Windows 11" if build >= 22000 else "Windows 10"
    details = {"project": PROJECT, "platform": system}
    try:
        name = socket.gethostname().split(".", 1)[0].strip()
    except OSError:
        return details
    if (
        re.fullmatch(r"[\w][\w -]{0,25}", name)
        and not name.isdecimal()
        and name.casefold() not in {"localhost", "localhost6", "unknown", system.casefold()}
    ):
        details["device_name"] = name
    return details


def device_directory():
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "Crestone" / "devices"
    return Path.home() / ".local" / "state" / "crestone" / "devices"


def windows_protect(data, decrypt=False):
    """Use Windows DPAPI for the signed-in user, with no interactive prompt."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    out = Blob()
    crypt = ctypes.windll.crypt32
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


class DeviceStore:
    """One local pairing per OS user, site origin and competition."""

    def __init__(self, origin):
        self.scope = hashlib.sha256((origin + "\n" + PROJECT).encode()).hexdigest()
        directory = device_directory()
        if not directory.is_absolute():
            raise SystemExit("A private local user directory is required.")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.check(directory, directory=True)
        self.path = directory / ("." + self.scope + ".device")

    @contextmanager
    def pairing_lock(self):
        # Concurrent launches must not replace one another's pending pairing.
        # The OS releases this lock on close, including after a client crash.
        with self.path.with_suffix(".lock").open("a+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SystemExit("Another client is checking this device. Retry shortly.") from None
            yield

    @staticmethod
    def check(path, directory=False):
        attrs = path.lstat()
        valid = stat.S_ISDIR if directory else stat.S_ISREG
        if not valid(attrs.st_mode) or getattr(path, "is_junction", lambda: False)():
            raise SystemExit("Unsafe local device store.")
        if os.name != "nt" and (attrs.st_uid != os.getuid() or attrs.st_mode & 0o077):
            raise SystemExit("The Crestone device store must be private to this user.")

    def load(self):
        try:
            self.check(self.path)
        except FileNotFoundError:
            return None
        data = self.path.read_bytes()
        if os.name == "nt":
            data = windows_protect(data, decrypt=True)
        scope, _, secret = data.decode("ascii").partition("\n")
        if scope != self.scope or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
            raise SystemExit("Invalid local device record. Check the selected site.")
        return secret

    def save(self, secret):
        data = (self.scope + "\n" + secret).encode("ascii")
        if os.name == "nt":
            data = windows_protect(data)
        # mkstemp sets 0600 before any bytes are written. Never use the build directory.
        fd, path = tempfile.mkstemp(prefix=".pair-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(path, self.path)
        finally:
            if os.path.exists(path):
                os.unlink(path)


class DeviceRejected(SystemExit):
    """Only an explicit 401 can trigger a new pairing on a subsequent run."""


def submit(site, path):
    url = urlsplit(site)
    if (
        url.path not in ("", "/")
        or url.query
        or url.fragment
        or url.username is not None
        or not url.hostname
        or url.scheme not in ("http", "https")
        or "\\" in site
        or (url.scheme == "http" and url.hostname not in ("127.0.0.1", "localhost", "::1"))
    ):
        raise SystemExit("Use the official HTTPS origin. HTTP is only allowed on loopback.")
    site = site.rstrip("/")
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    port = url.port if url.port is not None else connection.default_port
    origin = f"{url.scheme}://{url.hostname}:{port}"
    if path.is_symlink() or not path.is_file() or not path.name.endswith(".tar.gz"):
        raise SystemExit("Expected a regular .tar.gz file up to 256 MiB.")
    with path.open("rb") as source, closing(connection(url.hostname, port, timeout=90)) as conn:
        original = os.fstat(source.fileno())
        if not stat.S_ISREG(original.st_mode) or not 0 < original.st_size <= MAX_SIZE:
            raise SystemExit("Expected a regular .tar.gz file up to 256 MiB.")
        return transfer(site, origin, conn, source, original)


def transfer(site, origin, conn, source, original):
    store = DeviceStore(origin)
    secret = None

    def request(endpoint=API, data=None, content_type="application/x-www-form-urlencoded", length=None):
        headers = {"Accept": "application/json", "Content-Type": content_type}
        if length is not None:
            headers["Content-Length"] = str(length)
        if secret and endpoint.startswith(API):
            headers["Authorization"] = "Device " + secret
        try:
            conn.request("GET" if data is None else "POST", endpoint, data, headers)
            with conn.getresponse() as response:
                payload = response.read(65537)
                if len(payload) > 65536 or not response.isclosed():
                    raise ValueError("Unexpected response length")
            if response.status in (200, 201, 202):
                return json.loads(payload)
            if response.status == 401:
                raise DeviceRejected("Device access declined, expired or revoked. Run again to pair.")
            if response.status == 429:
                raise SystemExit("Rate limited. Retry after " + response.getheader("Retry-After", "60") + " s.")
            if response.status in (400, 403, 409):
                raise SystemExit(json.loads(payload)["message"])
            raise SystemExit(f"HTTP {response.status}. No redirects or automatic re-upload.")
        except (OSError, http.client.HTTPException, ValueError):
            conn.close()
            raise

    def info(endpoint=API):
        for attempt in range(4):
            try:
                return request(endpoint)
            except (OSError, http.client.HTTPException):
                if attempt == 3:
                    raise
                time.sleep(3)

    with store.pairing_lock():
        secret = store.load()
        if secret:
            try:
                state = info()
            except DeviceRejected:
                secret = None
        if not secret:
            state = request("/api/v2/devices/", urlencode(device_details()))
            secret = state.pop("credential")
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret) or state["authorized"]:
                raise SystemExit("Invalid pairing response.")
            # Persist before opening the link so an interrupted client can resume.
            store.save(secret)
    if not state["authorized"]:
        link = state["verification_url"]
        if not re.fullmatch(re.escape(site) + r"/devices/[a-f0-9-]{36}/approve/", link):
            raise SystemExit("Invalid pairing response.")
        print("Pair on Crestone:", link, flush=True)
        while True:
            time.sleep(3)
            state = info()
            if state["authorized"]:
                break

    if state["project"] != PROJECT:
        raise SystemExit("Wrong competition. No upload.")
    print("Authorized for", state["engine"], flush=True)
    if not state["can_submit"]:
        raise SystemExit(f"Upload blocked. Pending: {state['pending']}. Retry after {state['retry_after']} s.")
    boundary = secrets.token_hex(24)
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="project"\r\n\r\n{PROJECT}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="package"; filename="engine.tar.gz"\r\n'
        "Content-Type: application/gzip\r\n\r\n"
    ).encode()
    suffix = f"\r\n--{boundary}--\r\n".encode()
    body = multipart(source, original, prefix, suffix)
    try:
        current = request(
            API, body, "multipart/form-data; boundary=" + boundary, len(prefix) + original.st_size + len(suffix)
        )
    except (OSError, http.client.HTTPException, ValueError):
        raise SystemExit("Upload uncertain. Check the engine page before sending again.") from None
    print("Queued", current["id"], flush=True)
    submission = API + str(int(current["id"])) + "/"
    while True:
        time.sleep(3)
        result = info(submission)
        if result["id"] != current["id"] or result["engine_id"] != current["engine_id"]:
            raise SystemExit("Unexpected submission. Stop and check the website.")
        if result["status"] != "pending":
            break
    print(json.dumps(result, ensure_ascii=True), flush=True)
    if result["status"] != "passed" or not result["active"]:
        raise SystemExit("No release. Check the validation result before retrying.")
    print(site + "/games/?project=" + result["project"] + "&engine=" + str(result["engine_id"]), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pack", type=Path, metavar="RUNTIME_DIR")
    action.add_argument("--site", metavar="ORIGIN")
    args = parser.parse_args()
    if args.pack:
        pack(args.pack, args.archive)
    else:
        submit(args.site, args.archive)


if __name__ == "__main__":
    try:
        main()
    except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:
        sys.exit(f"{type(exc).__name__}. Check the local package and submission status before retrying.")
