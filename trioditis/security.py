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
#
# A value that a detector should leave alone because it holds no secret: a variable, a call, a template, a type
# name, an empty or masked value. Used after a password or key label: `password = getpass()`, `${DB_PASSWORD}`,
# `password: str`, `"<your key>"`, `AKIAXXXXXXXXXXXXXXXX`.
_NOT_A_VALUE = (
    # Whole values only, each form ending where the value ends (_END): a password that merely starts like one of them
    # (`$uper1234`, `%Hunter2x`, `mydog2020`, `<Qwerty1`) is still a password. Case-sensitive even inside a (?i)
    # detector: `$DB_PASS` and `$db_pass` are variables, `$Winter2026` is not.
    r"(?-i:\$\{[^}\n]{1,80}\}|\$[A-Z_][A-Z0-9_]*|\$[a-z_][a-z_]*|%[A-Za-z_]\w*%|\{\{|\{%|<[^<>\n]{1,60}>"
    r"|\[[^\]\n]{1,40}\]|[*xX]{6,}|\*+|\.{3,}|…"
    r")(?![^\s\"'`),;}\]])"
    # Code that fetches the value: `getpass()`, `os.environ[…]`, `config.db_password`, `input(`.
    r"|(?:getpass\s*[(.]|input\s*\(|prompt\s*\(|os\.|process\.env|env\s*\(|ENV\[|config\.|settings\.|self\."
    r"|this\.|args\.|params\.|request\.|req\.|secrets\.|vault\(|keyring\.)"
    # A word that names the value instead of giving it.
    r"|(?:str|string|String|bytes|SecretStr|Optional|None|null|nil|undefined|true|false|required|optional"
    r"|text|varchar|char|password|passwd|secret|changeme|redacted|REDACTED|hidden|masked|example"
    r"|your[_-]?[A-Za-z_-]*|my[_-]?(?:password|passwd|pass|pwd|secret|key|token|api[_-]?key)|placeholder|TODO"
    r"|xxx+|XXX+)(?![\w!#&+/=?@^~-])"
)
# The words for "password" people write in the languages they write to models in.
_PASSWORD_WORDS = (  # noqa: S105 (words to look for, not a password)
    r"password|passwd|passphrase|passcode|passwort|kennwort|wachtwoord|lösenord|losenord|passord|adgangskode"  # noqa: S105
    r"|salasana|mot de passe|mdp|contraseña|contrasena|clave|senha|parola|parolă|hasło|haslo|heslo|jelszó"
    r"|lozink[aeu]|šifr[aeu]|sifr[aeu]|şifre|sifre|kata sandi|пароль|пароля|паролем|паролі|лозинк[аеу]"
    r"|密码|密碼|パスワード|비밀번호|كلمة المرور|סיסמה|mật khẩu|รหัสผ่าน|pwd|pw"
)
# A word that looks like a password rather than prose: 6 to 64 characters, a letter and a digit or symbol (a full stop
# or "!" only inside it: "again." ends a sentence). Lookaheads are bounded so a long run is never re-read from each start.
_TOKEN_CHAR = r"[^\s\"'“”‘’«»`<>()\[\]{},;]"  # noqa: S105 (a character class)
_SHAPE_TEST = (rf"(?![=:@/.,\-–—])(?={_TOKEN_CHAR}{{6}})(?={_TOKEN_CHAR}{{0,63}}[A-Za-z])"
               rf"(?={_TOKEN_CHAR}{{0,63}}(?:[\d#$%&*+/=@^_~-]|[.!?]{_TOKEN_CHAR}))")
_SHAPE_BODY = rf"{_TOKEN_CHAR}{{6,64}}(?!{_TOKEN_CHAR})"
_SECRET_SHAPED = _SHAPE_TEST + _SHAPE_BODY


