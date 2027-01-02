"""One bounded, verified HTTPS connection per queue thread."""

import json
import os
import select
import ssl
import threading
from contextlib import contextmanager
from http.client import HTTPSConnection
from urllib.error import HTTPError
from urllib.parse import urlsplit

_local = threading.local()


def _connection(address, timeout):
    # The supervisor can fork a replacement after it has checked leases.
    # Never share a TLS stream with a child or the practice download thread.
    ca = os.getenv("QUEUE_CA")
    key = (os.getpid(), address, ca)
    if getattr(_local, "key", None) != key:
        target = urlsplit(address)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.query
            or target.fragment
        ):
            raise RuntimeError("Expected an HTTPS queue origin and path")
        context = ssl.create_default_context(cafile=ca)
        if hasattr(_local, "client"):
            _local.client.close()
        _local.client = HTTPSConnection(target.hostname, target.port, context=context)
        _local.prefix = target.path.rstrip("/")
        _local.key = key
    client = _local.client
    client.timeout = timeout
    if client.sock is not None:
        # A readable idle connection usually means the proxy closed it.
        if select.select([client.sock], [], [], 0)[0]:
            client.close()
        else:
            client.sock.settimeout(timeout)
    return client


@contextmanager
def request(path, data=None, lease="", *, timeout=60):
    """Never follow redirects or transparently replay a potentially committed POST."""
    address = os.environ["QUEUE_URL"]
    client = _connection(address, timeout)
    headers = {"Authorization": "Bearer " + os.environ["WORKER_TOKEN"], "X-Lease": lease}
    body = None
    if data is not None:
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    reusable = False
    try:
        client.request("GET" if body is None else "POST", _local.prefix + path, body, headers)
        with client.getresponse() as response:
            if not 200 <= response.status < 300:
                raise HTTPError(address + path, response.status, response.reason, response.headers, None)
            if response.length == 0:
                response.read()
            yield response
            # Drop interrupted package streams instead of draining unbounded bodies.
            reusable = response.isclosed() and response.length in (0, None)
    finally:
        if not reusable:
            client.close()
