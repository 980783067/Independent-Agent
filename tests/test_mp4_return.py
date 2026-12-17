import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from mp4_return import CHUNK, read


class ReturnTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.path = self.root / "outbox" / "测试.mp4"
        self.path.parent.mkdir()
        self.data = b"0000ftyp" + bytes(range(256))*900
        self.path.write_bytes(self.data)
        self.sha = hashlib.sha256(self.data).hexdigest()

    def start(self, **kw):
        return read(self.root, "return_mp4", {"filename": self.path.name, **kw})

    def part(self, first, offset):
        m = first["structuredContent"]
        return read(self.root, "read_mp4_chunk", dict(filename=self.path.name, offset=offset,
                    revision=m["revision"], sha256=self.sha))

    def test_roundtrip(self):
        first = self.start(sha256=self.sha.upper())
        chunks = [first]+[self.part(first, i) for i in range(CHUNK, len(self.data), CHUNK)]
        self.assertEqual(b"".join(base64.b64decode(c["_meta"]["mp4"]) for c in chunks), self.data)
        self.assertEqual(first["structuredContent"]["sha256"], self.sha)

    def test_fail_closed(self):
        for kw in (dict(filename="../测试.mp4"), dict(sha256="0"*64), dict(sha256=None), dict(extra=True)):
            with self.assertRaises(ValueError):
                self.start(**kw)
        first = self.start()
        for offset in (-1, True, 1, CHUNK*3):
            with self.assertRaises(ValueError):
                self.part(first, offset)
        self.path.write_bytes(self.data+b"x")
        with self.assertRaises(ValueError):
            self.part(first, CHUNK)

    def test_links_and_header(self):
        self.path.write_bytes(b"x"*40)
        with self.assertRaises(ValueError):
            self.start()
        other = self.path.rename(self.root / "outside.mp4")
        other.write_bytes(self.data)
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            self.start()

    def test_legacy_binary(self):
        import json
        from mp4_return import compatibility
        args = dict(request_id="test-mp4-return-01", goal="other")
        self.assertIsNone(compatibility(self.root, args))
        args["goal"] = json.dumps(dict(kind="return-mp4", filename=self.path.name))
        result = compatibility(self.root, args)
        resource = result["content"][1]["resource"]
        self.assertEqual(base64.b64decode(resource["blob"]), self.data[:CHUNK])
        self.assertEqual(resource["mimeType"], "application/octet-stream")
