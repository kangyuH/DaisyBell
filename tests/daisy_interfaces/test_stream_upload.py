"""Exercise the standard HTTP client's actual framing with memory-only fake sockets."""

import hashlib
import http.client
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from daisy_lark import stream_upload as relay
from daisy_lark.outbound import LarkError


class Platform:
    """Receive sendall calls and supply a synthetic HTTP response, without a network."""

    def __init__(self, host, status, payload):
        self.host = host
        self.request = bytearray()
        self.closed = False
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.response = (
            f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n"
            "X-Tt-Logid: 20250101000000ABCDEF1234\r\n\r\n"
        ).encode() + body

    def sendall(self, block):
        self.request.extend(block)

    def makefile(self, *args):
        return io.BytesIO(self.response)

    def close(self):
        self.closed = True


class StreamUploadTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.credential = Path(root.name) / "test-credential"
        self.credential.write_text("synthetic-token\n")
        self.source = dict(app_id="example-app", tenant_id="example-tenant", token_file=str(self.credential))
        self.binding = {"as": "bot", "upload": self.source}
        self.replies = []
        self.calls = []
        self.success = {"code": 0, "data": {"file_key": "file_sample"}}

        def connect(host, timeout):
            self.assertGreater(timeout, 0)
            response = self.replies.pop(0) if self.replies else (200, self.success)
            wire = Platform(host, *response)
            self.calls.append(wire)
            conn = http.client.HTTPConnection(host, timeout=timeout)
            conn.sock = wire
            return conn

        for mock in (patch.object(http.client, "HTTPSConnection", side_effect=connect),
                     patch.object(relay, "_tokens", {})):
            mock.start()
            self.addCleanup(mock.stop)

    def send(self, data=b"abc", filename="example.txt"):
        return relay.upload(self.binding, filename, io.BytesIO(data), len(data))

    def test_binary_stream_and_utf8_multipart_length(self):
        parts = [b"\x00\xff" * 128, b"binary\r\ncontent"]
        raw = b"".join(parts)
        name = "Example (附件).xlsx"

        def read1(limit):
            self.assertLessEqual(limit, relay.CHUNK_SIZE)
            wire = self.calls[0].request
            if len(parts) == 1:
                self.assertTrue(wire.endswith(raw[:256]))
            return parts.pop(0)

        stream = io.BytesIO()
        stream.read1 = read1
        result = relay.upload(self.binding, name, stream, len(raw))
        self.assertEqual(result, dict(file_key="file_sample", size_bytes=len(raw),
                                      sha256=hashlib.sha256(raw).hexdigest()))
        wire, = self.calls
        self.assertEqual(wire.host, "open.feishu.cn")
        self.assertTrue(wire.closed)
        headers, body = bytes(wire.request).split(b"\r\n\r\n", 1)
        self.assertTrue(headers.startswith(b"POST /open-apis/im/v1/files HTTP/1.1"))
        self.assertNotIn(b"Transfer-Encoding", headers)
        self.assertIn(b"Authorization: Bearer synthetic-token\r\n", headers)
        self.assertIn(f"Content-Length: {len(body)}".encode(), headers)
        boundary = headers.split(b"boundary=")[1].split(b"\r\n")[0]
        self.assertIn(b'name="file_type"\r\n\r\nstream\r\n', body)
        self.assertIn(f'name="file_name"\r\n\r\n{name}\r\n'.encode(), body)
        self.assertIn(f'filename="{name}"'.encode(), body)
        self.assertTrue(body.endswith(b"\r\n\r\n" + raw + b"\r\n--" + boundary + b"--\r\n"))

    def test_limit_and_backpressure(self):
        # Never retain the complete file in the test harness.
        pending = relay.MAX_FILE_SIZE
        sent = 0

        def sendall(wire, block):
            nonlocal sent
            self.assertLessEqual(len(block), relay.CHUNK_SIZE)
            if block.startswith(b"!"):
                sent += len(block)

        def read(size):
            nonlocal pending
            self.assertTrue(0 < size <= min(relay.CHUNK_SIZE, pending))
            self.assertEqual(sent, relay.MAX_FILE_SIZE - pending)
            pending -= size
            return b"!" * size

        source = io.BytesIO()
        source.read1 = read
        with patch.object(Platform, "sendall", sendall):
            result = relay.upload(self.binding, "large.zip", source, relay.MAX_FILE_SIZE)
        self.assertEqual(result["size_bytes"], sent)
        self.assertEqual(pending, 0)

    def test_preflight_and_invalid_input_require_no_request(self):
        self.credential.unlink()
        self.assertEqual(relay.validate(self.binding), ("example-app", "example-tenant"))
        for binding in ({}, {"upload": self.source, "as": "user"}, {"upload": {}},
                        {"upload": dict(self.source, token_file="relative")},
                        {"upload": dict(self.source, app_secret_file="/somewhere")},
                        {"upload": dict(self.source, endpoint="https://example.invalid/")}):
            with self.assertRaises(LarkError):
                relay.validate(binding)
        for filename in ("", "..", ".", "/file.txt", "abc\\x", '"', "a\r\nB", "测" * 86, "\ud800"):
            with self.assertRaises(LarkError) as error:
                self.send(filename=filename)
            self.assertEqual(error.exception.status, 422)
        for size in (True, 0, -1, relay.MAX_FILE_SIZE + 1):
            with self.assertRaises(LarkError):
                relay.upload(self.binding, "example", io.BytesIO(), size)
        with self.assertRaises(LarkError) as error:
            self.send()
        self.assertNotIn(str(self.credential), str(error.exception))
        self.assertEqual(error.exception.details["stage"], "upload_auth")
        self.assertFalse(self.calls)

    def test_truncation_and_deadline_close_connection_without_completing_form(self):
        with self.assertRaises(LarkError) as error:
            relay.upload(self.binding, "short", io.BytesIO(b"abc"), 4)
        self.assertEqual(error.exception.details["reason"], "length_mismatch")
        self.assertTrue(self.calls[-1].request.endswith(b"abc"))
        with patch.object(relay, "_TOTAL_TIMEOUT", 0):
            with self.assertRaises(LarkError) as error:
                self.send()
        self.assertEqual(error.exception.details["reason"], "timeout")
        self.assertTrue(all(wire.closed for wire in self.calls))

    def test_declined_or_malformed_responses_do_not_return_keys_or_private_fields(self):
        for status, payload in (
            (302, self.success), (429, {"code": 99991400}), (500, b"private"),
            (200, b"invalid"), (200, b"x" * 70_000), (200, []), (200, {"code": 0}),
            (200, {"code": 0, "data": {"file_key": "private"}}),
            (200, {"code": 99991672, "msg": "private"}),
        ):
            self.replies.append((status, payload))
            with self.assertRaises(LarkError) as error:
                self.send()
            exc = error.exception
            self.assertNotIn("private", str(exc) + repr(exc.details))
            self.assertEqual(exc.details["stage"], "upload")
            if status == 429:
                self.assertTrue(exc.details["retryable"])
            if payload == {"code": 99991672, "msg": "private"}:
                self.assertEqual(exc.details["reason"], "permission_denied")
                self.assertEqual(exc.details["platform_code"], 99991672)
                self.assertEqual(exc.details["log_id"], "20250101000000ABCDEF1234")
        self.assertEqual(len(self.calls), 9)

    def test_oauth_cache_tracks_credential_rotation_and_expiry(self):
        self.source["app_secret_file"] = self.source.pop("token_file")
        issued = (200, dict(code=0, access_token="test-bearer", expires_in=600))
        self.replies.extend([issued, (200, self.success), (200, self.success), issued,
                             (200, self.success), issued, (200, self.success)])
        with patch.object(relay, "monotonic", return_value=0) as clock:
            self.send()
            self.send()
            self.assertEqual(len(self.calls), 3)
            self.credential.write_text("changed")
            self.send()
            self.assertEqual(len(self.calls), 5)
            clock.return_value = 600
            self.send()
        self.assertEqual(len(self.calls), 7)
        auth = self.calls[0]
        self.assertEqual(auth.host, "accounts.feishu.cn")
        self.assertTrue(auth.request.startswith(b"POST /oauth/v3/token "))
        fields = parse_qs(auth.request.split(b"\r\n\r\n")[1].decode())
        self.assertEqual(fields, dict(grant_type=["client_credentials"], client_id=["example-app"],
                                      client_secret=["synthetic-token"]))
        self.assertIn(b"Authorization: Bearer test-bearer", self.calls[1].request)
        self.assertNotIn(b"synthetic-token", self.calls[1].request)

    def test_expired_token_and_rate_limit_do_not_replay_the_body(self):
        self.source["app_secret_file"] = self.source.pop("token_file")
        issued = (200, dict(code=0, access_token="example-token", expires_in=600))
        self.replies.extend([issued, (200, dict(code=99991663)), issued, (200, dict(code=99991400))])
        with self.assertRaises(LarkError) as expired:
            self.send()
        self.assertEqual(expired.exception.details["platform_code"], 99991663)
        self.assertEqual(len(self.calls), 2)
        with self.assertRaises(LarkError) as limited:
            self.send()
        self.assertEqual(limited.exception.status, 429)
        self.assertTrue(limited.exception.details["retryable"])
        self.assertEqual(len(self.calls), 4)

    def test_rejected_auth_never_uploads(self):
        self.source["app_secret_file"] = self.source.pop("token_file")
        self.replies.append((400, dict(code=20002, error_description="private")))
        with self.assertRaises(LarkError) as error:
            self.send()
        self.assertEqual(error.exception.details["platform_code"], 20002)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual([call.host for call in self.calls], ["accounts.feishu.cn"])