# A password written in a sentence: as above, but `_ . - /` alone don't make a word a password (`gmail.com`,
# `user_table`, `src/main`); a digit or another symbol does.
_PROSE_SHAPE_TEST = (rf"(?![=:@/.,\-–—])(?={_TOKEN_CHAR}{{6}})(?={_TOKEN_CHAR}{{0,63}}[A-Za-z])"
                     rf"(?={_TOKEN_CHAR}{{0,63}}(?:[\d#$%&*+=@^~]|[!?]{_TOKEN_CHAR}))")
_CONNECTOR = r"(?:[:=\-–—]|\b(?:is|was|are|to|of|ist|est|es|é|è|je|jest|это|—|är|er|on)\b)"


def _prose_value() -> str:
    return _PROSE_SHAPE_TEST + r"(?!" + _NOT_A_VALUE + r")" + _SHAPE_BODY


def _secret_shaped_value() -> str:
    """A secret-shaped word that is no placeholder: the cheap shape test runs before _NOT_A_VALUE's ~60 choices,
    so the words of a sentence ("is", "a") are turned down at once. Same matches as (?!_NOT_A_VALUE)_SECRET_SHAPED."""
    return _SHAPE_TEST + r"(?!" + _NOT_A_VALUE + r")" + _SHAPE_BODY
_QUOTE_OPEN, _QUOTE_CLOSE = "\"'“‘«`", "\"'”’»`"
_QUOTED_VALUE = ("[" + _QUOTE_OPEN + r"](?!" + _NOT_A_VALUE + r")[^\s" + _QUOTE_CLOSE + r"()][^\n" + _QUOTE_CLOSE
                 + r"()]{2,62}[^\s" + _QUOTE_CLOSE + r"()][" + _QUOTE_CLOSE + "]")

