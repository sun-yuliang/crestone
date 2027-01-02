from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from . import transport


class TransportTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(transport, "_local", SimpleNamespace()))
        self.enterContext(
            patch.dict(transport.os.environ, QUEUE_URL="https://example.invalid/queue/", WORKER_TOKEN="test")
        )
        self.factory = self.enterContext(patch.object(transport, "HTTPSConnection"))
        self.client = self.factory.return_value
        self.client.sock = None
        self.response = Mock(status=204, length=0)
        self.response.isclosed.return_value = True
        self.client.getresponse.return_value = nullcontext(self.response)

    def test_reuse_keeps_each_lease_and_deadline_local_to_its_request(self):
        with transport.request("/claim/", {"slot": 1}, timeout=8):
            pass
        self.response.read.assert_called_once_with()
        self.client.sock = Mock()
        with (
            patch.object(transport.select, "select", return_value=([], [], [])),
            transport.request("/leases/", [], "next", timeout=2),
        ):
            pass
        self.client.sock.settimeout.assert_called_once_with(2)
        self.factory.assert_called_once()
        self.client.close.assert_not_called()
        first, second = self.client.request.call_args_list
        self.assertEqual(first.args[:3], ("POST", "/queue/claim/", b'{"slot":1}'))
        self.assertEqual(first.args[3]["X-Lease"], "")
        self.assertEqual(second.args[3]["X-Lease"], "next")
        # A forked child must never continue its parent's connection.
        self.client.sock = None
        with patch.object(transport.os, "getpid", return_value=-1), transport.request("/claim/", {}):
            pass
        self.assertEqual(self.factory.call_count, 2)

    def test_partial_download_and_failed_post_discard_the_connection_without_replay(self):
        self.response.status, self.response.length = 200, 20
        self.response.isclosed.return_value = False
        with transport.request("/package/"):
            pass
        self.client.close.assert_called_once()
        self.client.request.side_effect = ConnectionResetError
        with self.assertRaises(ConnectionResetError), transport.request("/claim/", {}):
            self.fail("No response was received")
        self.assertEqual(self.client.request.call_count, 2)
        self.assertEqual(self.client.close.call_count, 2)

    def test_no_redirects_or_cleartext(self):
        self.response.status = 307
        with self.assertRaises(HTTPError) as error, transport.request("/claim/", {}):
            self.fail("Unexpected redirect")
        self.assertEqual(error.exception.code, 307)
        error.exception.close()
        with (
            patch.dict(transport.os.environ, QUEUE_URL="http://example.invalid/queue"),
            self.assertRaises(RuntimeError),
            transport.request("/claim/", {}),
        ):
            self.fail("Sent a cleartext request")
        self.client.request.assert_called_once()
