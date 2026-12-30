#!/usr/bin/env python3
"""End-to-end test: the built watcher against a mock Spotify and a mock ActivityWatch server.

Every scenario has its own HOME, ports and processes, so they run at the same time. Nothing here
touches the real Spotify, the real ActivityWatch server or the real config.

    python3 tests/e2e.py bin/aw-watcher-spotify
"""
import base64
import hashlib
import json
import os
import random
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BINARY = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "bin/aw-watcher-spotify")
WINDOWS = sys.platform == "win32"
LIMIT = 30  # seconds any single wait may take
SCOPE = "user-read-currently-playing user-read-recently-played"


# Below the range that systems hand out by themselves, so nothing takes a port between its choice and its use.
PORTS = iter(random.sample(range(20000, 30000), 1000))
PORTS_LOCK = threading.Lock()


def free_port():
    with PORTS_LOCK:
        for port in PORTS:
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    pass
    raise RuntimeError("no free port")


def serve(handler, port):
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def track(name):
    return {
        "is_playing": True, "currently_playing_type": "track", "progress_ms": 1000, "timestamp": 1, "context": None,
        "item": {"type": "track", "id": name, "name": name, "uri": f"spotify:track:{name}", "duration_ms": 1,
                 "artists": [{"id": "a", "name": "Björk", "uri": "spotify:artist:a"}],
                 "album": {"id": "b", "name": "Album", "uri": "spotify:album:b"}},
    }


def when(text):
    """RFC 3339 with up to nine fractional digits, which `fromisoformat` can't read."""
    head, _, tail = text.replace("Z", "").replace("+00:00", "").partition(".")
    return datetime.fromisoformat(head).replace(tzinfo=timezone.utc).timestamp() + float(f"0.{tail or 0}")


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def heard(name, ended_ago, seconds):
    return {"track": {**track(name)["item"], "duration_ms": seconds * 1000}, "played_at": ago(ended_ago), "context": None}


