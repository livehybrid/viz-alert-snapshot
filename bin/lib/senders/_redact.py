"""
Redaction helpers: keep secrets out of logs, alert-action output and REST responses.

A webhook URL (Slack, Teams, Discord, Zapier, n8n ...) usually carries its secret in
the path or the query string, and a Telegram bot token sits in the URL path. Neither
may be logged, echoed or returned. `redact_url` gives a label users can still tell
apart: scheme://host/... plus a short stable hash of the full URL.
"""
import hashlib
import re
from urllib.parse import urlsplit

_URL_RE = re.compile(r'[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s\'"<>]+')
_BOT_RE = re.compile(r'bot\d+:[A-Za-z0-9_\-]+')


def redact_url(url):
    """scheme://host[:port]/...#<8 hex of sha256(url)>. No userinfo, path or query."""
    url = (url or '').strip()
    if not url:
        return ''
    digest = hashlib.sha256(url.encode('utf-8', 'replace')).hexdigest()[:8]
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        port = ':%d' % parts.port if parts.port else ''
        scheme = parts.scheme
    except ValueError:
        host, port, scheme = '', '', ''
    if not (scheme and host):
        return '[webhook]#%s' % digest
    if ':' in host:
        host = '[%s]' % host
    return '%s://%s%s/...#%s' % (scheme, host, port, digest)


def scrub(text, *secrets):
    """Remove from free text: each given secret string, any URL, any Telegram bot token."""
    text = '' if text is None else str(text)
    for s in secrets:
        if s:
            text = text.replace(s, '<redacted>')
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    return _BOT_RE.sub('bot<redacted>', text)


def error_text(exc, *secrets):
    """Exception text safe to log or return: type name plus scrubbed message."""
    return '%s: %s' % (type(exc).__name__, scrub(exc, *secrets))
