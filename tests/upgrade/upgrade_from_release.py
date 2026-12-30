"""
Upgrade from the latest GitHub release to this build, on a running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_):
CI runs it on its own, in the `upgrade` job, because it installs and restarts
the app twice.

  1. Start from a Splunk with no Visual Alerts app. Install the latest release
     tarball with Splunk's own `splunk install app -update 1` and restart.
  2. With the released code, through its own REST handlers: save the Telegram
     and Slack bot tokens (viz_alert/settings), save four alert configs
     (viz_alert/config: a name with spaces, non-ASCII text, nested options and
     destinations), create a role that holds run_visual_alert, a user in it and
     a user without it, and edit a default in local/alert_actions.conf.
  3. Install this build over it the same way and restart.
  4. Fire the saved alert "Upgrade delivery alert" (Telegram, Slack and email
     destinations) with the release before the upgrade, as the control, and with
     this build after it. Both deliveries go to the mock receiver
     (docker/mock/mock_receiver.py; HTTPS as api.telegram.org and slack.com, an
     SMTP sink), whose record is the oracle: the Telegram call carries the bot
     token the release stored in its path, Slack's the bot token as Bearer, and
     each channel gets one real PNG.

Everything the user stored must still be there: the configs in the KV store
(byte for byte), the encrypted tokens (same clear value, still encrypted in
passwords.conf), the role's capability and the local conf edit. The new
handlers must read the old documents, and the capability gate must still
refuse the user without it and admit the user with it. The oracle is splunkd's
own KV, storage/passwords and config REST, read directly, not through this app.

Environment: UPGRADE_FROM (the release tarball) and NEW_BUILD (this build's
tarball), SPLUNK_MGMT_URL, SPLUNK_PASSWORD, CONTAINER (default
vas_upgrade_splunk), MOCK_URL (the receiver's control API, default
http://127.0.0.1:18080) and MOCK_IN_NET_HOST (its name from Splunk, default mock).
The receiver's CA must be at /opt/ci-certs/ca.pem in the Splunk container.
"""
from __future__ import annotations

import base64
import email
import email.policy
import json
import os
import ssl
import subprocess
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pytest

import release_skip

APP = "viz-alert-snapshot"
MGMT = (os.environ.get("SPLUNK_MGMT_URL") or "https://127.0.0.1:8089").rstrip("/")
PW = os.environ.get("SPLUNK_PASSWORD") or "Changeme1!"
CONTAINER = os.environ.get("CONTAINER", "vas_upgrade_splunk")
RELEASE = os.environ.get("UPGRADE_FROM", "")
NEW_BUILD = os.environ.get("NEW_BUILD", "")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

NS = f"/servicesNS/nobody/{APP}"
KV_URL = f"{NS}/storage/collections/data/alert_viz_configs"
ROLE, RUNNER, PLAIN, USER_PW = "vas_up_role", "vas_up_runner", "vas_up_plain", "Vas-UP-passw0rd!"
# Long and unlike each other, so a substring match cannot be an accident.
TELEGRAM_TOKEN = "7301246850:UPG-telegram-token-AAHk3Zq9xw"
SLACK_TOKEN = "xoxb-upg-slack-token-81726354-QwErTy"
LOCAL_SUBJECT = "Local edit survives: $name$ (upgrade marker)"
BOTH_SET = {"telegram_bot_token": True, "slack_bot_token": True}
MOCK = (os.environ.get("MOCK_URL") or "http://127.0.0.1:18080").rstrip("/")
MOCK_IN_NET = os.environ.get("MOCK_IN_NET_HOST") or "mock"
ALERT = "Upgrade delivery alert"  # Telegram, Slack and email, fired before and after the upgrade
ALERT_POST_SEARCH = "Upgrade alert with spaces"  # the same channels, with a post-search
SPL_ROWS = ('| makeresults count=5 | streamstats count AS n '
            '| eval _time=relative_time(now(), "-1h@h") + n*300, count=n*n | table _time count')