class Mock:
    """Spotify's two services and ActivityWatch, with their state."""

    def __init__(self):
        self.lock = threading.Lock()
        self.now = track("One")        # what plays; None answers 204
        self.failures = []             # (status, headers, body) to answer polls with first
        self.challenge = None
        self.refresh_token = None      # the only one that is valid
        self.access_token = None
        self.issued = []               # every secret handed out
        self.grants = []
        self.polls = []
        self.problems = []
        self.history = []              # recently played, newest first
        self.events = []               # what the bucket holds besides heartbeats
        self.inserted = []             # one list per insert request
        self.aw_key = None             # the API key ActivityWatch asks for
        self.scope = SCOPE
        self.buckets = {}
        self.beats = []
        self.api_port, self.aw_port = free_port(), free_port()
        self.api = serve(self.handler(self.spotify), self.api_port)
        self.aw = serve(self.handler(self.activitywatch), self.aw_port)

    def handler(mock, answer):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                with mock.lock:
                    status, headers, reply = answer(self.command, self.path, self.headers, body)
                data = b"" if reply is None else json.dumps(reply).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if status not in (204, 304):
                    self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if status not in (204, 304):
                    self.wfile.write(data)

            do_GET = do_POST = do

            def log_message(self, *_):
                pass

        return Handler

    def issue(self):
        self.access_token = f"SECRET-access-{len(self.issued)}"
        self.refresh_token = f"SECRET-refresh-{len(self.issued)}"
        self.issued += [self.access_token, self.refresh_token]
        return 200, {}, {"access_token": self.access_token, "refresh_token": self.refresh_token, "token_type": "Bearer",
                         "expires_in": 3600, "scope": self.scope}

    def spotify(self, method, path, headers, body):
        url = urllib.parse.urlparse(path)
        if (method, url.path) == ("POST", "/api/token"):
            form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
            self.grants.append(form.get("grant_type"))
            if headers.get("Authorization") or "client_secret" in form:
                self.problems.append("PKCE request carried a secret")
            if form.get("client_id") != "testclient":
                self.problems.append(f"token request client_id: {form}")
            if form.get("grant_type") == "authorization_code":
                digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != self.challenge or form["code"] != "the code+/=":
                    return 400, {}, {"error": "invalid_grant", "error_description": "bad code or verifier"}
                return self.issue()
            if form.get("refresh_token") == self.refresh_token:
                return self.issue()
            return 400, {}, {"error": "invalid_grant", "error_description": "Refresh token revoked"}
        if (method, url.path) == ("GET", "/v1/me/player/currently-playing"):
            self.polls.append(time.monotonic())
            if headers.get("Authorization") != f"Bearer {self.access_token}":
                return 401, {}, {"error": {"status": 401, "message": "The access token expired"}}
            if self.failures:
                return self.failures.pop(0)
            return (204, {}, None) if self.now is None else (200, {}, self.now)
        if (method, url.path) == ("GET", "/v1/me/player/recently-played"):
            if headers.get("Authorization") != f"Bearer {self.access_token}":
                return 401, {}, {"error": {"status": 401, "message": "The access token expired"}}
            return 200, {}, {"items": self.history, "limit": 50, "next": None, "cursors": None}
        self.problems.append(f"unexpected Spotify request: {method} {path}")
        return 404, {}, {}

    def activitywatch(self, method, path, headers, body):
        url = urllib.parse.urlparse(path)
        parts = url.path.strip("/").split("/")
        want = f"Bearer {self.aw_key}" if self.aw_key else None
        if headers.get("Authorization") != want:
            self.problems.append("wrong Authorization sent to ActivityWatch")
            return 401, {}, {}
        if len(parts) == 5 and parts[4] == "events":
            if method == "GET":
                query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                known = sorted(self.events, key=lambda e: when(e["timestamp"]), reverse=True)
                known = [e for e in known if when(e["timestamp"]) < when(query["end"])
                         and ("start" not in query or when(e["timestamp"]) >= when(query["start"]))]
                return 200, {}, known[:int(query.get("limit", len(known)))]
            self.inserted.append(json.loads(body))
            self.events += self.inserted[-1]
            return 200, {}, self.inserted[-1]
        if method == "POST" and parts[:3] == ["api", "0", "buckets"]:
            bucket = urllib.parse.unquote(parts[3])
            if len(parts) == 4:
                known = bucket in self.buckets
                self.buckets[bucket] = json.loads(body)
                return (304 if known else 200), {}, None if known else {}
            if parts[4] == "heartbeat":
                if bucket not in self.buckets:
                    return 404, {}, {"message": "no bucket"}
                event = json.loads(body)
                event["pulsetime"] = float(urllib.parse.parse_qs(url.query)["pulsetime"][0])
                self.beats.append(event)
                return 200, {}, event
        self.problems.append(f"unexpected ActivityWatch request: {method} {path}")
        return 404, {}, {}

    def close(self):
        for server in (self.api, self.aw):
            if server:
                server.shutdown()
                server.server_close()


