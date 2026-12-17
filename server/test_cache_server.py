"""Loopback checks for the reader's actual cache API. No provider calls."""
import hashlib
import http.client
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import cache_server as server


class CacheApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = patch.multiple(server, ROOT=tmp.name, TOKEN="a+b&=?% #", BATCH=16)
        settings.start()
        self.addCleanup(settings.stop)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_port

    def request(self, path, token=None, method="GET"):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            auth = quote(server.TOKEN if token is None else token, safe="")
            client.request(method, f"/api/cache/{path}&token={auth}")
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    def test_sha_checked_before_disk_access(self):
        for path in ("status", "download"):
            for sha in ("z" * 64, "a" * 63, "", "0" * 63 + "%2F"):
                self.assertEqual(self.request(f"{path}?sha={sha}")[0], 400)

    def test_resume_on_reader_poll(self):
        self.check_resume("translating", "Контроль", "ready")

    def test_unusable_record_does_not_mark_resumed_book_complete(self):
        self.check_resume("queued", "я " * 1366, "error")

    def check_resume(self, initial, reply, expected):
        book = (Path(__file__).parents[1] / "test/epubs/font-prewarm-benchmark.epub").read_bytes()
        sha = hashlib.sha256(book).hexdigest()
        folder = Path(server.ROOT) / sha
        folder.mkdir()
        epub = folder / "book.epub"
        epub.write_bytes(book)
        records = server.gen.extract(epub)
        missing = (1, len(records) - 1)
        results = {str(server.gen.fnv1a(r["sentence"])): {"translation": "Перевод"}
                   for i, r in enumerate(records) if i not in missing}
        (folder / "results.json").write_text(json.dumps(results))
        (folder / "state.json").write_text(json.dumps({"state": initial}))
        requests = []

        def provider(cmd, **kwargs):
            prompt = Path(cmd[cmd.index("--query-file") + 1]).read_text()
            batch = json.loads(prompt.split("Source:\n")[1])["sentences"]
            requests.append(batch)
            lines = [json.dumps({"id": item["id"], "key": item["key"], "translation": reply})
                     for item in batch]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(lines))

        with patch.object(server.gen.subprocess, "run", provider):
            for _ in range(50):
                status, body = self.request("status?sha=" + sha)
                self.assertEqual(status, 200)
                state = json.loads(body)
                if state["state"] in ("ready", "error"):
                    break
                time.sleep(0.01)
            self.assertEqual(state["state"], expected)
        self.assertEqual(len(requests), 1)
        self.assertEqual([item["text"] for item in requests[0]], [records[i]["sentence"] for i in missing])
        self.assertEqual(requests[0][-1]["next"], "")
        saved = json.loads((folder / "results.json").read_text())
        for i in missing:
            key = server.gen.fnv1a(records[i]["sentence"])
            self.assertEqual(saved[str(key)]["key"], f"{i % server.BATCH:02d}-{key & 0xffff:04x}")
        status, package = self.request("download?sha=" + sha)
        self.assertEqual(status, 200)
        self.assertEqual(state["done"], len(records) if expected == "ready" else len(results))
        self.assertEqual(package[12], int(expected == "ready"))
        self.assertEqual(hashlib.sha256(package).hexdigest(), state["aic_sha256"])
        self.assertEqual(package[:8], b"CPAICPK1")

    def test_encoded_token(self):
        path = "status?sha=" + "a" * 64
        self.assertEqual(self.request(path, "wrong")[0], 401)
        status, body = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["state"], "missing")
        self.assertFalse(any(Path(server.ROOT).iterdir()))
        self.assertEqual(self.request("job?x=1", "wrong", "POST")[0], 401)
        self.assertEqual(self.request("job?x=1", method="POST")[0], 413)