CONFIGS = {
    "Upgrade alert with spaces": {
        "search_name": "Upgrade alert with spaces", "app": "search", "owner": "admin",
        "viz_type": "splunk.line", "width": 640, "height": 360, "theme": "dark",
        "data_strategy": "search", "post_search": "| head 5",
        "options": {"legend": {"placement": "bottom"}, "dataValuesDisplay": "all"},
        "destinations": [
            {"type": "telegram", "chat_id": "-1001234567890"},
            {"type": "slack", "channel": "C0UPGRADE01"},
            {"type": "email", "to": "ops-upgrade@example.test"},
        ],
    },
    "Zo\u00eb's <b>\"quoted\"</b> & unicode alert": {
        "search_name": "Zo\u00eb's <b>\"quoted\"</b> & unicode alert", "app": "search", "owner": "nobody",
        "viz_type": "splunk.column", "width": 900, "height": 500, "theme": "light",
        "data_strategy": "sample", "post_search": "",
        "options": {"stackMode": "stacked"},
        "destinations": [{"type": "webhook", "url": "http://hooks.example.test/up", "mode": "multipart"}],
    },
    "plain_key": {
        "search_name": "plain_key", "app": "search", "owner": "admin",
        "viz_type": "splunk.pie", "width": 800, "height": 450, "theme": "dark",
        "data_strategy": "search", "post_search": "",
        "options": {}, "destinations": [],
    },
    # Fired before and after the upgrade (no post-search: an inline `| sendalert` runs while
    # its own job is still going, so a `| loadjob` of it is not what a scheduled alert sees).
    "Upgrade delivery alert": {
        "search_name": "Upgrade delivery alert", "app": "search", "owner": "admin",
        "viz_type": "splunk.line", "width": 640, "height": 360, "theme": "dark",
        "data_strategy": "search", "post_search": "",
        "options": {},
        "destinations": [
            {"type": "telegram", "chat_id": "-1009876543210"},
            {"type": "slack", "channel": "C0UPGRADE02"},
            {"type": "email", "to": "delivery-upgrade@example.test"},
        ],
    },
}


def _basic(user, pw):
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


def req(method, path, *, user="admin", pw=None, data=None, form=None, params=None):
    """(status, parsed-or-text). Never raises on an HTTP error."""
    url = MGMT + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    body, headers = None, {"Authorization": _basic(user, PW if pw is None else pw)}
    if form is not None:
        body = urllib.parse.urlencode(form, doseq=True).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, context=CTX, timeout=120) as resp:
            raw, status = resp.read().decode("utf-8", "replace"), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode("utf-8", "replace"), e.code
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def _docker(*args, user="root", timeout=900):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _tar_version(tarball):
    """[launcher] version from the app.conf inside a tarball (no extraction to disk)."""
    with tarfile.open(tarball) as t:
        names = t.getnames()
        assert all(not (n.startswith("/") or ".." in n.split("/")) for n in names), "unsafe member in " + tarball
        raw = t.extractfile(f"{APP}/default/app.conf").read().decode()
    section = None
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {tarball}")


def _app_kv_reads_ok(n=3):
    ok = 0
    deadline = time.time() + 300
    while time.time() < deadline and ok < n:
        try:
            st, _ = req("GET", KV_URL, params={"output_mode": "json", "limit": 1})
        except Exception:
            st = 0
        ok = ok + 1 if st == 200 else 0
        time.sleep(5)
    assert ok >= n, "the app's KV collection never served three reads in a row"


