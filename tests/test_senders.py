"""Unit tests for the channel senders and the dispatch registry.

Every sender uses only urllib via senders._http, so we mock at that seam and
never touch the network.
"""
import json

import senders
from senders import _http, telegram, webhook


# --- registry metadata ------------------------------------------------------

def test_registry_lists_all_channels():
    types = {c["type"] for c in senders.registry()}
    assert types == {"email", "telegram", "slack", "webhook"}
    for chan in senders.registry():
        assert "label" in chan and "fields" in chan and "cred_keys" in chan


def test_all_cred_keys_deduped():
    keys = senders.all_cred_keys()
    assert "telegram_bot_token" in keys
    assert len(keys) == len(set(keys))  # no duplicates


# --- dispatch ---------------------------------------------------------------

def test_dispatch_unknown_type_reports_error():
    out = senders.dispatch([{"type": "carrier-pigeon"}], b"PNG", {})
    assert out == [{"type": "carrier-pigeon", "ok": False,
                    "detail": "unknown destination type"}]


def test_dispatch_routes_to_sender_and_shapes_result(monkeypatch):
    monkeypatch.setattr(_http, "post_multipart",
                        lambda *a, **k: (200, json.dumps({"ok": True})))
    ctx = {"creds": {"telegram_bot_token": "T"}, "subject": "s", "body": "b"}
    out = senders.dispatch([{"type": "telegram", "chat_id": "42"}], b"PNG", ctx)
    assert out[0]["ok"] is True
    assert out[0]["type"] == "telegram"
    assert out[0]["target"] == "42"


# --- telegram ---------------------------------------------------------------

def test_telegram_requires_token():
    ok, detail = telegram.send({"chat_id": "1"}, b"PNG", {"creds": {}})
    assert ok is False and "telegram_bot_token" in detail


def test_telegram_requires_chat_id():
    ok, detail = telegram.send({}, b"PNG", {"creds": {"telegram_bot_token": "T"}})
    assert ok is False and "chat_id" in detail


def test_telegram_success_posts_to_bot_api(monkeypatch):
    captured = {}

    def fake_post(url, fields=None, files=None, **kw):
        captured["url"] = url
        captured["fields"] = fields
        captured["files"] = files
        return 200, json.dumps({"ok": True})

    monkeypatch.setattr(_http, "post_multipart", fake_post)
    ok, detail = telegram.send(
        {"chat_id": " 42 "}, b"PNGBYTES",
        {"creds": {"telegram_bot_token": "SECRET"}, "subject": "Hi", "body": "there"})
    assert ok is True and detail == "sent"
    assert captured["url"] == "https://api.telegram.org/botSECRET/sendPhoto"
    assert captured["fields"]["chat_id"] == "42"  # stripped
    assert captured["files"]["photo"][1] == b"PNGBYTES"


def test_telegram_api_failure_surfaced(monkeypatch):
    monkeypatch.setattr(_http, "post_multipart",
                        lambda *a, **k: (200, json.dumps({"ok": False, "description": "bad"})))
    ok, detail = telegram.send({"chat_id": "1"}, b"P",
                               {"creds": {"telegram_bot_token": "T"}})
    assert ok is False and "telegram api" in detail


# --- webhook ----------------------------------------------------------------

def test_webhook_missing_url():
    ok, detail = webhook.send({}, b"P", {})
    assert ok is False and "url" in detail


def test_webhook_json_mode_base64_encodes_png(monkeypatch):
    captured = {}

    def fake_json(url, obj, **kw):
        captured["url"] = url
        captured["obj"] = obj
        return 200, "ok"

    monkeypatch.setattr(_http, "post_json", fake_json)
    ok, detail = webhook.send({"url": "https://x/y"}, b"PNG",
                              {"search_name": "S", "subject": "sub", "viz_type": "splunk.line"})
    assert ok is True and detail == "sent (200)"
    assert captured["url"] == "https://x/y"
    import base64
    assert captured["obj"]["image_png_b64"] == base64.b64encode(b"PNG").decode("ascii")


def test_webhook_multipart_mode(monkeypatch):
    called = {}
    monkeypatch.setattr(_http, "post_multipart",
                        lambda url, fields=None, files=None, **k: called.update(
                            url=url, files=files) or (201, "created"))
    ok, detail = webhook.send({"url": "https://x/y", "mode": "multipart"}, b"PNG", {})
    assert ok is True and "201" in detail
    assert called["files"]["image"][1] == b"PNG"


def test_webhook_non_2xx_is_failure(monkeypatch):
    monkeypatch.setattr(_http, "post_json", lambda *a, **k: (500, "boom"))
    ok, detail = webhook.send({"url": "https://x/y"}, b"P", {})
    assert ok is False and "http 500" in detail


# --- secrets stay out of results, details and errors -------------------------

WEBHOOK_SECRET_PATH = "T0ABCDEF/B0123456/pathSECRETvalue123"
WEBHOOK_SECRET_QUERY = "querySECRETvalue456"
WEBHOOK_URL = "https://hooks.example.test/services/%s?key=%s" % (WEBHOOK_SECRET_PATH, WEBHOOK_SECRET_QUERY)


def _assert_clean(text):
    assert "pathSECRETvalue123" not in text and WEBHOOK_SECRET_QUERY not in text
    assert "T0ABCDEF" not in text


