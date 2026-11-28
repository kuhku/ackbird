"""Public scrub pattern list (proposal §5.3, public pack): generic patterns
that catch categories of live values without containing any. The private
denylist of actual names never lives in the repo. Used by the template
and skills lint tests."""
import re

ALLOWED_HOMES = ("sender-a", "sender-b", "coordinator")
DOC_IPV4 = ("127.0.0.1", "0.0.0.0")
DOC_IPV4_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.")

PATTERNS = [
    ("uuid", re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)),
    ("cgnat-ipv4", re.compile(r"\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}\b")),
    ("tailnet-ipv6", re.compile(r"fd7a:115c:a1e0:", re.I)),
    ("ts-net", re.compile(r"\b(?!example\.ts\.net)[a-z0-9-]+\.ts\.net\b", re.I)),
    ("ssh-fingerprint", re.compile(r"SHA256:[A-Za-z0-9+/]{43}")),
    ("ssh-key", re.compile(r"ssh-(ed25519|rsa) AAAA[0-9A-Za-z+/]{20,}")),
    ("real-relay-id", re.compile(r"\b20[2-8][0-9]{5}-[a-z0-9-]+")),
    ("users-home", re.compile(r"/Users/(?!\$\{|example)[A-Za-z]")),
]
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
IPV4 = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")
HOME = re.compile(r"/home/([a-z][a-z0-9_-]*)")
CJK = re.compile("[぀-ヿ㐀-鿿＀-￯]")


def scan(text, allow_cjk=False):
    """List of (category, match) for everything that looks like a live value."""
    hits = [(name, m.group(0)) for name, rx in PATTERNS for m in rx.finditer(text)]
    for m in EMAIL.finditer(text):
        if not re.search(r"@example\.(com|org|net)$", m.group(0)):
            hits.append(("email", m.group(0)))
    for m in IPV4.finditer(text):
        ip = m.group(0)
        if ip not in DOC_IPV4 and not ip.startswith(DOC_IPV4_PREFIXES):
            hits.append(("ipv4", ip))
    for m in HOME.finditer(text):
        if m.group(1) not in ALLOWED_HOMES:
            hits.append(("home", m.group(0)))
    if not allow_cjk:
        hits += [("cjk", m.group(0)) for m in CJK.finditer(text)]
    return hits
