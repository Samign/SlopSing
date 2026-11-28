#!/usr/bin/env python3
"""Vocal Quest local server: serves the app, lists music/, and lets the page import and prepare songs.

    python tools/server.py                 # http://localhost:8000
    python tools/server.py --port 8080
    python tools/server.py --prepare-cmd "docker compose run --rm prepare"   # run preparation in Docker

Endpoints used by js/import.js:
    GET  /music/                 JSON list of files (same shape as nginx autoindex json)
    PUT  /api/upload?name=FILE   body = file contents; saved to music/FILE
    POST /api/prepare            {"song": "Artist - Title", "force": false}  -> {"job": id}
    GET  /api/jobs/<id>          {"state": "queued|running|done|failed", "log": [...]}
    GET  /api/status             what is installed / configured
It only listens on this computer (127.0.0.1) unless you pass --host.
"""
import argparse
import importlib.util
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "docs"          # the app's web root
MUSIC = ROOT / "music"       # served at /music/
ALLOWED = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac", ".txt", ".lrc", ".mid", ".midi"}
MAX_UPLOAD = 400 * 1024 * 1024
JOBS, QUEUE, LOCK = {}, queue.Queue(), threading.Lock()
ARGS = None


def safe_name(name):
    name = Path(urllib.parse.unquote(name)).name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    if not name or name.startswith(".") or Path(name).suffix.lower() not in ALLOWED:
        return None
    return name


def worker():
    while True:
        jid = QUEUE.get()
        job = JOBS[jid]
        job["state"] = "running"
        base = shlex.split(ARGS.prepare_cmd) if ARGS.prepare_cmd else [sys.executable, "-u", str(ROOT / "tools" / "prepare.py")]
        cmd = base + ["--song", job["song"]] + (["--force"] if job["force"] else []) + (
            ["--redo-notes"] if job["redo_notes"] else [])
        try:
            p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 env={**os.environ, "PYTHONUNBUFFERED": "1"})
            for line in p.stdout:
                with LOCK:
                    job["log"].append(line.rstrip())
                    del job["log"][:-200]
            job["state"] = "done" if p.wait() == 0 else "failed"
        except Exception as e:
            job["log"].append(f"Could not start preparation: {e}")
            job["state"] = "failed"


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(WEB), **k)

    def translate_path(self, path):
        u = urllib.parse.urlparse(path).path
        if u.startswith("/music/"):
            rel = Path(urllib.parse.unquote(u[len("/music/"):]))
            if ".." in rel.parts or any(x.startswith(".") for x in rel.parts):
                return str(MUSIC / "__forbidden__")
            return str(MUSIC / rel)
        return super().translate_path(path)

    def log_message(self, fmt, *a):
        if not self.path.startswith("/api/jobs"):
            super().log_message(fmt, *a)

    def send_json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/music/":
            MUSIC.mkdir(exist_ok=True)
            items = [{"name": p.name, "type": "directory" if p.is_dir() else "file",
                      "size": p.stat().st_size if p.is_file() else 0}
                     for p in sorted(MUSIC.iterdir()) if not p.name.startswith(".")]
            return self.send_json(items)
        if u.path == "/api/status":
            return self.send_json({
                "server": True,
                "usdb": bool(os.environ.get("USDB_USER") and os.environ.get("USDB_PASS")),
                "docker": bool(ARGS.prepare_cmd),
                "installed": ARGS.prepare_cmd != "" or all(importlib.util.find_spec(m) for m in ("audio_separator", "swift_f0", "librosa")),
            })
        m = re.fullmatch(r"/api/jobs/(\d+)", u.path)
        if m:
            job = JOBS.get(int(m.group(1)))
            if not job:
                return self.send_json({"error": "no such job"}, 404)
            with LOCK:
                return self.send_json({k: job[k] for k in ("state", "song", "log")})
        return super().do_GET()

    def do_PUT(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/api/upload":
            return self.send_json({"error": "not found"}, 404)
        q = urllib.parse.parse_qs(u.query)
        name = safe_name(q.get("name", [""])[0])
        if not name:
            return self.send_json({"error": "Unsupported file name or type."}, 400)
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > MAX_UPLOAD:
            return self.send_json({"error": "File is empty or too large."}, 413)
        MUSIC.mkdir(exist_ok=True)
        target = MUSIC / name
        if target.exists() and q.get("overwrite", ["0"])[0] != "1":
            return self.send_json({"error": f"{name} already exists.", "exists": True}, 409)
        tmp = MUSIC / f".upload-{os.getpid()}-{threading.get_ident()}"
        left = size
        with open(tmp, "wb") as fh:
            while left:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        if left:
            tmp.unlink(missing_ok=True)
            return self.send_json({"error": "Upload was cut off."}, 400)
        os.replace(tmp, target)
        self.send_json({"ok": True, "name": name})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/api/prepare":
            return self.send_json({"error": "not found"}, 404)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")) or 0) or b"{}")
        except ValueError:
            return self.send_json({"error": "bad request"}, 400)
        song = str(body.get("song", ""))
        if not song or "/" in song or "\\" in song or not any((MUSIC / (song + e)).exists()
                                                              for e in (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac")):
            return self.send_json({"error": "Song not found in music/."}, 404)
        with LOCK:
            jid = max(JOBS, default=0) + 1
            JOBS[jid] = {"state": "queued", "song": song, "force": bool(body.get("force")),
                         "redo_notes": bool(body.get("redo_notes")), "log": []}
        QUEUE.put(jid)
        self.send_json({"job": jid})


def main():
    global ARGS
    ap = argparse.ArgumentParser(description="Vocal Quest local server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--prepare-cmd", default="", help='e.g. "docker compose run --rm prepare"')
    ARGS = ap.parse_args()
    threading.Thread(target=worker, daemon=True).start()
    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    print(f"Vocal Quest running at http://localhost:{ARGS.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
