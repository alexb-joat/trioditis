"""Security helpers: auth, sensitive-content detection, safe logging."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from .config import Privacy
from .envvars import env

# Built-in detectors for data that should never leave the machine by accident.
# Deliberately conservative: a false positive only means "use a local model".
_BUILTIN = {
    # A match may start only where a run of address characters starts (and the run holds a letter or digit), so
    # each run is read once. The plain \b[\w.+-]+@… retried every position of a long run such as "a.a.a.…":
    # quadratic, about 2 s for 20 KB, enough for one request to stall the router. Same matches otherwise.
    "email": re.compile(r"(?<![\w.+-])(?=[.+-]*\w)[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    # A run of digit groups split by single spaces, dashes or dots; _card_in checks the card-length stretches in it.
    "card_number": re.compile(r"(?<!\w)(?<!\d[ .-])\d+(?:[ .-]\d+)*(?!\w)"),
    # Upper or lower case (ASCII only); _iban_in then requires the mod-97 check digits, so a hex hash rarely passes.
    "iban": re.compile(r"(?ia)\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b"),
    "us_ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "api_key": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
        r"|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,}|xox[bpas]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{30,}"
        r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
        # An AWS secret access key is 40 characters with no prefix of its own: caught when it is labelled.
        r"|(?i:(?<![a-z0-9])aws_?secret_?access_?key[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+]))"
    ),
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # Also inside a longer name (DB_PASSWORD=, where \b fails after "_") and as a quoted JSON or YAML key.
    "password_assignment": re.compile(r"(?i)(?<![a-z0-9])(?:password|passwd|passphrase|pwd)[\"']?\s*[:=]\s*\S+"),
}

# Characters with no width that can sit inside a key or a card number without showing: dropped before scanning.
_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u180e\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff"))


def _scan_form(text: str) -> str:
    """What the detectors read: NFKC (a no-break space becomes a space, a full-width ＠ or digit the ASCII one) without
    invisible characters, so text copied from a web page or a PDF is read as it looks."""
    return unicodedata.normalize("NFKC", text).translate(_INVISIBLE)


_DOUBLED = (0, 2, 4, 6, 8, 1, 3, 5, 7, 9)  # Luhn: a doubled digit, its two digits added


def _luhn_ok(digits: str) -> bool:
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        total += _DOUBLED[n] if i % 2 else n
    return total % 10 == 0


def _card_in(run: str) -> bool:
    """A card number in a run of digit groups, written the way cards are: 13–19 digits with no separator; a whole
    chain of 4-digit groups (a last group of 1–3 digits may end it); or 4-6-5 / 4-6-4 (Amex, Diners). The groups in
    one number share one separator, so "pay 100 4111 1111 1111 1111" finds the card after the amount; a card-length
    stretch of a longer chain of 4-digit numbers (a list of years or ids) does not count. All must pass Luhn."""
    if run.isdigit():
        return _luhn_ok(run)
    parts = re.split(r"([ .-])", run)  # digits, separator, digits, ...
    chains: list[list[str]] = [[parts[0]]]
    for k in range(1, len(parts), 2):
        if k > 1 and parts[k] != parts[k - 2]:
            chains.append([parts[k - 1]])  # another separator, another number: the group between belongs to both
        chains[-1].append(parts[k + 1])
    for groups in chains:
        sizes = [len(g) for g in groups]
        for i in range(len(groups)):
            if 13 <= sizes[i] <= 19 and _luhn_ok(groups[i]):
                return True
            if sizes[i:i + 3] in ([4, 6, 5], [4, 6, 4]) and _luhn_ok("".join(groups[i:i + 3])):
                return True
            if sizes[i] != 4 or (i and sizes[i - 1] == 4):
                continue  # a chain of 4-digit groups is read once, from its first group
            j = i
            while j < len(groups) and sizes[j] == 4:
                j += 1
            tries = [groups[i:j]] + ([groups[i:j + 1]] if j < len(groups) and sizes[j] < 4 else [])
            if any(_luhn_ok("".join(t)) for t in tries):
                return True
    return False


def _iban_in(match: str) -> bool:
    """The IBAN check on the match, and on the match without a last short word ("… 7034 is" can end a match)."""
    tries = [match]
    short = re.search(r"\s[A-Za-z0-9]{1,3}$", match)
    if short:
        tries.append(match[:short.start()])
    return any(_iban_ok(t) for t in tries)


def _iban_ok(text: str) -> bool:
    """Country and check digits moved to the end, letters as 10–35: the number mod 97 is 1."""
    s = re.sub(r"\s", "", text).upper()
    if not 15 <= len(s) <= 34:
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def detect_sensitive(text: str, privacy: Privacy) -> list[str]:
    """Return the names of detectors that fired (never the matched text)."""
    if not privacy.enabled or not text:
        return []
    text = _scan_form(text)
    hits: list[str] = []
    if privacy.builtin_detectors:
        for name, rx in _BUILTIN.items():
            if name == "card_number":
                if any(_card_in(m.group()) for m in rx.finditer(text)):
                    hits.append(name)
            elif name == "iban":
                if any(_iban_in(m.group()) for m in rx.finditer(text)):
                    hits.append(name)
            elif rx.search(text):
                hits.append(name)
    low = text.lower()
    for kw in privacy.keywords:
        if kw in low:
            hits.append(f"keyword:{kw}")
    for i, rx in enumerate(privacy.patterns):
        if rx.search(text):
            hits.append(f"pattern:{i}")
    return hits


def fingerprint(text: str, *, kind: str) -> str:
    """Short id so logs can correlate requests without content: 16 hex characters of SHA-256 over
    the salt, `kind` ("prompt" or "session") and the text, joined by NUL characters.

    The salt is this install's secret `plan-salt` in the data folder (made on first use), so a
    log alone can't confirm a guessed prompt or session id, and two installs never share a value.
    A session's value equals the `thread_fp` that `plan import` and the gate record. When the salt
    can't be written, the value is the unsalted `legacy_fingerprint`, with a warning."""
    salt = install_salt()
    if salt is None:
        return legacy_fingerprint(text)
    return hashlib.sha256(f"{salt}\0{kind}\0{text}".encode("utf-8", "ignore")).hexdigest()[:16]