class Watcher:
    def __init__(self, mock, home, redirect_port):
        self.home = Path(home)
        self.args = [BINARY, "--testing", "--no-browser", "--port", str(mock.aw_port),
                     "--config", str(self.home / "config.toml"),
                     "--spotify-api-url", f"http://127.0.0.1:{mock.api_port}/v1",
                     "--spotify-auth-url", f"http://127.0.0.1:{mock.api_port}"]
        (self.home / "config.toml").write_text(
            f'[aw-watcher-spotify]\nclient_id = "testclient"\npoll_time = 1\nidle_poll_time = 1\nredirect_uri = "http://127.0.0.1:{redirect_port}/cb"\n')
        self.mock, self.redirect_port, self.lines, self.proc = mock, redirect_port, [], None

    def env(self):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        if WINDOWS:
            env |= {"USERPROFILE": env["HOME"], "LOCALAPPDATA": env["HOME"], "SYSTEMROOT": os.environ["SYSTEMROOT"]}
        return env

    def run(self, args=None):
        """Runs the watcher to its end."""
        return subprocess.run(args or self.args, env=self.env(), stderr=subprocess.PIPE, encoding="utf-8", timeout=LIMIT)

    def start(self):
        self.proc = subprocess.Popen(self.args, env=self.env(), stderr=subprocess.PIPE, encoding="utf-8",
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0)
        threading.Thread(target=lambda p: self.lines.extend(iter(p.stderr.readline, "")), args=(self.proc,), daemon=True).start()

    def log(self):
        return "".join(self.lines)

    def wait(self, what, check):
        end = time.monotonic() + LIMIT
        while time.monotonic() < end:
            got = check()
            if got:
                return got
            assert self.proc.poll() is None, f"watcher exited early ({self.proc.returncode}) waiting for {what}:\n{self.log()}"
            time.sleep(0.03)
        raise AssertionError(f"timed out waiting for {what}:\n{self.log()}\nproblems={self.mock.problems}")

    def visit(self, query):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.redirect_port}/cb?{query}", timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def login_link(self, nth=1):
        def find():
            links = [line.strip() for line in list(self.lines) if "/authorize?" in line and line.endswith("\n")]
            return links[nth - 1] if len(links) >= nth else None
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.wait("login link", find)).query)
        return {k: v[0] for k, v in query.items()}

    def login(self, nth=1):
        q = self.login_link(nth)
        self.mock.challenge = q["code_challenge"]
        assert self.visit(urllib.parse.urlencode({"code": "the code+/=", "state": q["state"]})) == 200
        self.wait("login", lambda: self.log().count("Logged in to Spotify") >= nth)
        return q

    def stop(self, sig=signal.SIGTERM):
        # Windows has no signals to send, only console events, and just this one reaches a single process.
        self.proc.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else sig)
        code = self.proc.wait(LIMIT)
        time.sleep(0.1)
        return code

    def token_file(self):
        files = list(self.home.rglob("blood-token-testclient.json"))
        return files[0] if files else None


def aw_dir(home, kind):
    """ActivityWatch's config or log folder."""
    if WINDOWS:
        return home / "activitywatch" / "activitywatch" / {"config": ".", "log": "Logs"}[kind]
    if sys.platform == "darwin":
        return home / "Library" / {"config": "Application Support", "log": "Logs"}[kind] / "activitywatch"
    return home / {"config": ".config/activitywatch", "log": ".cache/activitywatch/log"}[kind]


def titles(mock):
    out = []
    for beat in list(mock.beats):
        if not out or out[-1] != beat["data"]["title"]:
            out.append(beat["data"]["title"])
    return out


def login_and_record(mock, w):
    """Login, heartbeats, refresh after a 401, song changes, stop."""
    w.start()
    q = w.login_link()
    assert q["code_challenge_method"] == "S256" and q["scope"] == SCOPE, q
    assert q["redirect_uri"] == f"http://127.0.0.1:{w.redirect_port}/cb", q
    assert w.visit("code=evil&state=wrong") == 400, "a forged redirect must be refused"
    w.login()
    w.wait("three polls", lambda: len(mock.polls) >= 3)

    token = w.token_file()
    assert token, "no token file"
    assert WINDOWS or stat.S_IMODE(token.stat().st_mode) == 0o600, "token file must be private"
    old_refresh = mock.refresh_token
    with mock.lock:
        mock.access_token = "revoked-early"
    w.wait("refresh", lambda: "refresh_token" in mock.grants)
    w.wait("rotated token on disk", lambda: json.loads(token.read_text(encoding="utf-8"))["refresh_token"] != old_refresh)

    second = w.run()
    assert second.returncode == 1 and "already running" in second.stderr, second.stderr

    mock.now = track("Two")
    w.wait("song Two", lambda: "Playing: Two" in w.log())
    mock.now = None
    w.wait("song Two delivered after it stopped", lambda: "Two" in titles(mock))
    mock.now = track("Three")
    w.wait("song Three", lambda: "Playing: Three" in w.log())
    assert w.stop() == 0, w.log()

    assert titles(mock) == ["One", "Two", "Three"], titles(mock)
    (bucket, meta), = mock.buckets.items()
    assert bucket == f"aw-watcher-spotify_{meta['hostname']}" and meta["type"] == "currently-playing", mock.buckets
    assert mock.beats[0]["data"] == {"title": "One", "uri": "spotify:track:One", "artist": "Björk", "album": "Album"}, mock.beats[0]
    assert all(b["pulsetime"] == 1.5 for b in mock.beats)

    logged = (aw_dir(w.home, "log") / "aw-watcher-spotify" / "aw-watcher-spotify-testing.log").read_text(encoding="utf-8")
    assert "Playing: Two" in logged and "Stopped" in logged and "/authorize?" not in logged, logged
    assert not mock.inserted, "an empty bucket must not be filled from the history"

    # The saved login works without a browser.
    grants = len(mock.grants)
    polls = len(mock.polls)
    w.lines.clear()
    w.start()
    w.wait("polls after a restart", lambda: len(mock.polls) >= polls + 2)
    assert w.stop(signal.SIGINT) == 0
    assert "/authorize?" not in w.log() and len(mock.grants) == grants