def _wait_ready(app_expected):
    """Management API answers three times running, KV store ready, and (once the
    app is installed) its own collection serving reads."""
    deadline, good = time.time() + 900, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = req("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back"
    while time.time() < deadline:
        try:
            st, body = req("GET", "/services/kvstore/status", params={"output_mode": "json"})
            if st == 200 and body["entry"][0]["content"]["current"]["status"] == "ready":
                break
        except Exception:
            pass
        time.sleep(5)
    else:
        raise AssertionError("KV store not ready")
    if app_expected:
        _app_kv_reads_ok()


def install(tarball, label):
    """Splunk's own update path: `splunk install app <tarball> -update 1`, then restart."""
    rc, out = _docker("sh", "-c", "mkdir -p /tmp/upgrade && chmod 777 /tmp/upgrade")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", tarball, f"{CONTAINER}:/tmp/upgrade/{label}.tar.gz"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    rc, out = _docker("/opt/splunk/bin/splunk", "install", "app", f"/tmp/upgrade/{label}.tar.gz", "-update", "1",
                      "-auth", f"admin:{PW}", user="splunk")
    assert rc == 0, f"splunk install app {label} failed: {out[-1500:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk")
    assert rc == 0, f"splunk restart failed: {out[-1500:]}"
    _wait_ready(app_expected=True)
    st, body = req("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after {label}: {st} {str(body)[:300]}"
    return body["entry"][0]["content"].get("version")


def _wait_container_ready():
    deadline = time.time() + 900
    while time.time() < deadline:
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.Health.Status}}", CONTAINER],
                             capture_output=True, text=True).stdout.strip()
        if out == "healthy":
            break
        time.sleep(6)
    else:
        raise AssertionError("container never became healthy")
    _wait_ready(app_expected=False)


def kv_docs():
    st, body = req("GET", KV_URL, params={"output_mode": "json", "limit": 1000})
    assert st == 200, f"KV read -> {st}: {str(body)[:300]}"
    return {d["_key"]: d for d in body}


def creds_clear():
    """{username: clear_password} for the app's channel realm, straight from storage/passwords."""
    st, body = req("GET", f"{NS}/storage/passwords", params={"output_mode": "json", "count": 0})
    assert st == 200, f"storage/passwords -> {st}: {str(body)[:300]}"
    return {e["content"]["username"]: e["content"].get("clear_password")
            for e in body["entry"] if e["content"].get("realm") == "viz_alert_channel"}


def _local_file(name):
    """One file under the app's local/ directory, read as root in the container ('' when absent)."""
    rc, out = _docker("sh", "-c", f"cat /opt/splunk/etc/apps/{APP}/local/{name} 2>/dev/null; true")
    return out


def _enc(key):
    return urllib.parse.quote(key, safe="")


def _handler(method, path, **kw):
    return req(method, f"{NS}/viz_alert/{path}", **kw)


def _mock_records():
    with urllib.request.urlopen(MOCK + "/_deliveries", timeout=10) as r:
        return json.loads(r.read())


def _trust_mock_ca():
    """Splunk's Python verifies TLS against $SPLUNK_HOME/openssl/cert.pem: add the receiver's
    throwaway CA, then prove it from the interpreter the senders run on."""
    pem = "/opt/splunk/openssl/cert.pem"
    rc, out = _docker("sh", "-c", f"grep -q 'viz-alert-snapshot CI CA' {pem} || "
                                  f"(echo '# viz-alert-snapshot CI CA' >> {pem} && cat /opt/ci-certs/ca.pem >> {pem})")
    assert rc == 0, out
    rc, out = _docker("/opt/splunk/bin/splunk", "cmd", "python3.13", "-c",
                      "import ssl,urllib.request;print(urllib.request.urlopen('https://api.telegram.org/_trustcheck',"
                      "context=ssl.create_default_context(),timeout=10).status)", user="splunk", timeout=60)
    assert rc == 0 and "200" in out, f"Splunk's Python does not reach the mock over TLS: {out[-600:]}"


def _wait_job(sid, timeout=240):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, body = req("GET", "/services/search/jobs/" + urllib.parse.quote(sid, safe=""),
                       params={"output_mode": "json"})
        if st == 200 and body["entry"][0]["content"].get("isDone"):
            return body["entry"][0]["content"]
        time.sleep(3)
    raise AssertionError(f"alert search {sid} not done in {timeout}s")


