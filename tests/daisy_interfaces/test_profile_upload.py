"""Bounded handoff to the packaged bot profile helper, using a synthetic CLI home."""

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from daisy_lark import stream_upload as relay
from daisy_lark.outbound import LarkError


class ProfileTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        settings = self.home / ".lark-cli"
        settings.mkdir()
        app = dict(name="sample", appId="example", brand="feishu", appSecret={"source": "keychain"})
        (settings / "config.json").write_text(json.dumps(dict(apps=[app])))
        self.binding = dict(profile="sample", upload=dict(app_id="example", tenant_id="example",
                                                         profile_home=str(self.home)))
        self.helper = self.home / "helper"
        use = patch.object(relay, "_HELPER", str(self.helper))
        use.start()
        self.addCleanup(use.stop)

    def helper_code(self, code):
        self.helper.write_text("#!/usr/bin/env python3\nimport sys,os,json\n" + code)
        self.helper.chmod(0o700)

    def test_chunks_and_profile_selection(self):
        self.helper_code("""
profile,boundary,n=sys.argv[1:]
assert profile=='sample' and os.environ['HOME']==os.getcwd()
assert 'LARK_APP_SECRET' not in os.environ
incoming=sys.stdin.buffer
assert incoming.readline()==('--'+boundary+'\\r\\n').encode()
consumed=len(boundary)+4
while True:
    part=incoming.read(32768)
    if not part: break
    consumed+=len(part)
assert consumed==int(n)
print(json.dumps(dict(http_status=200,code=0,data=dict(file_key="file_test"))))
""")
        data = bytes(range(256)) * 8192
        with patch.dict("os.environ", {"LARK_APP_SECRET": "example"}):
            result = relay.upload(self.binding, "sample.bin", io.BytesIO(data), len(data))
        self.assertEqual(result, dict(sha256=hashlib.sha256(data).hexdigest(),
                                      size_bytes=len(data), file_key="file_test"))

    def test_mismatched_profile_fails_before_process_start(self):
        for bind in (dict(profile="other"), dict(profile="../other"),
                     dict(upload={**self.binding["upload"], "app_id": "different"}),
                     dict(upload={**self.binding["upload"], "token_file": "/other"})):
            with self.subTest(bind=bind), patch.object(relay.subprocess, "Popen") as start:
                with self.assertRaises(LarkError):
                    relay.upload({**self.binding, **bind}, "test.bin", io.BytesIO(b"x"), 1)
                start.assert_not_called()

    def test_error_and_early_exit(self):
        self.helper_code("print(json.dumps(dict(http_status=403,code=99991672,raw='hidden')))")
        with self.assertRaises(LarkError) as result:
            relay.upload(self.binding, "test.bin", io.BytesIO(b"x"*1000000), 1000000)
        self.assertEqual(result.exception.details["platform_code"], 99991672)
        self.assertNotIn("hidden", str(result.exception.details))
        self.helper_code("sys.exit(3)")
        with self.assertRaises(LarkError) as result:
            relay.upload(self.binding, "test.bin", io.BytesIO(b"x"), 1)
        self.assertEqual(result.exception.details["stage"], "upload_auth")

    def test_truncated_source_and_stalled_child(self):
        self.helper_code("import time\ntime.sleep(10)")
        with self.assertRaises(LarkError) as result:
            relay.upload(self.binding, "test.bin", io.BytesIO(b"x"), 2)
        self.assertEqual(result.exception.details["reason"], "length_mismatch")
        with patch.object(relay, "_IO_TIMEOUT", 0.3), self.assertRaises(LarkError) as result:
            relay.upload(self.binding, "test.bin", io.BytesIO(b"x"*1000000), 1000000)
        self.assertEqual(result.exception.details["reason"], "timeout")
