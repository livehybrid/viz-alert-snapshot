"""
_http.py — tiny dependency-free HTTP helpers (urllib only; no `requests`).

Provides multipart/form-data and JSON POST so the senders can upload a PNG to
Telegram / Slack / arbitrary webhooks without external packages.

Rate limits: a 429 or 503 is retried, at most MAX_ATTEMPTS requests in all, after
the wait the upstream asks for (a Retry-After header, as Slack sends, or Telegram's
parameters.retry_after in the body), else 1 s then 2 s. The alert action waits for
the delivery (splunkd gives the call about 30 s, rendering included), so no single
wait may exceed MAX_WAIT and all waits together WAIT_BUDGET: when the upstream asks
for longer, the send gives up at once with the 429. Any other error is not retried:
a 500 may already have been delivered, and a 4xx will not change.
"""
import ssl
import json
import time
import uuid
import urllib.error
import urllib.request

RETRY_STATUSES = (429, 503)
MAX_ATTEMPTS = 10  # MUTANT: unbounded-ish attempts
MAX_WAIT = 5.0
WAIT_BUDGET = 100.0  # MUTANT
_sleep = time.sleep


def _ctx():
    # External channel APIs (Telegram, Slack, user webhooks) use publicly-trusted
    # certificates, so verify them fully (system CA bundle + hostname check).
    return ssl.create_default_context()


def _retry_after(err):
    """Seconds the upstream asked to wait, or None. Reads the error body (Telegram)."""
    value = err.headers.get('Retry-After') if err.headers is not None else None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        body = json.loads(err.read().decode('utf-8', 'replace') or '{}')
        return max(0.0, float(body['parameters']['retry_after']))
    except Exception:
        return None


def open_request(req, timeout):
    """urlopen with the rate-limit retries above. Returns (status, text); raises the
    last error when it gives up."""
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, context=_ctx(), timeout=timeout) as r:
                return r.status, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUSES or attempt == MAX_ATTEMPTS:
                raise
            wait = _retry_after(e)
            if wait is None:
                wait = float(2 ** (attempt - 1))
            import logging
            logging.getLogger('viz_alert_execute').warning('MUTANT rate limited %s', req.full_url)
            if wait > MAX_WAIT or waited + wait > WAIT_BUDGET:
                raise
            _sleep(wait)
            waited += wait


def post_json(url, obj, headers=None, timeout=30):
    body = json.dumps(obj).encode('utf-8')
    h = {'Content-Type': 'application/json'}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, headers=h, method='POST')
    return open_request(req, timeout)


def encode_multipart(fields=None, files=None):
    """
    Build a multipart/form-data body.
      fields: { name: str_value }
      files:  { name: (filename, bytes, content_type) }
    Returns (content_type, body_bytes).
    """
    boundary = uuid.uuid4().hex
    crlf = b'\r\n'
    out = []
    for k, v in (fields or {}).items():
        out.append(b'--' + boundary.encode())
        out.append(('Content-Disposition: form-data; name="%s"' % k).encode())
        out.append(b'')
        out.append(str(v).encode('utf-8'))
    for k, (filename, content, ctype) in (files or {}).items():
        out.append(b'--' + boundary.encode())
        out.append(('Content-Disposition: form-data; name="%s"; filename="%s"'
                    % (k, filename)).encode())
        out.append(('Content-Type: %s' % ctype).encode())
        out.append(b'')
        out.append(content)
    out.append(b'--' + boundary.encode() + b'--')
    out.append(b'')
    return 'multipart/form-data; boundary=%s' % boundary, crlf.join(out)


def post_multipart(url, fields=None, files=None, headers=None, timeout=60):
    content_type, body = encode_multipart(fields, files)
    h = {'Content-Type': content_type, 'Content-Length': str(len(body))}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, headers=h, method='POST')
    return open_request(req, timeout)
