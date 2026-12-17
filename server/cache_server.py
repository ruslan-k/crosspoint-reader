#!/usr/bin/env python3
"""CrossPoint AI Cache Server — translate EPUBs into indexed .aic packages.

Stdlib only. Jobs are resumable on disk. The server publishes a current .aic
snapshot after every batch so a reader can refresh its cache while reading.
"""
import email.parser
import email.policy
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_aic as gen

ROOT = os.environ.get("CP_CACHE_ROOT", "/tmp/crosspoint_cache/server")
PORT = int(os.environ.get("CP_CACHE_PORT", "8791"))
BATCH = int(os.environ.get("CP_CACHE_BATCH", "16"))
TOKEN = os.environ.get("CP_CACHE_TOKEN", "")
active = set()
lock = threading.Lock()


def job_paths(sha):
    d = os.path.join(ROOT, sha)
    return d, os.path.join(d, "book.epub"), os.path.join(d, "results.json"), \
        os.path.join(d, "cache.aic"), os.path.join(d, "state.json")


def load_state(sha):
    state_file = job_paths(sha)[-1]
    if os.path.exists(state_file):
        with open(state_file) as f:
            return json.load(f)
    return {"state": "missing", "done": 0, "total": 0, "bytes": 0, "aic_sha256": ""}


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def save_state(sha, state):
    save_json(job_paths(sha)[-1], state)