def _parse_mail(rec):
    return email.message_from_bytes(base64.b64decode(rec["body_b64"]), policy=email.policy.default)


def _parse_multipart(rec):
    ctype = rec["headers"]["content-type"]
    msg = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n"
                                   + base64.b64decode(rec["body_b64"]), policy=email.policy.HTTP)
    return {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
            for p in msg.iter_parts()}


def _deliveries(subject):
    """What the receiver got for one firing, picked by its subject (only that firing used it)."""
    recs = _mock_records()
    telegram = [(r, parts) for r, parts in ((r, _parse_multipart(r)) for r in recs
                                            if r.get("host") == "api.telegram.org" and r.get("method") == "POST"
                                            and r.get("path", "").endswith("/sendPhoto"))
                if subject in (parts.get("caption") or b"").decode("utf-8", "replace")]
    complete = [r for r in recs if r.get("host") == "slack.com" and "completeUploadExternal" in r.get("path", "")
                and subject in base64.b64decode(r["body_b64"]).decode("utf-8", "replace")]
    uploads = {r["path"]: base64.b64decode(r["body_b64"]) for r in recs
               if r.get("host") == "slack.com" and r.get("path", "").startswith("/upload/")}
    mails = [m for m in (_parse_mail(r) for r in recs if r["channel"] == "smtp") if m["Subject"] == subject]
    return {"telegram": telegram, "slack": complete, "slack_uploads": uploads, "mail": mails}


def _alert_log():
    """The app's log tail and the alert action's lines in splunkd.log, for the diagnostics."""
    _, out = _docker("sh", "-c", "tail -n 15 /opt/splunk/var/log/splunk/viz_alert_snapshot.log 2>&1; "
                                 "grep -h 'render_and_notify' /opt/splunk/var/log/splunk/splunkd.log | tail -n 8")
    return out[-3000:]


def fire(label, alert=None, wait=180):
    """Dispatch a saved alert once; wait until the last channel (email) has landed."""
    alert = alert or ALERT
    subject = f"VAS upgrade delivery {label} {uuid.uuid4().hex[:8]}"
    path = "/servicesNS/admin/search/saved/searches"
    req("DELETE", f"{path}/{_enc(alert)}")
    st, body = req("POST", path, form={
        "name": alert, "search": f'{SPL_ROWS} | sendalert render_and_notify param.subject="{subject}"',
        "dispatch.earliest_time": "-24h", "dispatch.latest_time": "now"})
    assert st == 201, f"create saved search -> {st}: {str(body)[:300]}"
    st, body = req("POST", f"{path}/{_enc(alert)}/dispatch", form={"output_mode": "json"})
    assert st == 201, f"dispatch -> {st}: {str(body)[:300]}"
    job = _wait_job(body["sid"])
    deadline = time.time() + wait
    while time.time() < deadline and not _deliveries(subject)["mail"]:
        time.sleep(3)
    time.sleep(8)  # a late or doubled delivery
    req("DELETE", f"{path}/{_enc(alert)}")
    return dict(_deliveries(subject), subject=subject, result_count=int(job.get("resultCount", 0)),
                log=_alert_log())


