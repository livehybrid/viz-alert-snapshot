"""
L10: no channel token the suite handed to the app is in any Splunk log file, in
the internal indexes, in the app's own files or in its KV store, after the
delivery paths have run, including the failure path.

Runs last (the file name sorts after the others): by now test_sendalert_e2e.py
has saved the Telegram and Slack tokens, delivered through both channels and
fired the actions as users with and without run_visual_alert. This file then
fails both channels on purpose (the mock receiver is stopped, so every send
dies on name resolution), because an error path is where a sender is most
likely to log the URL it was calling, and Telegram puts the bot token in it.

Each "nothing found" comes with a positive control through the same route: a
string that must be there, and is. Without one, a search that cannot find
anything at all would pass as well.

A secret is never written into a search string as it stands: splunkd records
every search in audit.log, so the test would plant the very thing it looks
for. The searches build each needle from two halves (see _needle).

Needs the compose containers of docker/docker-compose.yml.
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.parse
import uuid

import pytest

# The same tokens the suite saved through the settings endpoint, and its helpers and `ready` fixture.
from test_sendalert_e2e import (  # noqa: F401
    MGMT, MOCK_IN_NET, NS, SLACK_TOKEN, TELEGRAM_TOKEN, _fire_saved, _save_config, ready, splunk,
)

SPLUNK_C = "viz_alert_snapshot_splunk"
MOCK_C = "viz_alert_snapshot_mock"
LOG_DIR = "/opt/splunk/var/log/splunk"
APP_DIR = "/opt/splunk/etc/apps/viz-alert-snapshot"
# The secret half of each token is what a leak exposes; the bot id alone is not enough to use it.
SECRETS = {
    "TELEGRAM_TOKEN": TELEGRAM_TOKEN,
    "TELEGRAM_SECRET_HALF": TELEGRAM_TOKEN.split(":", 1)[1],
    "SLACK_TOKEN": SLACK_TOKEN,
}

# A webhook URL carries its secret in the path (Slack, Teams, Discord style) or in the query
# (token=... style). Fresh per run; long, with no like() wildcards.
_RUN = uuid.uuid4().hex
WEBHOOK_PATH_SECRET = "PATHSECRET" + _RUN[:20]
WEBHOOK_QUERY_SECRET = "QUERYSECRET" + _RUN[12:]
# A pasted address with a space in its path: http.client.InvalidURL quotes the path, not the address.
WEBHOOK_SPACED_SECRET = "SPACEDSECRET" + _RUN[6:26]
WEBHOOK_SECRETS = {"WEBHOOK_PATH_SECRET": WEBHOOK_PATH_SECRET, "WEBHOOK_QUERY_SECRET": WEBHOOK_QUERY_SECRET,
                   "WEBHOOK_SPACED_SECRET": WEBHOOK_SPACED_SECRET}
WEBHOOK_URL = f"http://{MOCK_IN_NET}:8080/hook/hygiene/{WEBHOOK_PATH_SECRET}?token={WEBHOOK_QUERY_SECRET}"
WEBHOOK_SPACED_URL = f"http://{MOCK_IN_NET}:8080/hook/hygiene/{WEBHOOK_SPACED_SECRET} x/tail"
# What the app may log instead: scheme and host, then "/..." and a short hash. Spelt out here, not
# imported from the app, so the test does not agree with whatever the code does.
WEBHOOK_REDACTED_PREFIX = f"http://{MOCK_IN_NET}:8080/...#"
ALL_SECRETS = {**SECRETS, **WEBHOOK_SECRETS}
DIRS = [LOG_DIR, "/opt/splunk/var/run/splunk/dispatch"]

pytestmark = pytest.mark.skipif(not MGMT, reason="SPLUNK_MGMT_URL not set, live tier skipped")


def _docker(*args, timeout=120):
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _grep_count(needle, path):
    """Number of files under `path` (inside the Splunk container, as root) that contain `needle`."""
    rc, out = _docker("exec", "-u", "root", SPLUNK_C, "grep", "-r", "-F", "-l", "--", needle, path)
    assert rc in (0, 1), f"grep failed under {path}: {out[:300]}"
    return len([line for line in out.splitlines() if line.strip()])


def _needle(text):
    """An eval expression whose value is `text`, without `text` appearing in it."""
    half = len(text) // 2
    return '"{}"."{}"'.format(text[:half].replace('"', '\\"'), text[half:].replace('"', '\\"'))


def _search(spl, timeout=240):
    spl = spl if spl.lstrip().startswith("|") else "search " + spl  # the REST API wants the command
    st, body = splunk("POST", "/services/search/jobs", form={
        "search": spl, "exec_mode": "oneshot", "output_mode": "json", "count": 0,
        "earliest_time": "-3h", "latest_time": "+1h"}, timeout=timeout)
    assert st == 200, f"search -> {st}: {body[:300]}"
    return json.loads(body).get("results", [])


def _hits(base, needles):
    """{label: events} for each needle found in _raw by one search over `base`."""
    cases = ", ".join(f'like(_raw, "%".{_needle(text)}."%"), "{label}"' for label, text in needles.items())
    rows = _search(f"{base} | eval hit=case({cases}) | where isnotnull(hit) | stats count by hit")
    return {r["hit"]: int(r["count"]) for r in rows}


def _count(spl):
    rows = _search(spl + " | stats count")
    return int(rows[0]["count"]) if rows else 0


def _wait_count(spl, minimum=1, timeout=180):
    deadline, got = time.time() + timeout, 0
    while time.time() < deadline:
        got = _count(spl)
        if got >= minimum:
            return got
        time.sleep(5)
    return got


def _testsend(destinations):
    """The REST response a user's browser gets from the Test send button."""
    st, body = splunk("POST", f"{NS}/viz_alert/testsend", body={
        "search_name": "VAS hygiene testsend", "data_strategy": "sample", "viz_type": "splunk.line",
        "width": 400, "height": 240, "destinations": destinations})
    assert st == 200, f"testsend -> {st}: {body[:300]}"
    return body