def legacy_fingerprint(text: str) -> str:
    """The unsalted formula of versions before 0.9.3, still in older log lines and metrics rows."""
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]


_salts: dict[tuple, str | None] = {}


def install_salt(create: bool = True) -> str | None:
    """This install's salt, read once per data folder (finding the folder lists two directories,
    too slow for every request). With `create=False` a missing salt gives None."""
    from .plan import load_salt, read_salt, salt_path

    key = (os.environ.get("TRIODITIS_HOME"), os.environ.get("HLIDSKJALV_HOME"), str(Path.home()))
    if key in _salts:
        return _salts[key]
    path = salt_path()
    if not create:
        return read_salt(path)  # not kept: a running server may write it at any moment
    try:
        _salts[key] = load_salt(path, create=True)
    except OSError as e:
        print(f"warning: can't write {path} ({e.strerror or e}); the log fingerprints stay unsalted "
              "until Trioditis can write its data folder", file=sys.stderr)
        _salts[key] = None
    return _salts[key]


def router_api_key() -> str | None:
    return env("API_KEY") or None


def check_bearer(header: str | None, expected: str) -> bool:
    if not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].encode(), expected.encode())


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # A dual-stack socket reports an IPv4 caller as ::ffff:127.0.0.1.
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


# Headers a reverse proxy adds. A proxy in front means callers from elsewhere: the router key is then the defence.
FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "via")


def host_header_is_local(header: str | None) -> bool:
    """True when a Host header names this computer: 127.0.0.1, [::1], localhost, *.localhost,
    with or without a port. Anything else is a web page using DNS rebinding, or a name we
    were never meant to answer to."""
    if not header:
        return False
    try:
        name = urlsplit("//" + header.strip()).hostname
    except ValueError:
        return False
    return bool(name) and (is_loopback(name) or name.endswith(".localhost"))


def origin_is_local(origin: str | None) -> bool:
    """True when a browser's Origin header is a page served from this computer."""
    if not origin:
        return False
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and host_header_is_local(parts.netloc)


def assert_safe_bind(host: str) -> None:
    """Refuse to listen beyond loopback without an API key configured."""
    if is_loopback(host):
        return
    key = router_api_key()
    if not key:
        raise SystemExit(
            f"Refusing to bind {host}: set TRIODITIS_API_KEY before exposing the "
            "router beyond localhost."
        )
    if len(key) < 32:
        raise SystemExit("TRIODITIS_API_KEY must be at least 32 characters.")