@pytest.fixture(scope="module")
def upgrade():
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert RELEASE and os.path.isfile(RELEASE), "set UPGRADE_FROM to the release tarball"
    assert NEW_BUILD and os.path.isfile(NEW_BUILD), "set NEW_BUILD to this build's tarball"
    out = {"release_version": _tar_version(RELEASE), "new_version": _tar_version(NEW_BUILD)}
    _wait_container_ready()
    _trust_mock_ca()
    # System-wide, so the same before and after the app changes.
    st, body = req("POST", "/services/admin/alert_actions/email",
                   form={"mailserver": f"{MOCK_IN_NET}:1025", "from": "splunk-upgrade@example.test",
                         "use_ssl": "0", "use_tls": "0"})
    assert st == 200, f"email settings -> {st}: {str(body)[:300]}"

    # 1-2: the release, used through its own handlers.
    out["installed_release"] = install(RELEASE, "release")
    st, body = req("POST", "/services/authorization/roles",
                   form={"name": ROLE, "imported_roles": "user", "capabilities": "run_visual_alert"})
    assert st in (200, 201), f"create role -> {st}: {str(body)[:300]}"
    for u, role in ((RUNNER, ROLE), (PLAIN, "user")):
        st, body = req("POST", "/services/authentication/users",
                       form={"name": u, "password": USER_PW, "roles": role, "force-change-pass": "false"})
        assert st in (200, 201), f"create user {u} -> {st}: {str(body)[:300]}"
    st, body = _handler("POST", "settings",
                        data={"telegram_bot_token": TELEGRAM_TOKEN, "slack_bot_token": SLACK_TOKEN})
    assert st == 200 and body["creds_set"] == BOTH_SET, (st, body)
    for key, doc in CONFIGS.items():
        st, body = _handler("POST", "config", data=dict(doc, _key=key))
        assert st == 200 and body.get("ok"), f"save config {key!r} -> {st}: {body}"
    st, body = req("POST", f"{NS}/configs/conf-alert_actions/render_and_notify",
                   form={"param.subject": LOCAL_SUBJECT})
    assert st == 200, f"local conf edit -> {st}: {str(body)[:300]}"
    out["kv_before"] = kv_docs()
    out["creds_before"] = creds_clear()
    out["alert_actions_before"] = _local_file("alert_actions.conf")
    out["settings_before"] = _handler("GET", "settings")
    out["delivery_release"] = fire("release")

    # 3: this build over it.
    out["installed_new"] = install(NEW_BUILD, "new")
    out["kv_after"] = kv_docs()
    out["creds_after"] = creds_clear()
    out["alert_actions_after"] = _local_file("alert_actions.conf")
    out["passwords_conf"] = _local_file("passwords.conf")
    out["handler_list"] = _handler("GET", "config")
    out["handler_docs"] = {k: _handler("GET", "config/" + _enc(k)) for k in CONFIGS}
    out["settings_after"] = _handler("GET", "settings")
    out["role"] = req("GET", "/services/authorization/roles/" + ROLE, params={"output_mode": "json"})
    out["role_power"] = req("GET", "/services/authorization/roles/power", params={"output_mode": "json"})
    out["subject"] = req("GET", f"{NS}/configs/conf-alert_actions/render_and_notify",
                         params={"output_mode": "json"})
    body = {"search_name": "Upgrade alert with no destinations", "configuration": {}}
    out["execute_runner"] = _handler("POST", "execute", user=RUNNER, pw=USER_PW, data=body)
    out["execute_plain"] = _handler("POST", "execute", user=PLAIN, pw=USER_PW, data=body)
    out["delivery_new"] = fire("new")
    # Not asserted: what an inline `| sendalert` does with a post-search config, for the record.
    probe = fire("post-search probe", alert=ALERT_POST_SEARCH, wait=60)
    print(f"\nPOST-SEARCH PROBE: telegram {len(probe['telegram'])} slack {len(probe['slack'])} "
          f"mail {len(probe['mail'])}\n{probe['log']}")
    yield out

    for u in (RUNNER, PLAIN):
        req("DELETE", "/services/authentication/users/" + u)
    req("DELETE", "/services/authorization/roles/" + ROLE)


def _diag(u):
    return (f"\nrelease {u.get('release_version')} -> build {u.get('new_version')} "
            f"(installed {u.get('installed_release')} then {u.get('installed_new')})"
            f"\nKV docs before {len(u.get('kv_before', {}))}, after {len(u.get('kv_after', {}))}"
            f"\ncred names before {sorted(u.get('creds_before', {}))}, after {sorted(u.get('creds_after', {}))}")