@pytest.fixture(scope="module")
def webhook_deliveries(ready):
    """Deliver to a secret-carrying webhook URL, successfully, through the alert action and the
    Test send endpoint (the receiver is up). Yields the two REST response bodies and the
    receiver's view, so a positive control can show the delivery really happened."""
    tag = uuid.uuid4().hex[:10]
    name = f"VAS hygiene webhook ok {tag}"
    _save_config(name, [{"type": "webhook", "url": WEBHOOK_URL}])
    try:
        job = _fire_saved(name, 'sendalert render_and_notify param.subject="hygiene" param.message="hygiene"')
        assert int(job.get("resultCount", 0)) == 5, f"saved search returned {job.get('resultCount')} rows"
        deadline = time.time() + 120
        while time.time() < deadline and _grep_count("-> webhook", LOG_DIR) == 0:
            time.sleep(3)
    finally:
        splunk("DELETE", f"/servicesNS/admin/search/saved/searches/{urllib.parse.quote(name, safe='')}")
    return {"rest_ok": _testsend([{"type": "webhook", "url": WEBHOOK_URL}])}


@pytest.fixture(scope="module")
def failed_deliveries(ready, webhook_deliveries):
    """Fire one saved search at Telegram and Slack with the receiver down.

    Yields the marker the search name carries. The receiver is started again
    afterwards, so nothing later in the run is affected."""
    tag = uuid.uuid4().hex[:10]
    name = f"VAS hygiene failing channels {tag}"
    _save_config(name, [
        {"type": "telegram", "chat_id": f"-100{int(tag[:8], 16)}"},
        {"type": "slack", "channel": f"C{tag.upper()}"},
        {"type": "webhook", "url": WEBHOOK_URL},
        {"type": "webhook", "url": WEBHOOK_SPACED_URL},
    ])
    rc, out = _docker("stop", MOCK_C)
    assert rc == 0, out
    try:
        webhook_deliveries["rest_failed"] = _testsend([{"type": "webhook", "url": WEBHOOK_URL}])
        webhook_deliveries["rest_invalid_url"] = _testsend([{"type": "webhook", "url": WEBHOOK_SPACED_URL}])
        job = _fire_saved(name, 'sendalert render_and_notify param.subject="hygiene" param.message="hygiene"')
        assert int(job.get("resultCount", 0)) == 5, f"saved search returned {job.get('resultCount')} rows"
        deadline = time.time() + 120
        while time.time() < deadline and (_grep_count("telegram error", LOG_DIR) == 0
                                          or _grep_count("webhook error", LOG_DIR) == 0):
            time.sleep(3)
    finally:
        _docker("start", MOCK_C)
        splunk("DELETE", f"/servicesNS/admin/search/saved/searches/{urllib.parse.quote(name, safe='')}")
    return tag


def test_secrets_are_long_and_distinct():
    assert len(set(ALL_SECRETS.values())) == len(ALL_SECRETS)
    assert all(len(v) >= 20 for v in ALL_SECRETS.values()), "a short sentinel can match by accident"
    assert not any("%" in v or "_" in v for v in ALL_SECRETS.values()), "like() wildcards in a sentinel"


def test_the_suite_delivered_and_failed_before_this_file(failed_deliveries):
    # Positive controls for the log files: both the success line and the failure line exist.
    assert _grep_count("-> telegram", LOG_DIR) > 0, (
        "no delivery line in the app log. Run the whole tests/integration directory, so "
        "test_sendalert_e2e.py has delivered before this file looks for tokens.")
    assert _grep_count("telegram error", LOG_DIR) > 0, "the failure path did not run (no 'telegram error' line)"
    assert _grep_count("-> slack", LOG_DIR) > 0
    assert _grep_count("-> webhook", LOG_DIR) > 0
    assert _grep_count("webhook error", LOG_DIR) > 0, "the webhook failure path did not run"


