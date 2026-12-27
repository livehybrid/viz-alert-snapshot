"""
Redaction helpers: keep secrets out of logs, alert-action output and REST responses.

A webhook URL (Slack, Teams, Discord, Zapier, n8n ...) usually carries its secret in
the path or the query string, and a Telegram bot token sits in the URL path. Neither
may be logged, echoed or returned. `redact_url` gives a label users can still tell
apart: scheme://host/... plus a short stable hash of the full URL.
"""
import hashlib
import http.client
import re
from urllib.parse import urlsplit, unquote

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


def url_secrets(url):
    """The URL, its path and query, and each path or query piece of 8+ characters.

    Errors such as http.client.InvalidURL quote only the path ('/hooks/SECRET x'), and a
    server may echo a single path segment, so the whole-address match alone misses them."""
    url = (url or '').strip()
    out = [url]
    try:
        parts = urlsplit(url)
        tail = parts.path + ('?' + parts.query if parts.query else '')
        pieces = [parts.path, parts.query, tail]
        for chunk in (parts.path, parts.query):
            pieces += re.split(r'[/&=?;\s\x00-\x1f]+', chunk)
    except ValueError:
        pieces = re.split(r'[/&=?;\s\x00-\x1f]+', url)
    for p in pieces:
        for cand in (p, unquote(p)):
            if len(cand) >= 8:
                out.append(cand)
    # longest first, so a segment is not replaced inside a longer match and left half-masked
    return sorted({o for o in out if o}, key=len, reverse=True)


def scrub(text, *secrets, limit=None):
    """Remove from free text: each given secret string, any URL, any Telegram bot token.

    Truncation (`limit`) happens after the cleaning, so a secret that straddles the cut
    cannot leave its first half behind."""
    text = '' if text is None else str(text)
    for s in secrets:
        if s:
            text = text.replace(s, '<redacted>')
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    text = _BOT_RE.sub('bot<redacted>', text)
    return text[:limit] if limit else text


def error_text(exc, *secrets):
    """Exception text safe to log or return.

    http.client.InvalidURL quotes the request path (the secret part of a webhook address):
    only its type name is kept. Any other exception: type name plus scrubbed message."""
    if isinstance(exc, http.client.InvalidURL):
        return type(exc).__name__
    return '%s: %s' % (type(exc).__name__, scrub(exc, *secrets))