def snapshot(sha, records, results, final=False):
    """Publish an atomically replaced .aic with current translations."""
    _, epub, _, aic, _ = job_paths(sha)
    tmp = aic + ".part"
    info = gen.pack(epub, records, results, tmp, complete=final)
    os.replace(tmp, aic)
    with open(aic, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    state = "translating"
    if final:
        state = "ready" if info["complete"] else "error"
    save_state(sha, {"state": state, "done": info["records"], "total": len(records),
                     "bytes": info["bytes"], "aic_sha256": digest})
    print(f"[{sha[:8]}] {state} {info['records']}/{len(records)}", flush=True)


def quality_repair(sha, records, results, ctx):
    """Re-translate flagged sentences and update results in place."""
    bad = [(i, r) for i, r in enumerate(records)
           if gen.quality_issues(r["sentence"],
                                 results.get(str(gen.fnv1a(r["sentence"])), {}).get("translation", ""))]
    if not bad:
        return 0, 0
    fixed = 0
    for start in range(0, len(bad), BATCH):
        chunk = bad[start:start + BATCH]
        resp = {}
        for attempt in range(3):
            try:
                resp = gen.translate_batch(chunk, ctx, records, BATCH)
                break
            except Exception as exc:
                print(f"[{sha[:8]}] repair batch {start} attempt {attempt}: {exc}", flush=True)
                time.sleep(3)
        for local, (_, rec) in enumerate(chunk):
            obj = resp.get(local)
            if not obj or gen.quality_issues(rec["sentence"], obj.get("translation", "")):
                continue
            results[str(gen.fnv1a(rec["sentence"]))] = obj
            fixed += 1
    return len(bad), fixed


def worker(sha):
    _, epub, results_file, _, _ = job_paths(sha)
    try:
        results = {}
        if os.path.exists(results_file):
            with open(results_file, encoding="utf-8") as f:
                results = json.load(f)
        records = gen.extract(epub)
        ctx = gen.book_context(epub, records)
        todo = [(i, r) for i, r in enumerate(records) if str(gen.fnv1a(r["sentence"])) not in results]
        # A checkpoint can be newer than the last published package.
        if results and todo:
            snapshot(sha, records, results)
        elif not results:
            save_state(sha, {"state": "translating", "done": 0, "total": len(records),
                             "bytes": 0, "aic_sha256": ""})
        for start in range(0, len(todo), BATCH):
            chunk = todo[start:start + BATCH]
            resp = {}
            for attempt in range(3):
                try:
                    resp = gen.translate_batch(chunk, ctx, records, BATCH)
                    break
                except Exception as exc:
                    print(f"[{sha[:8]}] batch {start} attempt {attempt}: {exc}", flush=True)
                    time.sleep(3)
            for i, (_, rec) in enumerate(chunk):
                obj = resp.get(i)
                if obj and obj.get("translation"):
                    results[str(gen.fnv1a(rec["sentence"]))] = obj
            save_json(results_file, results)
            snapshot(sha, records, results)
        bad, fixed = quality_repair(sha, records, results, ctx)
        if bad:
            save_json(results_file, results)
            print(f"[{sha[:8]}] quality check: {bad} flagged, {fixed} fixed", flush=True)
        snapshot(sha, records, results, final=True)
    except Exception as exc:
        print(f"[{sha[:8]}] FAILED: {exc}", flush=True)
        save_state(sha, {"state": "error", "done": 0, "total": 0, "bytes": 0,
                         "aic_sha256": "", "error": str(exc)[:200]})
    finally:
        with lock:
            active.discard(sha)


def get_job(sha, upload=None):
    # The reader polls before uploading. Resume stale jobs only when requested.
    with lock:
        state = load_state(sha)
        if sha in active or state["state"] == "ready":
            return 200, state
        d, epub, _, _, _ = job_paths(sha)
        if state["state"] in ("queued", "translating") and not os.path.isfile(epub):
            state["state"] = "missing"
        if state["state"] in ("missing", "error"):
            if upload is None:
                return 200, state
            os.makedirs(d, exist_ok=True)
            with open(epub, "wb") as f:
                f.write(upload)
            state = {"state": "queued", "done": 0, "total": 0, "bytes": 0, "aic_sha256": ""}
            save_state(sha, state)
        threading.Thread(target=worker, args=(sha,), daemon=True).start()
        active.add(sha)
        return 202 if upload is not None else 200, state


def multipart_fields(body, content_type):
    """Minimal multipart/form-data parser (stdlib email)."""
    header = "Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n"
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header.encode() + body)
    out = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True)
        if name and data is not None:
            out[name] = (part.get_filename(), data)
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "CrossPointAICache/1"

    def log_message(self, fmt, *args):
        msg = fmt % args
        msg = re.sub(r"\?\S+", "?<redacted>", msg)
        print("[http] " + msg, flush=True)

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = dict(parse_qsl(query, keep_blank_values=True))
        if TOKEN and (path.startswith("/api/cache/") or path in ("/status", "/download")) \
                and params.get("token", "") != TOKEN:
            return self.reply(401, {"error": "unauthorized"})
        if path == "/health":
            return self.reply(200, {"ok": True, "version": 1})
        if path not in ("/api/cache/status", "/status", "/api/cache/download", "/download"):
            return self.reply(404, {"error": "not found"})
        sha = params.get("sha", "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            return self.reply(400, {"error": "bad sha"})
        if path in ("/api/cache/status", "/status"):
            return self.reply(*get_job(sha))
        aic = job_paths(sha)[3]
        if not os.path.exists(aic):
            return self.reply(404, {"error": "no package"})
        with open(aic, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Aic-Sha256", hashlib.sha256(data).hexdigest())
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path not in ("/api/cache/job", "/job"):
            return self.reply(404, {"error": "not found"})
        params = dict(parse_qsl(query, keep_blank_values=True))
        if TOKEN and params.get("token", "") != TOKEN:
            return self.reply(401, {"error": "unauthorized"})
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 64 * 1024 * 1024:
            return self.reply(413, {"error": "bad size"})
        body = self.rfile.read(length)
        fields = multipart_fields(body, self.headers.get("Content-Type", ""))
        epub_part = fields.get("file")
        sha = fields.get("sha", (None, b""))[1].decode("ascii", "replace").strip().lower()
        if not epub_part or not re.fullmatch(r"[0-9a-f]{64}", sha):
            return self.reply(400, {"error": "need file and sha"})
        data = epub_part[1]
        digest = hashlib.sha256(data).hexdigest()
        if digest != sha:
            return self.reply(400, {"error": "sha mismatch", "actual": digest})
        code, state = get_job(sha, data)
        self.reply(code, {"job_id": sha, "state": state["state"]})


if __name__ == "__main__":
    os.makedirs(ROOT, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"CrossPoint AI Cache Server on 0.0.0.0:{PORT}, jobs in {ROOT}", flush=True)
    server.serve_forever()
