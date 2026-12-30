"""HTTP 429 and retry handling of the channel senders, against a real local socket.

A scripted server answers each request with the next response in its list (status,
headers, body) and records when each request arrived. The oracle is that record:
how many requests came, how far apart, and what the sender finally reported. The
code under test is never asked how often it retried or how long it waited.

What a sender must do when a channel rate-limits it (Telegram and Slack answer 429,
Slack with a Retry-After header, Telegram with parameters.retry_after in the body):
  - retry, after at least the wait the upstream asked for;
  - give up cleanly after a bounded number of attempts, or at once when the upstream
    asks for a wait longer than an alert action can afford, and report the failure
    without the secret the URL carries;
  - never retry a request the upstream refused for good (400, 500).

Tests marked xfail(strict) describe the retry behaviour the senders do not have yet
(see the PR): they fail today, and turn the run red once retries exist, so the
marker has to come off with the fix.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from senders import _http, webhook

NO_RETRY_YET = pytest.mark.xfail(strict=True, reason="the senders do not retry a 429 or 503 yet")
SECRET = "RETRYPATHSECRET7f3a91c2d4e5b6"


class Scripted(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    script: list = []
    seen: list = []
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        with self.lock:
            self.seen.append(time.monotonic())
            status, headers, body = self.script.pop(0) if self.script else (200, {}, {"ok": True})
        raw = json.dumps(body).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def server():
    Scripted.script, Scripted.seen = [], []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Scripted)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield Scripted, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


LIMITED = (429, {"Retry-After": "0"}, {"ok": False, "error": "ratelimited"})
OK = (200, {}, {"ok": True})


def _gaps(seen):
    return [b - a for a, b in zip(seen, seen[1:])]


# ---------------------------------------------------------------- gives up cleanly (holds today)

def test_always_limited_gives_up_after_a_bounded_number_of_attempts(server):
    srv, base = server
    srv.script = [LIMITED] * 20
    t0 = time.monotonic()
    with pytest.raises(urllib.error.HTTPError) as exc:
        _http.post_json(base + "/hook", {"a": 1})
    assert exc.value.code == 429
    assert 1 <= len(srv.seen) <= 3, f"{len(srv.seen)} attempts"
    assert time.monotonic() - t0 < 15, "an alert action cannot wait this long"


def test_a_retry_after_longer_than_an_alert_can_wait_is_not_waited(server):
    srv, base = server
    srv.script = [(429, {"Retry-After": "120"}, {"ok": False})] + [OK] * 3
    t0 = time.monotonic()
    with pytest.raises(urllib.error.HTTPError) as exc:
        _http.post_json(base + "/hook", {"a": 1})
    assert exc.value.code == 429
    assert len(srv.seen) == 1 and time.monotonic() - t0 < 5


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_a_final_refusal_is_not_retried(server, status):
    srv, base = server
    srv.script = [(status, {}, {"ok": False})] + [OK] * 3
    with pytest.raises(urllib.error.HTTPError) as exc:
        _http.post_json(base + "/hook", {"a": 1})
    assert exc.value.code == status and len(srv.seen) == 1


def test_a_rate_limited_webhook_reports_failure_without_its_secret(server):
    srv, base = server
    srv.script = [LIMITED] * 20
    ok, detail = webhook.send({"url": f"{base}/hooks/{SECRET}?token={SECRET}x"}, b"PNG", {"search_name": "s"})
    assert ok is False
    assert "429" in detail, detail  # positive control: the failure is the rate limit
    assert SECRET not in detail and SECRET[:16] not in detail, detail


def test_a_successful_send_is_one_request(server):
    # Control for the counts below: one request when nothing is limited.
    srv, base = server
    assert _http.post_json(base + "/hook", {"a": 1})[0] == 200
    assert len(srv.seen) == 1


# ---------------------------------------------------------------- retries (do not exist yet)

@NO_RETRY_YET
def test_429_is_retried_until_it_succeeds(server):
    srv, base = server
    srv.script = [LIMITED, LIMITED, OK]
    status, _ = _http.post_json(base + "/hook", {"a": 1})
    assert status == 200 and len(srv.seen) == 3


@NO_RETRY_YET
def test_retry_after_header_is_waited(server):
    srv, base = server
    srv.script = [(429, {"Retry-After": "1"}, {"ok": False}), OK]
    _http.post_json(base + "/hook", {"a": 1})
    assert len(srv.seen) == 2 and _gaps(srv.seen)[0] >= 0.9, _gaps(srv.seen)


@NO_RETRY_YET
def test_telegram_retry_after_in_the_body_is_waited(server):
    srv, base = server
    srv.script = [(429, {}, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 1",
                             "parameters": {"retry_after": 1}}), OK]
    _http.post_multipart(base + "/botX/sendPhoto", fields={"chat_id": "1"}, files={"photo": ("v.png", b"P", "image/png")})
    assert len(srv.seen) == 2 and _gaps(srv.seen)[0] >= 0.9, _gaps(srv.seen)


@NO_RETRY_YET
def test_503_is_retried(server):
    srv, base = server
    srv.script = [(503, {"Retry-After": "0"}, {"ok": False}), OK]
    assert _http.post_json(base + "/hook", {"a": 1})[0] == 200 and len(srv.seen) == 2


@NO_RETRY_YET
def test_without_retry_after_the_sender_still_backs_off(server):
    srv, base = server
    srv.script = [(429, {}, {"ok": False}), OK]
    _http.post_json(base + "/hook", {"a": 1})
    assert len(srv.seen) == 2 and _gaps(srv.seen)[0] >= 0.5, _gaps(srv.seen)


@NO_RETRY_YET
def test_a_webhook_limited_twice_is_delivered(server):
    srv, base = server
    srv.script = [LIMITED, LIMITED, OK]
    ok, detail = webhook.send({"url": f"{base}/hooks/{SECRET}"}, b"PNG", {"search_name": "s"})
    assert ok is True and len(srv.seen) == 3, detail