def test_dispatch_webhook_target_is_redacted(monkeypatch):
    monkeypatch.setattr(_http, "post_json", lambda *a, **k: (200, "ok"))
    out = senders.dispatch([{"type": "webhook", "url": WEBHOOK_URL}], b"P", {})
    assert out[0]["ok"] is True
    _assert_clean(json.dumps(out))
    # positive control: the host is still there, plus a stable hash to tell webhooks apart
    assert out[0]["target"].startswith("https://hooks.example.test/")
    again = senders.dispatch([{"type": "webhook", "url": WEBHOOK_URL}], b"P", {})
    other = senders.dispatch([{"type": "webhook", "url": WEBHOOK_URL + "x"}], b"P", {})
    assert again[0]["target"] == out[0]["target"] != other[0]["target"]


def test_webhook_error_text_never_quotes_the_url(monkeypatch):
    def boom(url, *a, **k):
        raise ValueError("URL can't contain control characters. %r (found at least ' ')" % url)
    monkeypatch.setattr(_http, "post_json", boom)
    out = senders.dispatch([{"type": "webhook", "url": WEBHOOK_URL}], b"P", {})
    assert out[0]["ok"] is False
    _assert_clean(json.dumps(out))
    assert "webhook error: ValueError" in out[0]["detail"]  # positive control: still informative


def test_webhook_http_error_body_echoing_the_url_is_scrubbed(monkeypatch):
    monkeypatch.setattr(_http, "post_json", lambda *a, **k: (404, "no such hook " + WEBHOOK_URL))
    out = senders.dispatch([{"type": "webhook", "url": WEBHOOK_URL}], b"P", {})
    _assert_clean(json.dumps(out))
    assert "webhook http 404" in out[0]["detail"]


def test_telegram_error_text_never_contains_the_bot_token(monkeypatch):
    token = "123456789:AAEsecretTOKENvalue_xyz"

    def boom(url, *a, **k):
        raise ValueError("URL can't contain control characters. %r" % url[len("https://api.telegram.org"):])
    monkeypatch.setattr(_http, "post_multipart", boom)
    out = senders.dispatch([{"type": "telegram", "chat_id": "1"}], b"P",
                           {"creds": {"telegram_bot_token": token}})
    blob = json.dumps(out)
    assert "AAEsecretTOKENvalue_xyz" not in blob and "123456789" not in blob
    assert "telegram error: ValueError" in out[0]["detail"]


def test_redact_url_forms():
    from senders._redact import redact_url
    r = redact_url("https://user:pw@hooks.example.test:8443/a/b?c=d")
    assert r.startswith("https://hooks.example.test:8443/...#") and "pw" not in r and "/a/b" not in r
    assert redact_url("not a url with SECRETtail").startswith("[webhook]#")
    assert "SECRETtail" not in redact_url("not a url with SECRETtail")
    assert redact_url("") == ""


# --- truncation happens after scrubbing; InvalidURL quotes only the path ------

def _prefixes(secret, n=8):
    return [secret[i:i + n] for i in range(len(secret) - n + 1)]


def test_webhook_response_echo_straddling_char_200_is_scrubbed(monkeypatch):
    secret = "ECHOEDpathSECRETtokenABCDEF"
    url = "https://hooks.example.test/services/%s?k=1" % secret
    for body in ("a" * 190 + secret + " tail",                      # bare segment at ~190
                 "a" * 190 + url + " tail"):                        # whole address at ~190
        monkeypatch.setattr(_http, "post_json", lambda *a, _b=body, **k: (500, _b))
        ok, detail = webhook.send({"url": url}, b"P", {})
        assert ok is False and detail.startswith("webhook http 500: aaaa")  # positive control
        assert len(detail) <= len("webhook http 500: ") + 200
        assert secret not in detail
        assert not [p for p in _prefixes(secret) if p in detail], detail


def test_telegram_response_echo_straddling_char_200_is_scrubbed(monkeypatch):
    token = "123456789:AAEstraddleTOKENvalue_xyz"
    body = "b" * 192 + "bot" + token + "/sendPhoto"
    monkeypatch.setattr(_http, "post_multipart", lambda *a, **k: (200, body))
    ok, detail = telegram.send({"chat_id": "1"}, b"P", {"creds": {"telegram_bot_token": token}})
    assert ok is False and detail.startswith("telegram api: bbbb")  # positive control
    assert not [p for p in _prefixes(token) if p in detail], detail


def test_webhook_invalid_url_with_space_in_secret_path_is_not_quoted():
    import http.client
    secret = "SPACEDsecretPATHvalue"
    # the real thing: the standard library's own InvalidURL, raised through the real _http
    url = "https://hooks.example.test/hooks/%s x/tail?k=QUERYsecretVALUE1" % secret
    out = senders.dispatch([{"type": "webhook", "url": url}], b"P", {})
    blob = json.dumps(out)
    assert out[0]["ok"] is False and out[0]["detail"] == "webhook error: InvalidURL", blob
    assert secret not in blob and "QUERYsecretVALUE1" not in blob
    assert not [p for p in _prefixes(secret) if p in blob], blob
    # positive control: the stdlib really does quote the path, so the case is the real one
    try:
        raise http.client.InvalidURL("URL can't contain control characters. %r" % ("/hooks/%s x" % secret))
    except http.client.InvalidURL as e:
        assert secret in str(e)


def test_webhook_other_error_quoting_only_the_path_is_scrubbed(monkeypatch):
    secret = "PATHonlySECRETvalue99"
    url = "https://hooks.example.test/hooks/%s" % secret

    def boom(u, *a, **k):
        raise ValueError("bad request line '/hooks/%s'" % secret)
    monkeypatch.setattr(_http, "post_json", boom)
    ok, detail = webhook.send({"url": url}, b"P", {})
    assert detail.startswith("webhook error: ValueError")  # positive control
    assert not [p for p in _prefixes(secret) if p in detail], detail