def failures_back_off(mock, w):
    """A 500 and garbage are retried; a 429 waits for Retry-After."""
    w.start()
    w.login()
    w.wait("first poll", lambda: mock.polls)
    with mock.lock:
        mock.failures = [(500, {}, {"error": {"status": 500, "message": "oops"}}), (200, {}, ["garbage"]),
                         (429, {"Retry-After": "6"}, {"error": {"status": 429, "message": "slow down"}})]
    w.wait("failures used up", lambda: not mock.failures)
    at = len(mock.polls)
    w.wait("poll after the 429", lambda: len(mock.polls) > at)
    gap = mock.polls[at] - mock.polls[at - 1]
    assert 5.5 <= gap <= 9, f"Retry-After 6 was waited out for {gap:.1f} s"
    w.wait("recovery", lambda: len(mock.polls) > at + 1)
    assert w.log().count("Spotify poll failed") == 3, w.log()
    assert w.stop() == 0


def activitywatch_outage(mock, w):
    """What plays while ActivityWatch is down arrives once it is back."""
    w.start()
    w.login()
    w.wait("connection", lambda: "Connected to ActivityWatch" in w.log())
    mock.aw.shutdown()
    mock.aw.server_close()
    mock.aw = None
    for name in ("Two", "Three"):
        mock.now = track(name)
        w.wait(f"song {name}", lambda: f"Playing: {name}" in w.log())
    w.wait("outage noticed", lambda: "doesn't answer" in w.log())
    mock.buckets.clear()  # and it lost its data
    mock.aw = serve(mock.handler(mock.activitywatch), mock.aw_port)
    mock.now = None
    w.wait("queued songs", lambda: {"Two", "Three"} <= set(titles(mock)))
    assert titles(mock)[-2:] == ["Two", "Three"], titles(mock)
    assert len(mock.buckets) == 1
    assert w.stop() == 0


def revoked_login(mock, w):
    """A revoked login asks for a new one, and a refused one ends the watcher."""
    w.start()
    w.login()
    w.wait("first poll", lambda: mock.polls)
    with mock.lock:
        mock.access_token = mock.refresh_token = "revoked"
    w.login(nth=2)
    done = len(mock.polls)
    w.wait("polls after the new login", lambda: len(mock.polls) >= done + 2)
    with mock.lock:
        mock.access_token = mock.refresh_token = "revoked"
    q = w.login_link(nth=3)
    assert w.token_file() is None, "a dead token must not stay on disk"
    assert w.visit(urllib.parse.urlencode({"error": "access_denied", "state": q["state"]})) == 200
    assert w.proc.wait(LIMIT) == 1
    time.sleep(0.1)
    assert "access_denied" in w.log(), w.log()