_BUILTIN = {
    # A match may start only where a run of address characters starts (and the run holds a letter or digit), so
    # each run is read once. The plain \b[\w.+-]+@… retried every position of a long run such as "a.a.a.…":
    # quadratic, about 2 s for 20 KB, enough for one request to stall the router. Same matches otherwise.
    "email": re.compile(r"(?<![\w.+-])(?=[.+-]*\w)[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    # A run of digit groups split by single spaces, dashes or dots; _card_in checks the card-length stretches in it.
    "card_number": re.compile(r"(?<!\w)(?<!\d[ .-])\d+(?:[ .-]\d+)*(?!\w)"),
    # Upper or lower case (ASCII only); _iban_in then requires the mod-97 check digits, so a hex hash rarely passes.
    # Groups are split by one space, dot or dash, never a line break: the router hands the detectors one JSON
    # string per line, and a line-crossing match took the next word ("…9536⏎SWIFT") and then failed the check.
    "iban": re.compile(r"(?ia)\b[A-Z]{2}\d{2}(?:[ .-]?[A-Z0-9]{4}){2,7}(?:[ .-]?[A-Z0-9]{1,3})?\b"),
    "us_ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "api_key": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
        r"|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,}|xox[abeprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{30,}"
        r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        # Services whose tokens carry a prefix of their own.
        r"|\d{8,10}:AA[A-Za-z0-9_-]{30,}"  # Telegram bot
        r"|do[opr]_v1_[a-f0-9]{64}"  # DigitalOcean
        r"|hv[sb]\.[A-Za-z0-9_-]{20,}"  # HashiCorp Vault
        r"|key-[0-9a-f]{32}"  # Mailgun
        r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"  # SendGrid
        r"|(?:ntn|secret)_[A-Za-z0-9]{40,}"  # Notion
        r"|glpat-[A-Za-z0-9_-]{20,}|gl(?:dt|rt|ptt|soat|cbt)-[A-Za-z0-9_-]{20,}"  # GitLab
        r"|npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{50,}"  # npm, PyPI
        r"|shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}"  # Shopify
        r"|SK[0-9a-f]{32}"  # Twilio API key
        r"|gsk_[A-Za-z0-9]{40,}|xai-[A-Za-z0-9]{40,}|r8_[A-Za-z0-9]{30,}|lin_api_[A-Za-z0-9]{30,}"  # Groq, xAI, Replicate, Linear
        r"|sq0(?:atp|csp)-[A-Za-z0-9_-]{20,}|EAA[A-Za-z0-9]{80,}|ATATT[A-Za-z0-9_=-]{40,}"  # Square, Meta, Atlassian
        r"|dapi[0-9a-f]{32}|figd_[A-Za-z0-9_-]{30,}|sbp_[a-f0-9]{40}|PMAK-[a-f0-9]{24}-[a-f0-9]{34}"  # Databricks, Figma, Supabase, Postman
        r"|NRAK-[A-Z0-9]{27}|glsa_[A-Za-z0-9_]{32,}|sntrys_[A-Za-z0-9_=+/]{40,}|dp\.(?:st|pt|ct|sa)\.[A-Za-z0-9_.-]{20,}"  # New Relic, Grafana, Sentry, Doppler
        r"|pat[A-Za-z0-9]{14}\.[a-f0-9]{64}"  # Airtable
        r"|hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{16,})"
        # An AWS secret access key is 40 characters with no prefix of its own: caught when it is labelled.
        r"|(?i:(?<![a-z0-9])aws_?secret_?access_?key[\"']?[ \t]*[:=][ \t]*[\"']?[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+]))"
    ),
    # PEM ("RSA", "EC", "OPENSSH", "ENCRYPTED" …), PGP ("PGP PRIVATE KEY BLOCK") and PuTTY's .ppk format.
    "private_key": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|PuTTY-User-Key-File-\d+:|Private-Lines:\s*\d+"),
    # A labelled value: `password=x`, `DB_PASSWORD: x`, `"pwd": "x"`, `PGPASSWORD=x`, `define('DB_PASSWORD', 'x')`,
    # `pass = x`. Also inside a longer name and as a quoted JSON or YAML key. Not a value that holds no secret (see _NOT_A_VALUE).
    "password_assignment": re.compile(
        # On one line: an empty `DB_PASSWORD=` never takes the next line as its value. A match starts where a name
        # starts, never after an "_" inside it: started at every "_", the name prefix re-read the rest of a long
        # identifier each time (100 KB of "a_a_…" took 95 s).
        r"(?i)(?<![a-z0-9_])(?<!\$\{)(?<!\$)(?:[a-z0-9_]*_|pg)?(?:password|passwd|passphrase|passcode|pwd)"
        r"(?:[\"']?[ \t]*[:=][ \t]*[\"']?(?!" + _NOT_A_VALUE + r")(?![?:)\]},;-])[^\s\"']+"
        # define('DB_PASSWORD', '…') and a quoted pair in a list, when the second item looks like a password
        r"|[\"'][ \t]*,[ \t]*[\"']" + _secret_shaped_value() + r")"
        # `pass = …` (INI, .netrc-style files): only a value shaped like a password, so `max_pass = 5` is left alone.
        r"|(?i:(?<![a-z0-9_])(?<!\$\{)(?<!\$)(?:[a-z0-9_]*_)?pass[\"']?[ \t]*[:=][ \t]*[\"']?"
        + _secret_shaped_value() + r")"
    ),
    # A password in plain words or on a command line:
    "password_text": re.compile(
        # "the wifi password is Winter-2026!", "пароль от роутера: Zx7-kQ2m!vL", 'password “Fj2!kk 9Lp”',
        # "password Hx9!kd2". Up to eight words may sit between the word and the value; then an "is", colon or dash
        # must come before an unquoted value, so "reset my password on gmail.com?" or "hashes a password … in
        # user_table" is prose, not a password. Each word in between is taken whole (possessive, Python 3.11+): a value
        # never starts inside a word, and a long line of words is not re-split at every letter.
        r"(?i)(?<![\w-])(?:" + _PASSWORD_WORDS + r")(?![\w-])(?:(?:[ \t]+[^\s:=]{1,24}+){0,8}?[ \t]*+(?:"
        + _CONNECTOR + r"[ \t]*+(?:" + _QUOTED_VALUE + "|" + _prose_value() + ")|" + _QUOTED_VALUE + ")"
        + r"|[ \t]++" + _prose_value() + ")"
        # mysql -uroot -pS3cret, sshpass -p S3cret, --password S3cret
        r"|(?<![\w-])(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^\n]{0,300}?[ \t]-p(?![ \t]|[\"']?\$)\S{3,}"
        r"|(?i:\bsshpass[ \t]+-p[ \t]*(?![$])\S{3,}|--password[ \t]+(?!" + _NOT_A_VALUE + r")\S{3,})"
        # Credentials in a URL: postgres://app:S3cret@db:5432
        r"|(?i:(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^/\s:@]+:(?!(?:password|passwd|pass|pwd|secret|changeme|x+|\*+|<[^>@]*>|\$\{?\w+\}?|%\w+%)@)"
        r"[^/\s:@]{3,}@[\w.-]+)"
        # A CSV export whose header names a password column, followed by a row.
        # (Bounded: an unbounded line read from each "pass," of one long line is quadratic.)
        r"|(?im:^[^\n]{0,400}?(?<![^,;\t|\n])[ \t]*\"?(?:password|passwd|pwd|pass)\"?[ \t]*(?:[,;\t|]|$)[^\n]{0,400}\n"
        r"[^\n]{0,400}?[,;\t|])"
    ),
}