def _user_fields(doc):
    return {k: v for k, v in doc.items() if not k.startswith("_") or k == "_key"}


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_stored_what_the_test_relies_on(upgrade):
    # Precondition: without it every "survived" check below is vacuous.
    before = upgrade["kv_before"]
    assert set(CONFIGS) <= set(before), sorted(set(CONFIGS) - set(before))
    assert upgrade["creds_before"] == {"telegram_bot_token": TELEGRAM_TOKEN, "slack_bot_token": SLACK_TOKEN}, \
        sorted(upgrade["creds_before"])
    assert LOCAL_SUBJECT in upgrade["alert_actions_before"], upgrade["alert_actions_before"][:400]
    assert upgrade["settings_before"][1]["creds_set"] == BOTH_SET


def test_every_config_survived_unchanged(upgrade):
    before, after = upgrade["kv_before"], upgrade["kv_after"]
    lost = sorted(set(before) - set(after))
    changed = sorted(k for k in before if k in after and before[k] != after[k])
    assert not lost and not changed, f"lost {lost[:5]}, changed {changed[:5]}" + _diag(upgrade)
    assert len(after) == len(before), f"extra documents after the upgrade: {sorted(set(after) - set(before))}"


def test_the_stored_documents_hold_what_the_user_saved(upgrade):
    # Not only "unchanged": the release really stored the nested data it was given.
    for key, doc in CONFIGS.items():
        stored = upgrade["kv_after"][key]
        for field in ("search_name", "viz_type", "width", "height", "theme", "post_search"):
            assert stored[field] == doc[field], (key, field, stored.get(field))
        dests = stored["destinations"]
        dests = json.loads(dests) if isinstance(dests, str) else dests
        assert dests == doc["destinations"], (key, dests)


def test_new_handlers_read_the_old_documents(upgrade):
    status, body = upgrade["handler_list"]
    assert status == 200, body
    listed = {d["_key"]: d for d in body}
    assert set(CONFIGS) <= set(listed), sorted(set(CONFIGS) - set(listed))
    assert len(listed) == len(upgrade["kv_before"]), "the list endpoint no longer returns every document"
    for key, (st, doc) in upgrade["handler_docs"].items():
        assert st == 200, (key, st, doc)
        assert _user_fields(doc) == _user_fields(upgrade["kv_before"][key]), key


def test_the_stored_tokens_survived_with_the_same_value(upgrade):
    assert upgrade["creds_after"] == upgrade["creds_before"], \
        "stored channel tokens changed over the upgrade" + _diag(upgrade)


def test_the_new_settings_handler_reports_the_tokens_without_returning_them(upgrade):
    status, body = upgrade["settings_after"]
    assert status == 200, body
    assert body["creds_set"] == BOTH_SET, body
    text = json.dumps(body)
    assert TELEGRAM_TOKEN not in text and SLACK_TOKEN not in text, "the settings handler returned a token"
    for key, (st, doc) in upgrade["handler_docs"].items():
        assert TELEGRAM_TOKEN not in json.dumps(doc) and SLACK_TOKEN not in json.dumps(doc), key


def test_the_tokens_are_still_encrypted_at_rest(upgrade):
    # Positive control: the file is on disk with this app's realm, where the check looks.
    conf = upgrade["passwords_conf"]
    assert "viz_alert_channel" in conf, "positive control: no passwords.conf stanza for the app's realm"
    assert TELEGRAM_TOKEN not in conf and SLACK_TOKEN not in conf, "a token is in clear in passwords.conf"


def test_the_local_conf_edit_survived(upgrade):
    st, body = upgrade["subject"]
    assert st == 200, body
    assert body["entry"][0]["content"]["param.subject"] == LOCAL_SUBJECT
    assert LOCAL_SUBJECT in upgrade["alert_actions_after"], "the edit is no longer in the app's local/ directory"


