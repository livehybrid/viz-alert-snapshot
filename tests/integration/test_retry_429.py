"""
L6: a rate-limited channel (HTTP 429) during a real alert, on real Splunk.

One saved search fires `| sendalert render_and_notify` at three destinations:
  limited    a webhook the mock answers 429 twice (Retry-After: 1), then 200
  exhausted  a webhook the mock answers 429 every time
  email      the SMTP sink, never limited: the control that the fan-out goes on

The oracle is the mock receiver's own record (docker/mock/mock_receiver.py: every
request with the status it answered and when it arrived) and the files and indexes
splunkd writes, never the app's report of what it did. Both webhook URLs carry a
secret in their path, which must not reach a log, an index or a job's files.

Tests marked xfail(strict) describe retries the senders do not do yet (see the PR);
they turn the run red once retries exist, so the marker comes off with the fix.

Sorts after test_sendalert_e2e.py (its `ready` fixture saved the email settings and
tokens) and before test_zz_log_hygiene.py, which stops the mock.
"""
from __future__ import annotations

import subprocess
import time
import urllib.parse
import uuid

import pytest

from test_sendalert_e2e import (  # noqa: F401
    MGMT, MOCK_IN_NET, _fire_saved, _mail, _save_config, mock_records, ready, splunk, wait_for,
)
from test_zz_log_hygiene import _hits, _wait_count

pytestmark = pytest.mark.skipif(not MGMT, reason="SPLUNK_MGMT_URL not set, live tier skipped")

NO_RETRY_YET = pytest.mark.xfail(strict=True, reason="the senders do not retry a 429 yet")
SPLUNK_C = "viz_alert_snapshot_splunk"
LOG_DIR = "/opt/splunk/var/log/splunk"
DIRS = [LOG_DIR, "/opt/splunk/var/run/splunk/dispatch"]
_RUN = uuid.uuid4().hex
SECRETS = {"LIMITED_SECRET": "LIMITEDSECRET" + _RUN[:20], "EXHAUSTED_SECRET": "EXHAUSTEDSECRET" + _RUN[12:]}
# What the app may log instead of the address: spelt out here, not imported from the app.
REDACTED_PREFIX = f"http://{MOCK_IN_NET}:8080/...#"


def _grep_count(needle, path):
    p = subprocess.run(["docker", "exec", "-u", "root", SPLUNK_C, "grep", "-r", "-F", "-l", "--", needle, path],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode in (0, 1), f"grep failed under {path}: {p.stderr[:300]}"
    return len([ln for ln in p.stdout.splitlines() if ln.strip()])


@pytest.fixture(scope="module")
def fired(ready):
    tag = uuid.uuid4().hex[:10]
    paths = {
        "limited": f"/hook/r429/2/1/{tag}/{SECRETS['LIMITED_SECRET']}",
        "exhausted": f"/hook/r429/always/1/{tag}/{SECRETS['EXHAUSTED_SECRET']}",
    }
    addr = f"retry-{tag}@example.test"
    name = f"VAS retry 429 {tag}"
    _save_config(name, [
        {"type": "webhook", "url": f"http://{MOCK_IN_NET}:8080{paths['limited']}"},
        {"type": "webhook", "url": f"http://{MOCK_IN_NET}:8080{paths['exhausted']}"},
        {"type": "email", "to": addr},
    ])
    try:
        job = _fire_saved(name, 'sendalert render_and_notify param.subject="retry 429" param.message="retry"')
        # The email is sent after both webhooks, so once it is in, the webhooks are done;
        # the settle time catches a late or doubled request.
        wait_for(lambda rs: [r for r in rs if r["channel"] == "smtp" and any(addr in x for x in r["rcpts"])], 1,
                 settle=10)
    finally:
        splunk("DELETE", f"/servicesNS/admin/search/saved/searches/{urllib.parse.quote(name, safe='')}")
    recs = mock_records()
    return {
        "job": job,
        "limited": [r for r in recs if r.get("path") == paths["limited"]],
        "exhausted": [r for r in recs if r.get("path") == paths["exhausted"]],
        "mails": _mail(addr),
    }


def _statuses(recs):
    return [r.get("status") for r in recs]


def _gaps(recs):
    ts = [r["ts"] for r in recs]
    return [round(b - a, 2) for a, b in zip(ts, ts[1:])]


def test_the_alert_ran_to_the_end(fired):
    assert int(fired["job"].get("resultCount", 0)) == 5, fired["job"].get("resultCount")
    # Positive control for everything below: both limited webhooks were really called and refused.
    assert fired["limited"] and _statuses(fired["limited"])[0] == 429, _statuses(fired["limited"])
    assert fired["exhausted"] and set(_statuses(fired["exhausted"])) == {429}, _statuses(fired["exhausted"])


def test_other_channels_are_delivered_once(fired):
    assert len(fired["mails"]) == 1, f"{len(fired['mails'])} emails"
    assert _statuses(fired["limited"]).count(200) <= 1, "the limited webhook was delivered twice"


def test_an_always_limited_webhook_gives_up_after_bounded_attempts(fired):
    recs = fired["exhausted"]
    assert 1 <= len(recs) <= 3, f"{len(recs)} attempts: {_statuses(recs)}"
    assert not _gaps(recs) or sum(_gaps(recs)) < 15, _gaps(recs)


@NO_RETRY_YET
def test_a_rate_limited_webhook_is_retried_and_delivered(fired):
    assert _statuses(fired["limited"]) == [429, 429, 200], _statuses(fired["limited"])


@NO_RETRY_YET
def test_retries_wait_at_least_the_retry_after(fired):
    gaps = _gaps(fired["limited"])
    assert len(gaps) == 2 and all(g >= 0.9 for g in gaps), gaps


def test_the_rate_limit_is_logged_by_host_only(fired):
    # Positive control for the secret checks: the failure line for the exhausted webhook is in the
    # app log, names the redacted address and the 429.
    deadline = time.time() + 60
    while time.time() < deadline and _grep_count("429", f"{LOG_DIR}/viz_alert_snapshot.log") == 0:
        time.sleep(3)
    assert _grep_count(f"-> webhook [{REDACTED_PREFIX}", LOG_DIR) > 0
    assert _grep_count("429", f"{LOG_DIR}/viz_alert_snapshot.log") > 0, "no 429 in the app log"


@pytest.mark.parametrize("label", sorted(SECRETS))
def test_webhook_secret_is_in_no_file(fired, label):
    assert _grep_count(f"-> webhook [{REDACTED_PREFIX}", LOG_DIR) > 0, "positive control"
    for d in DIRS:
        assert _grep_count(SECRETS[label], d) == 0, f"{label} is in a file under {d}"


def test_webhook_secret_is_in_no_index(fired):
    seen = _wait_count('index=_internal source=*viz_alert_snapshot.log "-> webhook" "429"')
    assert seen > 0, "positive control: the 429 failure line never reached _internal"
    hits = _hits("index=_internal OR index=_audit OR index=*", SECRETS)
    assert not hits, f"in an index: {hits}"