# Any service: a long token labelled as a key, token or secret (`MAILGUN_KEY=…`, `"apiToken": "…"`,
# `Authorization: Bearer …`, "my API key is …"). Read as `api_key`. The label ends where a word ends and a space, colon
# or "=" follows it on the same line, so an identifier such as `tokenizer_v2_configuration` is no label; `_random_piece`
# then wants a piece that looks generated, not `auth_handler_2024_final`.
_LABELLED_KEY = re.compile(
    r"(?i)(?<![\w.-])[\w.-]*?(?:api[_ -]?key|apikey|access[_ -]?key|secret[_ -]?key|private[_ -]?key|_key|-key"
    r"|token|secret|credential|auth|bearer|signing[_ -]?key|client[_ -]?secret|webhook)s?(?![\w.-])[\"']?"
    r"(?:[ \t]*[:=]|[ \t]+(?:is|was)\b|[ \t]+(?:bearer|token)\b|(?=[ \t]))[ \t]*[\"']?"
    r"(?!" + _NOT_A_VALUE + r")(?![0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
    r"(?=[A-Za-z0-9_./+=-]{0,199}\d)(?=[A-Za-z0-9_./+=-]{0,199}[A-Za-z])([A-Za-z0-9][A-Za-z0-9_./+=-]{19,})"
    r"(?![A-Za-z0-9_./+=-])"
)
_PIECE = re.compile(r"[^_./+=-]+")


def _random_piece(value: str) -> bool:
    """A piece of 8 or more characters, between `_ . / + = -`, with a letter and a digit: `a8Fk29xQ…`, a hex string.
    Words joined into an identifier (`handler_2024_final`, `tokens_v2`) have none."""
    return any(len(p) >= 8 and not p.isalpha() and not p.isdigit() for p in _PIECE.findall(value))


# `sk-` then only lowercase words: a package or file name such as `sk-learn_pipeline_for_iris`, not an OpenAI key
# (those mix case and digits; `sk-ant-` and `sk-proj-` keys keep their own prefix).
_WORDS_AFTER_SK = re.compile(r"sk-(?!ant-|proj-|svcacct-|admin-)[a-z_-]+$")