def stop_during_login(mock, w):
    """Ctrl-C works while the login waits, and an unusable config explains itself."""
    w.start()
    w.login_link()
    assert w.stop(signal.SIGINT) == 0, w.log()
    assert not mock.polls and not mock.beats

    os.remove(w.home / "config.toml")
    for want in ("Created", "client_id is missing"):
        r = w.run()
        assert r.returncode == 1 and want in r.stderr, r.stderr
    cleartext = w.args[:-3] + ["http://api.spotify.example/v1"] + w.args[-2:]
    (w.home / "config.toml").write_text('[aw-watcher-spotify]\nclient_id = "testclient"\n')
    r = w.run(cleartext)
    assert r.returncode == 1 and "must be https" in r.stderr, r.stderr


def missed_plays(mock, w):
    """What played while the watcher was off is filled in once, with the server's API key."""
    mock.aw_key = "SECRET-aw-key"
    mock.issued.append(mock.aw_key)
    server = aw_dir(w.home, "config") / "aw-server-rust"
    server.mkdir(parents=True)
    (server / "config-testing.toml").write_text(f'[auth]\napi_key = "{mock.aw_key}"\n')
    mock.now = None
    # Recording stopped 1000 s ago, halfway through Known.
    known = {"timestamp": ago(1100), "duration": 100.0, "data": {"title": "Known", "uri": "spotify:track:Known", "artist": "Björk", "album": "Album"}}
    mock.events = [known]
    mock.history = [heard("Skipped", 480, 200), heard("Whole", 500, 200), heard("Known", 900, 200), heard("Old", 1100, 200)]
    w.start()
    w.login()
    w.wait("backfill", lambda: "Added 3 missed plays" in w.log())
    got = [(e["data"]["title"], round(e["duration"])) for e in mock.inserted[0]]
    assert got == [("Known", 100), ("Whole", 200), ("Skipped", 20)], got
    assert w.stop() == 0
    # A login from before this feature lacks a scope, so the next start asks again. It adds nothing twice.
    token = w.token_file()
    token.write_text(json.dumps({**json.loads(token.read_text(encoding="utf-8")), "scope": "user-read-currently-playing"}))
    w.lines.clear()
    polls = len(mock.polls)
    w.args += ["--sync", "2h"]
    w.start()
    w.login()
    w.wait("Old, which only --sync reaches", lambda: len(mock.inserted) == 2)
    assert [(e["data"]["title"], round(e["duration"])) for e in mock.inserted[1]] == [("Old", 200)], mock.inserted[1]
    w.wait("more polls", lambda: len(mock.polls) >= polls + 3)
    assert w.stop() == 0 and len(mock.inserted) == 2


def idle_slows_down(mock, w):
    """Polls spread out while nothing plays."""
    config = w.home / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("idle_poll_time = 1", "idle_poll_time = 4"))
    mock.now = None
    w.start()
    w.login()
    w.wait("four polls", lambda: len(mock.polls) >= 4)
    gaps = [b - a for a, b in zip(mock.polls, mock.polls[1:])]
    assert gaps[0] < 1.6 and 1.7 < gaps[1] < 2.6 and 3.6 < gaps[2] < 4.8, gaps
    assert w.stop() == 0


def run(scenario):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="aw-spotify-e2e-") as home:
        mock = Mock()
        w = Watcher(mock, home, free_port())
        try:
            scenario(mock, w)
            assert not mock.problems, mock.problems
            files = "".join(f.read_text(encoding="utf-8") for f in w.home.rglob("*.log"))
            leaked = [s for s in mock.issued if s in w.log() + files]
            assert not leaked, f"secrets in the log: {leaked}"
            error = None
        except Exception:
            error = traceback.format_exc(limit=-3, chain=False) + "--- watcher log\n" + w.log()[-3000:]
        finally:
            if w.proc and w.proc.poll() is None:
                w.proc.kill()
                w.proc.wait()
            mock.close()
    print(f"{'FAIL' if error else 'ok  '} {scenario.__name__} ({time.monotonic() - started:.1f} s)", flush=True)
    if error:
        print(error, flush=True)
    return error is None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    scenarios = [login_and_record, failures_back_off, activitywatch_outage, revoked_login, stop_during_login,
                 missed_plays, idle_slows_down]
    with ThreadPoolExecutor(len(scenarios)) as pool:
        sys.exit(0 if all(list(pool.map(run, scenarios))) else 1)