@pytest.mark.parametrize("label", sorted(ALL_SECRETS))
def test_secret_is_in_no_log_file(label, failed_deliveries):
    assert _grep_count("-> telegram", LOG_DIR) > 0, "positive control"
    for d in DIRS:
        assert _grep_count(ALL_SECRETS[label], d) == 0, f"{label} is in a file under {d}"


def test_webhook_is_logged_by_host_only_on_success_and_failure(failed_deliveries):
    # Positive controls for the webhook checks above: the delivery lines exist, name the host
    # and carry the redacted label, for the successful send and for the failed one.
    assert _grep_count(f"-> webhook [{WEBHOOK_REDACTED_PREFIX}", LOG_DIR) > 0
    assert _grep_count(f"webhook error: ", LOG_DIR) > 0
    # The failure line goes through the same label (log.error on a failed result).
    seen = _wait_count(f'index=_internal source=*viz_alert_snapshot.log "-> webhook" "{WEBHOOK_REDACTED_PREFIX}" "webhook error"')
    assert seen > 0, "failed webhook delivery line with the redacted label never reached _internal"


def test_invalid_url_error_is_logged_and_returned_without_the_path(failed_deliveries, webhook_deliveries):
    # Positive controls: the InvalidURL failure really happened, in the log and in the REST answer.
    assert _grep_count("webhook error: InvalidURL", LOG_DIR) > 0, "no InvalidURL line in the app log"
    body = webhook_deliveries["rest_invalid_url"]
    assert json.loads(body)["results"][0]["detail"] == "webhook error: InvalidURL", body[:300]
    assert WEBHOOK_SPACED_SECRET not in body and WEBHOOK_SPACED_SECRET[:8 + 4] not in body


def test_webhook_secret_is_in_no_rest_response(failed_deliveries, webhook_deliveries):
    for key, body in (("rest_ok", webhook_deliveries["rest_ok"]), ("rest_failed", webhook_deliveries["rest_failed"])):
        results = json.loads(body)["results"]
        assert len(results) == 1, f"{key}: {body[:300]}"
        # positive controls: the sample send really succeeded / failed, and names the host
        assert results[0]["ok"] is (key == "rest_ok"), f"{key}: {body[:300]}"
        assert results[0]["target"].startswith(WEBHOOK_REDACTED_PREFIX), f"{key}: {body[:300]}"
        for label, secret in WEBHOOK_SECRETS.items():
            assert secret not in body, f"{label} is in the {key} response"
    for label, secret in WEBHOOK_SECRETS.items():
        assert secret not in webhook_deliveries["rest_invalid_url"], f"{label} is in the rest_invalid_url response"


def test_no_secret_is_in_the_internal_indexes(failed_deliveries):
    # Positive control through the same route: the app's own log lines are searchable.
    seen = _wait_count('index=_internal source=*viz_alert_snapshot.log "telegram error"')
    assert seen > 0, "positive control: the app's failure line never reached _internal"
    hits = _hits("index=_internal OR index=_audit", ALL_SECRETS)
    assert not hits, f"in _internal or _audit: {hits}"


def test_no_secret_is_in_an_indexed_event(failed_deliveries):
    # Every non-internal index. The alert actions index nothing today; this holds the line if one
    # ever writes its results or errors to an index.
    hits = _hits("index=* OR index=_telemetry OR index=_introspection", ALL_SECRETS)
    assert not hits, f"in an event: {hits}"


def test_the_tokens_are_in_clear_nowhere_under_the_app_directory(failed_deliveries):
    # Positive control: passwords.conf is where the encrypted credentials go, so the file is there.
    assert _grep_count("viz_alert_channel", f"{APP_DIR}/local") > 0, \
        "positive control: no passwords.conf stanza for the app's realm"
    for label, secret in SECRETS.items():
        assert _grep_count(secret, APP_DIR) == 0, f"{label} is in clear under {APP_DIR}"


def test_the_tokens_are_not_in_the_kv_store(failed_deliveries):
    st, body = splunk("GET", f"{NS}/storage/collections/data/alert_viz_configs", params={"output_mode": "json", "limit": 0})
    assert st == 200, body[:300]
    assert "VAS hygiene failing channels" in body or "VAS e2e" in body, "positive control: the saved configs are readable"
    for label, secret in SECRETS.items():
        assert secret not in body, f"{label} is in the app's KV collection"


def test_the_receiver_is_running_again_after_the_failure_run(failed_deliveries):
    # The failure fixture put the receiver back: later users of the compose stack see it again.
    deadline, ok = time.time() + 60, False
    while time.time() < deadline and not ok:
        rc, out = _docker("inspect", "-f", "{{.State.Running}}", MOCK_C)
        ok = rc == 0 and out.strip() == "true"
        time.sleep(2)
    assert ok, "the mock receiver was not restarted"
