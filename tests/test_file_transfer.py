import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request

from file_transfer import FileRedirects, checked_url, transfer_file
from task_plans import PlanError, validate


class FileTransferTests(unittest.TestCase):
    def test_file_reference_and_redirect_have_same_host_scope(self):
        url = "https://files.oaiusercontent.com/file-test?token=test"
        plan = {"kind": "upload-file", "file": {"file_id": "file-test", "download_url": url, "file_name": "source.zip"}}
        self.assertEqual(validate(plan), plan)
        signed = "https://oaisdmntprcentralus.blob.core.windows.net/container/fixture.zip?sp=r&sig=test"
        self.assertEqual(checked_url(signed), signed)
        with self.assertRaises(ValueError):
            checked_url(signed.replace("sp=r", "sp=w"))
        for target in (
            "http://files.oaiusercontent.com/file", "https://files.oaiusercontent.com.evil.test/file",
            "https://files.oaiusercontent.com@localhost/file", "https://files.oaiusercontent.com:8080/file",
            "https://127.0.0.1/private", "file:///etc/hosts",
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                checked_url(target)
            with self.subTest(redirect=target), self.assertRaises(ValueError):
                FileRedirects().redirect_request(Request(url), None, 302, "", {}, target)

    def test_binary_is_published_only_when_the_checks_pass(self):
        content = b"ZIP fixture\x00\xff\x80\r\n"
        encoded = base64.b64encode(content).decode()
        sha256 = hashlib.sha256(content).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox = root / "inbox"
            inbox.mkdir()
            (root / "tmp").mkdir()
            plan = {"kind": "upload-file", "filename": "fixture.zip", "size": len(content), "data_base64": encoded}
            destination = inbox / "fixture.zip"
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                transfer_file(root, validate({**plan, "sha256": "f" * 64}), inbox, os.link)
            self.assertFalse(destination.exists())
            result = transfer_file(root, validate({**plan, "sha256": sha256}), inbox, os.link)
            self.assertEqual(destination.read_bytes(), content)
            self.assertEqual(result["sha256"], sha256)
            with self.assertRaisesRegex(ValueError, "同名文件"):
                transfer_file(root, validate(plan), inbox, os.link)
            self.assertEqual(destination.read_bytes(), content)

    def test_ambiguous_sources_paths_and_invalid_base64_are_rejected(self):
        valid = {"kind": "upload-file", "filename": "fixture.zip", "data_base64": "UEs="}
        for plan in (
            {**valid, "url": "https://cdn.openai.com/test.zip"},
            {**valid, "filename": "../fixture.zip"},
            {**valid, "data_base64": "!@#"},
            {**valid, "size": True},
        ):
            with self.subTest(plan=plan), self.assertRaises(PlanError):
                validate(plan)