def test_the_role_keeps_its_capability(upgrade):
    st, role = upgrade["role"]
    assert st == 200, role
    assert "run_visual_alert" in role["entry"][0]["content"]["capabilities"], \
        "the capability the role held is no longer defined by the upgraded app"
    st, power = upgrade["role_power"]
    assert st == 200 and "run_visual_alert" in power["entry"][0]["content"]["capabilities"], \
        "the built-in power role lost run_visual_alert"


def test_the_capability_gate_still_admits_and_refuses(upgrade):
    st, body = upgrade["execute_plain"]
    assert st == 403, f"a user without run_visual_alert got {st}: {body}"
    st, body = upgrade["execute_runner"]
    assert st == 200 and body.get("delivered") == 0, f"a user with run_visual_alert got {st}: {body}"


# Delivery after the upgrade: the saved alert, the tokens the release stored, the mock receiver.

CONFIG = CONFIGS[ALERT]
CHAT_ID = next(d["chat_id"] for d in CONFIG["destinations"] if d["type"] == "telegram")
CHANNEL = next(d["channel"] for d in CONFIG["destinations"] if d["type"] == "slack")
MAIL_TO = next(d["to"] for d in CONFIG["destinations"] if d["type"] == "email")


def _png_width(data):
    """Magic, then the IHDR width read straight from the bytes (not through the app)."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"not a PNG: {data[:8]!r}"
    assert len(data) > 5000, f"suspiciously small PNG ({len(data)} bytes)"
    return int.from_bytes(data[16:20], "big")


def _ddiag(d):
    return (f"\nsubject {d.get('subject')} rows {d.get('result_count')}: telegram {len(d['telegram'])}, "
            f"slack {len(d['slack'])}, mail {len(d['mail'])}\nlogs:\n{d.get('log', '')}")


def _assert_telegram(d):
    assert len(d["telegram"]) == 1, "Telegram sendPhoto calls" + _ddiag(d)
    rec, parts = d["telegram"][0]
    assert rec["path"] == f"/bot{TELEGRAM_TOKEN}/sendPhoto", "not the bot token the release stored"
    assert parts["chat_id"].decode() == CHAT_ID, parts["chat_id"]
    assert _png_width(parts["photo"]) == CONFIG["width"]


def _assert_slack(d):
    assert len(d["slack"]) == 1, "Slack completeUploadExternal calls" + _ddiag(d)
    rec = d["slack"][0]
    assert rec["headers"].get("authorization") == f"Bearer {SLACK_TOKEN}", "not the bot token the release stored"
    comp = json.loads(base64.b64decode(rec["body_b64"]))
    assert comp["channel_id"] == CHANNEL and comp["files"][0]["title"] == d["subject"], comp
    upload = d["slack_uploads"].get(f"/upload/{comp['files'][0]['id']}")
    assert upload is not None, "no upload for the completed file" + _ddiag(d)
    assert _png_width(upload) == CONFIG["width"]


def _assert_mail(d):
    assert len(d["mail"]) == 1, "emails" + _ddiag(d)
    m = d["mail"][0]
    assert m["To"] == MAIL_TO, m["To"]
    pngs = [p for p in m.walk() if p.get_content_type() == "image/png"]
    assert len(pngs) == 1 and _png_width(pngs[0].get_payload(decode=True)) == CONFIG["width"]


def test_the_release_delivered_the_saved_alert(upgrade):
    # Control: the same alert, harness and receiver work with the released code, so a
    # failure after the upgrade is the upgrade's.
    d = upgrade["delivery_release"]
    assert d["result_count"] == 5, _ddiag(d)
    _assert_telegram(d)
    _assert_slack(d)
    _assert_mail(d)


def test_new_code_delivers_to_telegram_with_the_token_the_release_stored(upgrade):
    _assert_telegram(upgrade["delivery_new"])


def test_new_code_delivers_to_slack_with_the_token_the_release_stored(upgrade):
    _assert_slack(upgrade["delivery_new"])


def test_new_code_delivers_the_email(upgrade):
    _assert_mail(upgrade["delivery_new"])