# A key with a service prefix wrapped onto the next line, with or without indentation ("rk_live_51Hx…⏎    q8Zk…"):
# joined, it must still look like a key (_wrapped_key_ok).
_WRAPPED_KEY = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-ant-|sk-|(?:sk|rk|pk)_(?:live|test)_|whsec_|gh[pousr]_|github_pat_|xox[abeprs]-|AIza|hf_"
    r"|glpat-|npm_|pypi-|gsk_|xai-|r8_|lin_api_|AKIA|SG\.)[A-Za-z0-9_.-]{8,200}[ \t]*\r?\n[ \t]*[A-Za-z0-9_.-]{8,200}"
)


def _wrapped_key_ok(match: str) -> bool:
    key = re.sub(r"\s", "", match)
    return len(key) >= 24 and _random_piece(key) and not _PLACEHOLDER_KEY.search(key)


# An address spelled with a space between every character: "a n a . k @ c o r p . e x a m p l e".
_SPACED_RUN = re.compile(r"(?<!\S)(?:\S ){5,200}\S(?!\S)")

# Characters with no width that can sit inside a key or a card number without showing: dropped before scanning.
_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u180e\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff"))


_MARKDOWN_ESCAPE = re.compile(r"\\([_*.\-])")
_BROKEN_AFTER_DASH = re.compile(r"(?<=\w)-[ \t]*\r?\n[ \t]*(?=\w)")
# Digits each split by one to three spaces, as a card number is read out or pasted from a form: "4 1 1 1  1 1 1 1 …".
_SPACED_DIGITS = re.compile(r"(?<!\d)(?<!\d )(?<!\d  )(?<!\d   )\d(?: {1,3}\d){12,18}(?!\d)(?! {1,3}\d)")
# A key that only shows where one goes: AKIAXXXXXXXXXXXXXXXX, sk-xxxxxxxxxxxxxxxxxxxxxxxx, "<your key>".
# AKIAIOSFODNN7EXAMPLE.
_PLACEHOLDER_KEY = re.compile(r"(?i)(.)\1{7}|your|redacted|placeholder")


def _scan_form(text: str) -> str:
    """What the detectors read: NFKC (a no-break space becomes a space, a full-width ＠ or digit the ASCII one) without
    invisible characters, so text copied from a web page or a PDF is read as it looks."""
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    text = _MARKDOWN_ESCAPE.sub(r"\1", text)  # sk\_live\_… as Markdown escapes it
    return _BROKEN_AFTER_DASH.sub("-", text)  # an address or number wrapped after a dash: "brandt-⏎logistik.de"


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
    """The IBAN check on the match, then on the match without its last group, and so on while it is long enough:
    a word or number after an IBAN ("… 7034 is", "… 9536 SWIFT") can end a match."""
    while True:
        if _iban_ok(match):
            return True
        shorter = re.sub(r"[ .-]?[A-Za-z0-9]{1,4}$", "", match)
        if shorter == match or len(re.sub(r"[ .-]", "", shorter)) < 15:
            return False
        match = shorter


def _iban_ok(text: str) -> bool:
    """Country and check digits moved to the end, letters as 10–35: the number mod 97 is 1."""
    s = re.sub(r"[\s.-]", "", text).upper()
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
                if (any(_card_in(m.group()) for m in rx.finditer(text))
                        or any(_luhn_ok(m.group().replace(" ", "")) for m in _SPACED_DIGITS.finditer(text))):
                    hits.append(name)
            elif name == "api_key":
                if (any(not _PLACEHOLDER_KEY.search(re.split(r"[\s:=\"']", m.group())[-1]) and not _WORDS_AFTER_SK.match(m.group())
                        for m in rx.finditer(text))
                        or any(_random_piece(m.group(1)) and not _PLACEHOLDER_KEY.search(m.group(1))
                               for m in _LABELLED_KEY.finditer(text))
                        or any(_wrapped_key_ok(m.group()) for m in _WRAPPED_KEY.finditer(text))):
                    hits.append(name)
            elif name == "email":
                if rx.search(text) or any("@" in m.group() and rx.search(m.group().replace(" ", ""))
                                          for m in _SPACED_RUN.finditer(text)):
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
