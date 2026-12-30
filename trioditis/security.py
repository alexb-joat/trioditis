# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Security helpers: auth, sensitive-content detection, safe logging."""

from __future__ import annotations

import base64
import binascii
import bisect
import hashlib
import hmac
import ipaddress
import os
import re
import sys
import unicodedata
import urllib.parse
from collections.abc import Iterator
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
# Whole values only, each form ending where the value ends: a password that merely starts like one of them
# (`$uper1234`, `%Hunter2x`, `mydog2020`, `<Qwerty1`) is still a password. Case-sensitive even inside a (?i)
# detector: `$DB_PASS` and `$db_pass` are variables, `$Winter2026` is not.
_PLACEHOLDER_FORMS = (
    r"(?-i:\$\{[^}\n]{1,80}\}|\$[A-Z_][A-Z0-9_]*|\$[a-z_][a-z_]*|%[A-Za-z_]\w*%|\{\{|\{%|<[^<>\n]{1,60}>"
    r"|\[[^\]\n]{1,40}\]|[*xX]{6,}|\*+|\.{3,}|…)"
)
_SNAKE_WORDS = r"(?=[a-z0-9_]*_)(?=[a-z0-9_]*[a-z]{5})[a-z][a-z0-9_]*"  # snake_case with a word of 5+ letters
_CALL_CLOSED = r"\((?:[^()\n]|\([^()\n]{0,200}\)){0,200}\)(?=[ \t]*[;,]?[ \t]*(?:[\s`'\")\]}]|\Z))"
_NOT_A_VALUE = (
    _PLACEHOLDER_FORMS + r"(?![^\s\"'`),;}\]])"
    # Code that fetches the value: `getpass()`, `os.environ[…]`, `config.db_password`, `input(`, and Terraform's
    # references `var.db_password`, `local.pw`, `module.db.password`, `data.vault_generic_secret.db.data`.
    r"|(?:getpass\s*[(.]|input\s*\(|prompt\s*\(|os\.|process\.env|env\s*\(|ENV\[|config\.|settings\.|self\."
    r"|this\.|args\.|params\.|request\.|req\.|secrets\.|vault\(|keyring\."
    r"|(?-i:(?:var|local|module)\.[a-z_][a-z0-9_-]*|data\.[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_-]*)"
    r"(?:\.[a-z_][a-z0-9_-]*)*(?![^\s\"'`),;}\]]))"
    # Any other call, its brackets closed on the line with nothing but `;` `,` a quote or a bracket after them, or
    # open at the end of the line: one whose name joins words (`console.readPassword("Password: ");`,
    # `forms.CharField(⏎`, `generate_password(16)`), a constructor (`new String(chars)`), or a dotted or snake_case
    # one given a name or a string (`bcrypt.hashpw(raw, salt)`). A name of short words given only a number may be a
    # password (`Qwerty.Qwerty(1)`, `j.smith(2024)`, `big_red_ox(2)`), and so may a name with no dot and no "_" (`Hunter(2)x`)
    # or a call with more after it (`Ab.cd(12)!`).
    r"|(?-i:(?:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\.(?:(?:[a-z]+[A-Z]|[A-Z][a-z0-9]+[A-Z])\w*|" + _SNAKE_WORDS + r")"
    r"|" + _SNAKE_WORDS + r"|new[ \t]+[A-Z]\w*)[ \t]*(?:" + _CALL_CLOSED + r"|\([ \t]*(?=[\r\n]|\Z))"
    r"|(?:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+|[a-z][a-z0-9]*_[a-z0-9_]*)[ \t]*(?=\([ \t]*[\"'A-Za-z_)])" + _CALL_CLOSED + r")"
    # A word that names the value instead of giving it.
    r"|(?:str|string|String|bytes|SecretStr|Optional|None|null|nil|undefined|true|false|required|optional"
    r"|text|varchar|char|password|passwd|secret|change[_-]?me|replace[_-]?me|fill[_-]?me|redacted|REDACTED|hidden|masked|example"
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
# In a sentence (password_text), near a strong value (_CONTEXT_WORD) and above a value (_LABEL_ABOVE), the password
# word may be joined to the word before it: by a hyphen after a letter or digit ("Admin-Passwort ist …",
# "WLAN-Passwort:", "Wi-Fi-Passwort", "the admin-password is …"), or with nothing between, in the languages that write
# compounds as one word ("Adminpasswort", "Routerkennwort", "beheerderswachtwoord", "pääsalasana"). Read by looking
# back, so no word is re-scanned for a prefix. A word joined after it (`Passwort-Manager`) still ends the match, and
# `--password` (a flag) is not joined.
_COMPOUND_PASSWORD_WORDS = r"passwort|kennwort|wachtwoord|lösenord|losenord|passord|adgangskode|salasana"  # noqa: S105
# The last way password_text reads a value: a passphrase of plain lowercase words in a sentence, after "is" (or
# "is:") and the password word up to eight words before. The words between stay in one sentence, except that the
# next sentence may start with a word for whose it is: "how long should a Wi-Fi password be? Ours is correct horse
# battery staple and …" ("Reset your password. This is good practice" is prose). Four to six words of 3 to 12
# letters, ended by punctuation, the end of the line or "and", "but", "or" (and their counterparts), which are never
# words of the run: a sentence that goes on is no passphrase. _plain_passphrase then turns down words of a sentence.
# Part of password_text, so the text is scanned once.
_RUN_ENDS = r"and|but|or|so|und|aber|oder|y|pero|et|mais|e|ma|och|men|en|и|но|а"
_RUN_WORD = r"(?!(?:" + _RUN_ENDS + r")(?![\w-]))[^\W\d_]{3,12}"
_OWNER_WORDS = r"ours|mine|yours|his|hers|theirs|unseres|unsers|meins|deins|seins|ihres|наш|мой|твой"
_PLAIN_RUN = (
    r"|(?P<gap>(?:[ \t]+[^\s:=]{1,24}+(?<![.!?])){0,8}?"
    r"(?:[ \t]+[^\s:=]{1,24}+(?<=[.!?])[ \t]+(?:" + _OWNER_WORDS + r"))?)"
    r"[ \t]+(?:is|was|ist|war|es|est|era|é|è|jest|är|lautet|это):?[ \t]+"
    r"(?P<run>" + _RUN_WORD + r"(?:[ \t]+" + _RUN_WORD + r"){3,5})"
    r"(?=[ \t]*+(?:[.,;:!?)\]\"'”’»]|\r?\n|$)"
    r"|[ \t]+(?:" + _RUN_ENDS + r")(?![\w-]))")

# Chinese, Japanese and Korean write the password word joined to the words around it: "路由器管理密码是 Rg7@pL!2q"
# ("the router's admin password is …"), "パスワードはRg7@pL!2qです", "비밀번호는 Rg7@pL!2q". Read without word edges.
_CJK_PASSWORD_WORDS = r"密码|密碼|パスワード|비밀번호"  # noqa: S105 (words to look for, not a password)
_CJK = r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]"
# Words for a login, and the plurals of the password words: context for a strongly shaped value (_strong_near_word).
_LOGIN_WORDS = (
    r"login|logins|log-in|credentials?|creds|логин|логина|учётка|учетка|zugangsdaten|anmeldedaten|credenciales"
    r"|identifiants|credenziali|credenciais"
)
_PASSWORD_PLURALS = (  # noqa: S105 (words to look for, not a password)
    r"passwords|passphrases|passcodes|passwörter|kennwörter|wachtwoorden|lösenorden|salasanat|mots de passe"  # noqa: S105
    r"|contraseñas|contrasenas|claves|senhas|hasła|haseł|hesla|hesel|şifreler|sifreler|lozinke|пароли|паролей|паролях"
    r"|паролями"
)
# A word that looks like a password rather than prose: 6 to 64 characters, a letter and a digit or symbol (a full stop
# or "!" only inside it: "again." ends a sentence). Lookaheads are bounded so a long run is never re-read from each start.
# The letter may be of any script (`Сосна-Ветер_4471` is as much a password as `Pine-Wind_4471`), but with no Latin
# letter `_ . - /` alone don't count: `как-нибудь` is a word.
_TOKEN_CHAR = r"[^\s\"'“”‘’«»`<>()\[\]{},;]"  # noqa: S105 (a character class)
_LETTER = r"[^\W\d_]"
_SHAPE_TEST = (rf"(?![=:@/.,\-–—])(?={_TOKEN_CHAR}{{6}})(?:(?={_TOKEN_CHAR}{{0,63}}[A-Za-z])"
               rf"(?={_TOKEN_CHAR}{{0,63}}(?:[\d#$%&*+/=@^_~-]|[.!?]{_TOKEN_CHAR}))"
               rf"|(?={_TOKEN_CHAR}{{0,63}}{_LETTER})(?={_TOKEN_CHAR}{{0,63}}(?:[\d#$%&*+=@^~]|[!?]{_TOKEN_CHAR})))")
_SHAPE_BODY = rf"{_TOKEN_CHAR}{{6,64}}(?!{_TOKEN_CHAR})"
_SECRET_SHAPED = _SHAPE_TEST + _SHAPE_BODY


# A password written in a sentence: as above, but `_ . - /` alone don't make a word a password (`gmail.com`,
# `user_table`, `src/main`); a digit or another symbol does.
_PROSE_SHAPE_TEST = (rf"(?![=:@/.,\-–—])(?={_TOKEN_CHAR}{{6}})(?={_TOKEN_CHAR}{{0,63}}{_LETTER})"
                     rf"(?={_TOKEN_CHAR}{{0,63}}(?:[\d#$%&*+=@^~]|[!?]{_TOKEN_CHAR}))")
_CONNECTOR = r"(?:[:=\-–—]|\b(?:is|was|are|to|of|ist|est|es|é|è|je|jest|это|—|är|er|on)\b)"


# A value after a joined CJK password word: printable ASCII only, so it ends at a space or where the CJK text goes on
# ("Rg7@pL!2q，写在便条上"). 密码 also means "cipher": an algorithm name as the whole value (`AES-256-GCM`, `SHA256`,
# `Ed25519`) is no value; a password that starts like one (`Sha1!ra2024`) still is.
_ASCII_TOKEN = r"[!-~]"  # noqa: S105 (a character class: printable ASCII, no space)
_CJK_VALUE = (rf"[\"'“‘「]?(?![=:@/.,\-])(?={_ASCII_TOKEN}{{6}})(?={_ASCII_TOKEN}{{0,63}}[A-Za-z])"
              rf"(?={_ASCII_TOKEN}{{0,63}}(?:[\d#$%&*+=@^~]|[!?]{_ASCII_TOKEN}))"
              r"(?!(?i:aes|sha|rsa|md5|3?des|sm[234]|hmac|ecdsa|ed25519|ecc|bcrypt|scrypt|argon2?|pbkdf2?|chacha20?)"
              r"(?i:[-_/]?(?:\d{1,4}|gcm|cbc|ctr|ecb|oaep|pss|sha\d*|id|v\d)){0,3}[.,;:!?)]*(?![!-~]))"
              r"(?!" + _NOT_A_VALUE + rf"){_ASCII_TOKEN}{{6,64}}(?!{_ASCII_TOKEN})")


def _prose_value() -> str:
    return _PROSE_SHAPE_TEST + r"(?!" + _NOT_A_VALUE + r")" + _SHAPE_BODY


def _secret_shaped_value() -> str:
    """A secret-shaped word that is no placeholder: the cheap shape test runs before _NOT_A_VALUE's ~60 choices,
    so the words of a sentence ("is", "a") are turned down at once. Same matches as (?!_NOT_A_VALUE)_SECRET_SHAPED."""
    return _SHAPE_TEST + r"(?!" + _NOT_A_VALUE + r")" + _SHAPE_BODY
_QUOTE_OPEN, _QUOTE_CLOSE = "\"'“‘«`", "\"'”’»`"
# One or two spaces may sit inside the quotes at both edges: 'pw: " c0ffee Bunny # 91 "', when a vendor's password has
# them. At one edge only, it is the gap between two quoted strings: `type="password" name="…"`.
_QUOTED_INNER = (r"(?!" + _NOT_A_VALUE + r")[^\s" + _QUOTE_CLOSE + r"()][^\n" + _QUOTE_CLOSE + r"()]{2,62}[^\s"
                 + _QUOTE_CLOSE + r"()]")
_QUOTED_VALUE = "[" + _QUOTE_OPEN + "](?:" + _QUOTED_INNER + "| {1,2}" + _QUOTED_INNER + " {1,2})[" + _QUOTE_CLOSE + "]"

_CARD_DASH = "\\-–—‐‑−"  # hyphen, en and em dash, U+2010, U+2011, minus sign
_CARD_SEP = r"(?:[ \t]{0,2}[." + _CARD_DASH + r"][ \t]{0,2}| )"

_SSN_LABEL = r"(?i:(?<![a-z0-9])(?:ssn|social[ \t_-]?security)(?:[ \t_-]?(?:number|num|no\.?|nr\.?))?(?![a-z0-9]))"
_SSN_SPACED = r"(?!000|666|9)\d{3}[ \t](?!00)\d{2}[ \t](?!0000)\d{4}(?!\w|[ \t.-]\d)"
_AWS_TEMPORARY_ID = (r"ASIA(?![A-Z]*\d*\b)[0-9A-Z]{16}\b|ASIA(?=[A-Z]*[2-7])[A-Z2-7]{16}\b"
                     r"|ASIA(?![A-Z]*(?:PACIFIC|SOUTH|NORTH|EAST|WEST|CENTR|REGION"
                     r"|AFRICA|ANTARCTI|EUROPE|OCEANIA|AMERICA|AUSTRALI))[A-Z]{16}\b")

# What stands for a password in a URL that a program fills in: `{password}`, `{{redis_password}}`, `${config.redis.password}`,
# `#{ENV['REDIS_PASSWORD']}`, `%(password)s`, `{0}`, `"+password+"`, `[password]`, `...`. A name with a digit in it counts
# only when it holds a password word, so a real password that happens to stand in brackets is still caught.
_FILLED_NAME = (r"(?:[a-z_.$\[\]()'\"-]{1,80}|(?=[a-z0-9_.$\[\]()'\"-]{0,80}(?:pass|pwd|secret|token))"
                r"[a-z0-9_.$\[\]()'\"-]{1,80})")
_FILLED_IN = (r"(?:[$#]?\{{1,2}(?:" + _FILLED_NAME + r"|\d)\}{1,2}|%\(" + _FILLED_NAME + r"\)s|\[[a-z_-]{1,80}\]|\.{3,}"
              r"|[\"'`][+.]" + _FILLED_NAME + r"[+.][\"'`])")

_BUILTIN = {
    # A match may start only where a run of address characters starts (and the run holds a letter or digit), so
    # each run is read once. The plain \b[\w.+-]+@… retried every position of a long run such as "a.a.a.…":
    # quadratic, about 2 s for 20 KB, enough for one request to stall the router. Same matches otherwise.
    "email": re.compile(r"(?<![\w.+-])(?=[.+-]*\w)[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    # A run of digit groups split by single spaces, or by a dash (en and em dashes too) or dot with up to one space or
    # tab on each side, as a spreadsheet cell may hold it ("3714 - 496353 - 98431"); _card_in checks the card-length
    # stretches in it.
    "card_number": re.compile(r"(?<!\w)(?<!\d[ .\-–—])(?<!\d[ \t.\-–—][ \t.\-–—])(?<!\d[ \t][.\-–—][ \t])"
                              r"\d+(?:" + _CARD_SEP + r"\d+)*(?!\w)"),
    # Upper or lower case (ASCII only); _iban_in then requires the mod-97 check digits, so a hex hash rarely passes.
    # Groups are split by one space, dot or dash, never a line break: the router hands the detectors one JSON
    # string per line, and a line-crossing match took the next word ("…9536⏎SWIFT") and then failed the check.
    "iban": re.compile(r"(?ia)\b[A-Z]{2}\d{2}(?:[ .-]?[A-Z0-9]{4}){2,7}(?:[ .-]?[A-Z0-9]{1,3})?\b"),
    # With dashes, or with spaces when its label stands beside it on the line ("SSN: 123 45 6789", "123 45 6789 is my SSN")
    # or ends with ":" or "=" on the line above.
    "us_ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"
                         r"|" + _SSN_LABEL + r"(?:[ \t]*+(?:is|was|[:=][ \t]*+\r?\n|[:=#\"'`*(|,-])){0,6}+[ \t]*+" + _SSN_SPACED +
                         r"|(?<![\w.-])(?<!\d[ \t])" + _SSN_SPACED + r"[ \t]{0,3}[,(]?[ \t]?(?:(?:is|was)[ \t])?(?:(?:my|his|her|their|the)[ \t])?"
                         + _SSN_LABEL),
    # A temporary AWS key id (ASIA) needs a letter after a digit, because ASIA is a word: "ASIAPACIFICREGIO2024".
    # One in base32 (A–Z and 2–7, so no year) may end in its digits, or hold none if it names no part of the world.
    "api_key": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|" + _AWS_TEMPORARY_ID +
        r"|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,}|xox[abeprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{30,}"
        r"|eyJ(?:(?!-eyJ[A-Za-z0-9_-]{8})[A-Za-z0-9_-]){8,}+\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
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
    # PEM ("RSA", "EC", "OPENSSH", "ENCRYPTED" …), PGP ("PGP PRIVATE KEY BLOCK") and PuTTY's .ppk format. A PEM or PGP
    # header counts unless prose goes on from it on its line (a lowercase word, a comma, full stop, question mark or
    # closing quote) and no key body (16 base64 characters, maybe quoted) starts a line after it. "My file begins
    # with -----BEGIN PRIVATE KEY----- and …" names the header and holds no key; `"-----BEGIN …-----",⏎"MIIE…"` is a key.
    "private_key": re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
        r"(?!(?=[ \t]*[`'\"”’»),.;:?!]|[ \t]+[a-z]{1,15}(?:[\s,.;:?!]|$))"
        r"(?![^\n]*\n[\s\"'`,]*[A-Za-z0-9+/]{16}))"
        r"|PuTTY-User-Key-File-\d+:|Private-Lines:\s*\d+"),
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
        # Between XML or HTML tags named for a password: `<password>…</password>` (Jenkins, Maven), `<dbPassword>`,
        # `<ADMINPWD>`, `<ns:db_pass>`, the value maybe on a line of its own or in CDATA. The name ends at the password
        # word, so `<passphraseRequired>false` is left alone; a bare "pass" needs `_ . : -` before it (not `<bypass>`).
        r"|<(?:[\w.:-]{0,40}(?:password|passwd|passphrase|passcode|pwd)|(?:[\w.:-]{0,40}[_.:-])?pass)"
        r"(?:[ \t][^<>\n]{0,80})?>\s*(?:<!\[CDATA\[)?[ \t]*"
        r"(?!" + _NOT_A_VALUE + "|" + _PLACEHOLDER_FORMS + r"\s*(?:\]\]>)?\s*</)[^<\s][^<\n]{2,127}?\s*(?:\]\]>)?\s*</"
    ),
    # A password in plain words or on a command line:
    "password_text": re.compile(
        # "the wifi password is Winter-2026!", "пароль от роутера: Zx7-kQ2m!vL", 'password “Fj2!kk 9Lp”',
        # "password Hx9!kd2". Up to eight words may sit between the word and the value; then an "is", colon or dash
        # must come before an unquoted value, so "reset my password on gmail.com?" or "hashes a password … in
        # user_table" is prose, not a password. Each word in between is taken whole (possessive, Python 3.11+): a value
        # never starts inside a word, and a long line of words is not re-split at every letter.
        # A quoted value right after a quoted word is no value: in `'PASSWORD': os.environ['…']` the quote after the
        # word closes the word's own quotes (pwq holds the quote before the word). A joined word (jw: `'db-password'`,
        # `'adminpasswort'`) may have its quote before the joined part, so a quoted value right after it is no value
        # either.
        r"(?i)(?:(?:(?<![\w-])(?>(?<=(?P<pwq>[\"'`“‘«]))|)|(?P<jw>(?<=[^\W_]-)))(?:" + _PASSWORD_WORDS + r")"
        r"|(?P<jc>(?<=[^\W\d_]{2}))(?:" + _COMPOUND_PASSWORD_WORDS + r"))(?![\w-])"
        r"(?:(?:[ \t]+[^\s:=]{1,24}+){0,8}?(?:[ \t]*+"
        + _CONNECTOR + r"[ \t]*+(?:" + _QUOTED_VALUE + "|" + _prose_value() + r")|[ \t]++" + _QUOTED_VALUE
        # An unquoted value with spaces in it, after a colon or "=": "Passwort: grüne Wiese - Moos_77". Up to three
        # words may come before the shaped one, which must then end the line: "Passwort: im Tresor, Eintrag db-2 bitte"
        # is prose.
        + r"|[ \t]*+[:=][ \t]*+(?:\S{1,24}+[ \t]++){1,3}(?![A-Za-z_][\w.-]*=)" + _prose_value()
        + r"(?=[ \t]*+(?:\r?\n|$))"
        + r"|(?(pwq)(?!)|(?(jw)(?!)|(?(jc)(?!)|" + _QUOTED_VALUE + "))))"
        + r"|[ \t]++" + _prose_value() + _PLAIN_RUN + ")"
        # mysql -uroot -pS3cret, sshpass -p S3cret, --password S3cret
        r"|(?<![\w-])(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^\n]{0,300}?[ \t]-p(?![ \t]|[\"']?\$)\S{3,}"
        # (not a variable, quoted or not: `sshpass -p "$PW"`)
        r"|(?i:\bsshpass[ \t]+-p[ \t]*[\"']?+(?!" + _NOT_A_VALUE + r")\S{3,}"
        r"|--password[ \t]+[\"']?+(?!" + _NOT_A_VALUE + r")\S{3,})"
        # curl -u svc:'S3cret', curl --user=svc:S3cret, HTTPie's http -a svc:S3cret (an empty or $VAR password is left
        # alone). The command starts a line or follows a space, pipe or `;`, so "https://…" is no HTTPie command.
        r"|(?i:(?:^|(?<=[\s;|&(]))(?:curl(?:[ \t][^\n]{0,300}?)?[ \t](?:-u|--user)|(?:http|https|xh)(?:[ \t][^\n]{0,300}?)?"
        r"[ \t](?:-a|--auth))(?:[ \t]+|=)?[\"']?[^\s:\"'$]{1,64}:[\"']?(?!" + _NOT_A_VALUE + r")[^\s\"']{3,})"
        # "the admin login is admin / ZetaRiver#2026_m", "creds: deploy / hunter22"
        r"|(?i:(?<![\w-])(?:" + _LOGIN_WORDS + r")(?![\w-])[^\n]{0,60}?(?<!\S)[\w.@+-]{2,40}[ \t]*/[ \t]*"
        + _prose_value() + r")"
        # Credentials in a URL: postgres://app:S3cret@db:5432, or with no user name, as Redis takes them:
        # redis://:S3cret@cache:6379 (a sample, `://:your_password@`, `://:token@`, is left alone,
        # and so is a name the program fills in, _FILLED_IN).
        r"|(?i:(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://"
        r"(?:[^/\s:@]+|(?!:(?:token|my[_-]?password|your[_-]?(?:\w{1,20}[_-])?(?:password|pass|token)|" + _FILLED_IN + r")@)):"
        r"(?!(?:password|passwd|pass|pwd|secret|changeme|x+|\*+|<[^>@]*>|\$\{?\w+\}?|\$\([\w.-]{1,80}\)|%\w+%)@)"
        r"[^/\s:@]{3,}@[\w.-]+)"
        # A CSV export whose header names a password column, followed by a row.
        # (Bounded: an unbounded line read from each "pass," of one long line is quadratic.)
        # The column may carry a prefix joined by `_ . -`: `login_password` (Bitwarden). Not by a space: a heading such
        # as "Reset your password" is no header. Padding before the name is bounded too: unbounded, each of the 400
        # starts re-read a long run of tabs (100 KB took 2.5 s).
        r"|(?im:^[^\n]{0,400}?(?<![^,;\t|\n])[ \t]{0,40}+\"?(?:[a-z0-9]{1,20}[_.-]){0,3}(?:password|passwd|pwd|pass)\"?[ \t]*"
        r"(?:[,;\t|]|$)[^\n]{0,400}\n"
        r"[^\n]{0,400}?[,;\t|])"
        # A CJK password word joined to the text around it, up to 12 CJK characters, then "is" or "set to" (是 为 為 成,
        # は が, 는 은 이 가) or a colon or "=", then a Latin value: "WiFi密码设置为 Lx8#qPw2", "密码:hunter22".
        r"|(?:" + _CJK_PASSWORD_WORDS + ")" + _CJK + r"{0,12}?(?:[是为為成はが는은이가][ \t]*+[:=]?|[ \t]*+[:=])[ \t]*+"
        + _CJK_VALUE
    ),
}

_URL_SAFE = str.maketrans("-_", "+/")

# More tokens with a prefix of their own. Each is searched only in a text that holds its prefix, so a long prompt
# pays for a few substring looks and not for one more branch at every word.
# Where a provider's page states the form: age (C2SP.org/age: the prefix and 58 Bech32 characters), Google refresh
# tokens (the example in the OAuth web server guide), Tailscale (tailscale.com/kb/1277/key-prefixes), RubyGems (the
# example in guides.rubygems.org/rubygems-org-api), and the prefixes, not the lengths, of GitLab
# (docs.gitlab.com/security/tokens) and Slack (docs.slack.dev/authentication/tokens). The rest follows open rule sets,
# several patterns closely: Gitleaks, Betterleaks, Microsoft Security Utilities (MIT), Nosey Parker and OSV-SCALIBR
# Veles (Apache-2.0); NOTICE carries what their licences ask for.
def _shape(pattern: str, *prefixes: str, name: str = "api_key", start: str = r"(?<![A-Za-z0-9_])") -> tuple:
    return name, prefixes, re.compile(start + "(?:" + pattern + ")")


# For a prefix that no identifier holds by chance, "_" before it counts as a boundary (`backup_pplx-…`).
_AFTER_UNDERSCORE = r"(?<![A-Za-z0-9])"
_SHAPES = (
    # Google: OAuth client secret, access token, refresh token (not part of a path or an address)
    _shape(r"GOCSPX-[A-Za-z0-9_-]{28,}", "GOCSPX-", start=_AFTER_UNDERSCORE),
    _shape(r"ya29\.(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{20,}", "ya29.", start=_AFTER_UNDERSCORE),
    # also as JSON writes it (1\/\/) and as a form body writes it (1%2F%2F)
    _shape(r"1(?://|\\/\\/|%2[Ff]%2[Ff])0?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{38,}", "1//", "1\\/\\/", "1%2F%2F", "1%2f%2f",
           start=r"(?<![A-Za-z0-9_/.\\-])"),
    _shape(_AWS_TEMPORARY_ID, "ASIA"),  # also in the forms above; the built-in pattern reads the plain ones
    # Slack: app-level, client and session, legacy and workflow tokens, workflow webhooks
    _shape(r"xapp-\d-[A-Z0-9]{6,}-\d{6,}-[A-Za-z0-9]{16,}|xapp-\d-[A-Z0-9]{100,}", "xapp-", start=_AFTER_UNDERSCORE),
    _shape(r"xo(?:xc|xo)-\d{6,}-[A-Za-z0-9-]{16,}|xoxd-[A-Za-z0-9%/+_=-]{40,}|xwfp-[A-Za-z0-9-]{20,}",
           "xoxc-", "xoxo-", "xoxd-", "xwfp-", start=_AFTER_UNDERSCORE),
    _shape(r"hooks\.slack\.com/(?:workflows|triggers)/[A-Za-z0-9+/]{43,}", "hooks.slack.com/"),
    _shape(r"discord(?:app)?\.com/api(?:/v\d{1,2})?/webhooks/\d{15,22}/[A-Za-z0-9_-]{50,}", "/webhooks/"),
    _shape(r"csk-[A-Za-z0-9]{40,}", "csk-"),  # Cerebras
    _shape(r"pplx-[A-Za-z0-9]{40,}", "pplx-", start=_AFTER_UNDERSCORE),  # Perplexity
    _shape(r"tvly-(?:[A-Za-z0-9]{2,8}-)?[A-Za-z0-9]{28,}", "tvly-", start=_AFTER_UNDERSCORE),  # Tavily
    _shape(r"fc-[a-f0-9]{32}(?![A-Za-z0-9])", "fc-", start=r"(?<![A-Za-z0-9_-])"),  # Firecrawl
    _shape(r"apify_api_[A-Za-z0-9]{34,}", "apify_api_", start=_AFTER_UNDERSCORE),
    _shape(r"nvapi-[A-Za-z0-9_-]{60,}", "nvapi-", start=_AFTER_UNDERSCORE),  # NVIDIA
    _shape(r"dckr_(?:pat|oat)_[A-Za-z0-9_-]{27,}", "dckr_", start=_AFTER_UNDERSCORE),  # Docker Hub
    _shape(r"tskey-(?:(?:auth|api|client|scim|webhook)-)?[A-Za-z0-9]{6,}-[A-Za-z0-9]{16,}", "tskey-", start=_AFTER_UNDERSCORE),  # Tailscale
    # Azure Storage: a new account key carries "+ASt" near its end; an older one is 88 base64 characters like any
    # SHA-512, so only after AccountKey=. Not Azurite's published development key.
    _shape(r"[A-Za-z0-9+/]{76}\+ASt[A-Za-z0-9+/]{5}[AQgw]==", "+ASt", start=r"(?<![A-Za-z0-9+/])"),
    _shape(r"(?i:account_?key)[\"']?[ \t]{0,3}[:=][ \t]{0,3}[\"']?(?!Eby8vdM02x)[A-Za-z0-9+/]{86}==",
           "ccountKey", "ccountkey", "CCOUNTKEY", "ccount_key", "CCOUNT_KEY"),
    _shape(r"AGE-SECRET-KEY-(?:PQ-)?1[QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L]{58,}", "AGE-SECRET-KEY-", name="private_key", start=_AFTER_UNDERSCORE),
    _shape(r"AKCp[A-Za-z0-9]{69,}|cmVmd[A-Za-z0-9]{59,}", "AKCp", "cmVmd"),  # JFrog Artifactory
    _shape(r"ABSK[A-Za-z0-9+/]{109,}", "ABSK"),  # Amazon Bedrock
    _shape(r"4b1d(?=[A-Za-z0-9]{0,37}[G-Zg-z])[A-Za-z0-9]{38}(?![A-Za-z0-9])", "4b1d"),  # ClickHouse Cloud
    _shape(r"(?i:clojars_)[a-z0-9]{60}", "CLOJARS_", "clojars_", start=_AFTER_UNDERSCORE),
    # GitLab's other token kinds
    _shape(r"gl(?:oas|ft|imt|agent|ffct|rtr|jsrt|wt|hcat)-[A-Za-z0-9_-]{20,}|GR1348941[A-Za-z0-9_-]{20,}",
           "gloas-", "glft-", "glimt-", "glagent-", "glffct-", "glrtr-", "gljsrt-", "glwt-", "glhcat-", "GR1348941"),
    _shape(r"_gitlab_session=[a-f0-9]{32}(?![A-Za-z0-9])", "_gitlab_session=", start=r"(?<![A-Za-z0-9])"),
    _shape(r"eyJrIjoi[A-Za-z0-9]{60,}|glc_[A-Za-z0-9+/]{32,}", "eyJrIjoi", "glc_", start=_AFTER_UNDERSCORE),  # Grafana
    _shape(r"ico-[A-Za-z0-9]{32}(?![A-Za-z0-9_-])", "ico-", start=r"(?<![A-Za-z0-9_-])"),  # Infracost
    _shape(r"API-(?=[A-Z]*\d)[A-Z0-9]{26,34}(?![A-Za-z0-9_-])", "API-", start=r"(?<![A-Za-z0-9_-])"),  # Octopus Deploy
    _shape(r"pscale_(?:oauth|tkn|pw)_[A-Za-z0-9_=.-]{32,}", "pscale_", start=_AFTER_UNDERSCORE),  # PlanetScale
    _shape(r"pnu_[A-Za-z0-9]{36}", "pnu_"),  # Prefect
    _shape(r"pul-[a-f0-9]{40}", "pul-"),  # Pulumi
    _shape(r"rdme_[a-z0-9]{70}", "rdme_", start=_AFTER_UNDERSCORE),  # ReadMe
    _shape(r"rubygems_[a-f0-9]{48}", "rubygems_", start=_AFTER_UNDERSCORE),
    _shape(r"tk-us-[A-Za-z0-9_-]{48}", "tk-us-", start=_AFTER_UNDERSCORE),  # Scalingo
    _shape(r"sntryu_[a-f0-9]{64}", "sntryu_", start=_AFTER_UNDERSCORE),  # Sentry user token
    _shape(r"sm_(?:aat|pat|sat)_[A-Za-z0-9]{16}(?![A-Za-z0-9_])", "sm_aat_", "sm_pat_", "sm_sat_"),  # SettleMint
)


# What a JSON string or a log writes before or instead of a character, a break inside a pasted token (also after a
# shell's "\"), and a run that may be Base64 (the lookbehind makes each run start once, so a long one is read once).
_ESCAPE = re.compile(r"(?<!\\)\\+([/\"'nrt])")
_BROKEN_TOKEN = re.compile(r"(?<=[A-Za-z0-9_.+/=-])\\?\r?\n[ \t]{0,8}(?=[A-Za-z0-9_.+/=-])")
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{24,}")


_ESCAPED = {"n": "\n", "r": "\r", "t": " "}
_ANSI = re.compile(r"(?:\x1b|(?<!\\)\\+(?:x1[bB]|u001[bB]|033|e))\[[0-9;]{0,20}m")


_CODE_ESCAPE = re.compile(r"(?<!\\)\\+(?:u00([0-9a-fA-F]{2})|x([0-9a-fA-F]{2}))")
_BASE64_BLOCK = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{40,}(?:\r?\n[ \t]{0,8}[A-Za-z0-9+/_-]{40,})*"
                           r"\r?\n[ \t]{0,8}[A-Za-z0-9+/_-]+")
_TOKEN_TAIL = re.compile(r"[A-Za-z0-9_.+/=-]*")


def _join_after_prefix(text: str) -> str:
    """Joins a broken line only after a piece that holds a token's prefix, and on while the token runs."""
    parts = _BROKEN_TOKEN.split(text)
    out, inside = [parts[0]], False
    for before, after in zip(parts, parts[1:], strict=False):
        tail = _TOKEN_TAIL.match(before[::-1][:200]).group()[::-1]
        inside = bool(_ANY_PREFIX.search(tail)) or (inside and len(tail) == len(before))
        out.append(after if inside else "\n" + after)
    return "".join(out)


def _shape_views(text: str) -> list[str]:
    """The text as the token shapes read it: as it stands, and where it differs, with escapes and URL encoding undone
    (`1\\/\\/…`, `x%3Dpplx-…`, a `\\n` before a token in a log), with broken lines joined, and what its Base64 holds."""
    views = [text]
    plain = _ANSI.sub(" ", text) if "[" in text else text
    if "\\" in plain:
        plain = _ESCAPE.sub(lambda m: _ESCAPED.get(m[1], m[1]), plain)
    if "\\" in plain:
        plain = _CODE_ESCAPE.sub(lambda m: chr(int(m[1] or m[2], 16)), plain)
    if "%" in plain:
        plain = urllib.parse.unquote(plain)
    if plain != text:
        views.append(plain)
    sources = [plain]
    if "\n" in plain and (joined := _BROKEN_TOKEN.sub("", plain)) != plain:
        views.append(joined)
        sources.append(joined)  # Base64 wrapped at 76 characters, as the `base64` command prints it
    if "\n" in plain:
        if _ANY_PREFIX.search(plain):
            views.append(_join_after_prefix(plain))
        sources.append("\n".join("".join(m[0].split()) for m in _BASE64_BLOCK.finditer(plain)))
    decoded = []
    for found in dict.fromkeys(m[0] for source in sources for m in _BASE64_RUN.finditer(source)):
        run = found[: len(found) - (len(found) % 4 == 1)]  # one character over a group of four encodes nothing
        decoded.append(base64.b64decode(run.translate(_URL_SAFE) + "=" * (-len(run) % 4)).decode("latin-1"))
    if decoded:
        views.append("\n".join(decoded))
    return views


_ANY_PREFIX = re.compile("|".join(re.escape(p) for _, prefixes, _ in _SHAPES for p in prefixes))


def _shape_hit(rx: re.Pattern, text: str) -> bool:
    return any(not _PLACEHOLDER_KEY.search(m.group()) for m in rx.finditer(text))


# The older kinds of key glued after "_" (`backup_ghp_…`), where `\b` sees no start of a word. Only prefixes that no
# name holds by chance, and where a name could run on (`_sk-`, `_hf_`) a digit is asked for. Not Mailgun's `key-`:
# `cache_key-<md5>` is an everyday name. Where a key may hold "_", the digit must come within 200 characters: a look to
# the end of the run from every "_" took seconds on a long run of such prefixes (a key of 35 has one, or it comes soon).
_GLUED_KEY = re.compile(
    r"(?<=_)(?:sk-(?:proj|ant|svcacct|or-v1)-(?=[A-Za-z_-]{0,199}\d)[A-Za-z0-9_-]{20,}|sk-(?=[A-Za-z]*\d)[A-Za-z0-9]{32,}"
    r"|AKIA(?=[A-Z]*\d)[0-9A-Z]{16}(?![A-Za-z0-9])|gh[pousr]_(?=[A-Za-z]*\d)[A-Za-z0-9]{36}"
    r"|github_pat_(?=[A-Za-z_]{0,199}\d)[A-Za-z0-9_]{40,}|AIza(?=[A-Za-z_-]{0,199}\d)[0-9A-Za-z_-]{35}"
    r"|xox[abeprs]-\d{6,}-[A-Za-z0-9-]{10,}|(?:(?:sk|rk|pk)_(?:live|test)|whsec)_(?=[A-Za-z]*\d)[A-Za-z0-9]{20,}"
    r"|hf_(?=[A-Za-z]*\d)[A-Za-z0-9]{30,}|glpat-(?=[A-Za-z_-]{0,199}\d)[A-Za-z0-9_-]{20,})"
)


_NAME_PREFIX = re.compile(r"[a-z]+[_-]")


def _list_of_names(key: str) -> bool:
    """Lines joined into what looks like a key, but short names one below the other: `hf_xet⏎transformers⏎protobuf`
    (only lowercase letters, which a random key of 20 letters or more almost never has), or `sk-101⏎sk-102⏎sk-103`
    (the prefix three times or more, never 20 characters apart, so whole keys below each other don't count)."""
    if re.fullmatch(r"[a-z_-]+", key):
        return True
    prefix = _NAME_PREFIX.match(key)
    items = key.split(prefix.group())[1:] if prefix else []
    return len(items) >= 3 and all(len(item) < 20 for item in items)


def _prefixed_key(rx: re.Pattern, text: str, sent: str = "") -> bool:
    """`sent`: the text as it came, when `text` is a view of it. A view may have joined lines, and a name of words
    that ends a line there (`sk-learn_pipeline_for_iris`) is still a name: the wrapped-key rules read it as sent."""
    names = None
    for m in rx.finditer(text):
        if _PLACEHOLDER_KEY.search(re.split(r"[\s:=\"']", m.group())[-1]) or _WORDS_AFTER_SK.match(m.group()):
            continue
        if _list_of_names(m.group()):
            continue
        if names is None:  # once, and only when something looks like a key
            names = tuple({n for n in _SK_AT_LINE_END.findall(sent) if _WORDS_AFTER_SK.match(n)})
        if not (names and m.group().startswith(names)):
            return True
    return False


# A key cut in two, its halves sent in two messages: the last run of token characters of one, the first of the next.
_HEAD = re.compile(r"[A-Za-z0-9_.+/=-]{0,200}")


def split_key(first: str, second: str) -> str:
    """The end of `first` and the start of `second` as one word, if a key with a prefix of its own lies across the
    two, else "". The halves are read nowhere else: each alone is too short to be a key."""
    tail = _HEAD.match(first.rstrip()[:-201:-1]).group()[::-1]
    head = _HEAD.match(second.lstrip()[:200]).group()
    # No such key is under 20 characters or without a digit: two words that meet ("done" + "Now") stop here, so a
    # long chat costs little.
    if not tail or not head or len(tail) + len(head) < 20 or not any(c.isdigit() for c in tail + head):
        return ""
    joined, seam = tail + head, len(tail)
    shapes = (rx for _, prefixes, rx in _SHAPES if any(p in joined for p in prefixes))
    for rx in (_BUILTIN["api_key"], _GLUED_KEY, *shapes):
        for m in rx.finditer(joined):
            if (m.start() < seam < m.end() and any(c.isdigit() for c in m.group())
                    and not _PLACEHOLDER_KEY.search(m.group()) and not _WORDS_AFTER_SK.match(m.group())):
                return joined
    return ""


# Any service: a long token labelled as a key, token or secret (`MAILGUN_KEY=…`, `"apiToken": "…"`,
# `Authorization: Bearer …`, "my API key is …"). Read as `api_key`. The label ends where a word ends and a space, colon
# or "=" follows it on the same line, so an identifier such as `tokenizer_v2_configuration` is no label; `_random_piece`
# then wants a piece that looks generated, not `auth_handler_2024_final`.
# The same labels in the other languages the password words cover: "usa la clave de API a5f5…", "clé d'API",
# "API-Schlüssel", "chiave segreta", "klucz API", "ключ API", "токен", "API anahtarı", with their plural and case
# forms ("claves", "klucza", "kľúča") and joined into an identifier (`clave_api=…`, `API_Schlüssel=…`).
_S = r"(?:[ \t]+|_)"
_CYR = r"[а-яёіїєґ]"
_KEY_LABELS_OTHER = (
    r"(?:clave|llave)s?(?:" + _S + r"(?:de" + _S + r"(?:la" + _S + r")?)?(?:api|acceso)|" + _S + r"secretas?)"  # Spanish
    r"|chaves?(?:" + _S + r"(?:d[ae]" + _S + r")?(?:api|acesso)|" + _S + r"secretas?)"  # Portuguese
    r"|token" + _S + r"d[ei]" + _S + r"(?:acceso|acesso|accesso)"  # Spanish, Portuguese, Italian
    r"|cl[ée]s?(?:" + _S + r"(?:d['’][ \t]*|de" + _S + r"l['’][ \t]*)?(?:api|acc[eè]s)|" + _S + r"secr[eè]tes?)"  # French
    r"|jeton(?:" + _S + r"d['’][ \t]*(?:acc[eè]s|api))?"
    r"|chiav[ei](?:" + _S + r"(?:dell['’][ \t]*|di" + _S + r"|d['’][ \t]*)?(?:api|accesso)|" + _S + r"segret[ae])"  # Italian
    r"|api[ _-]?schl(?:ü|ue|u)ssel|(?:zugangs|zugriffs)(?:schl(?:ü|ue|u)ssel|token)"  # German
    r"|geheimer" + _S + r"schl(?:ü|ue|u)ssel"
    r"|api[ _-]?sleutel|geheime" + _S + r"sleutel|toegangs(?:sleutel|token)"  # Dutch
    r"|api[ _-]?(?:nyckel|nøkkel|nøgle|avain|kulcs)\w*"  # Swedish, Norwegian, Danish, Finnish, Hungarian
    r"|klucz(?:a|em|u|e|y|om)?" + _S + r"(?:api|dost[eę]pu|tajny)|tajn\w{1,3}" + _S + r"klucz\w{0,3}"  # Polish
    r"|token\w{0,2}" + _S + r"dost[eę]pu"
    r"|k[lľ][iíúu][čc]\w{0,3}" + _S + r"(?:k" + _S + r")?api|api" + _S + r"k[lľ][iíúu][čc]"  # Czech, Slovak
    r"|klju[čc]\w{0,3}" + _S + r"(?:za" + _S + r")?api|api" + _S + r"klju[čc]"  # Serbian, Croatian
    r"|кључ\w{0,3}" + _S + r"(?:за" + _S + r")?(?:api|апи)|(?:api|апи)" + _S + r"кључ"
    r"|(?:api|апи|апі)[ _-]?ключ" + _CYR + r"*|ключ" + _CYR + r"*" + _S + r"(?:(?:от|для|к|до)" + _S + r")?"  # Russian, Ukrainian
    r"(?:api|апи|апі|доступа|доступу)|секретн" + _CYR + r"+" + _S + r"ключ" + _CYR + r"*|токен" + _CYR + r"*"
    r"|api" + _S + r"anahtar\w*|gizli" + _S + r"anahtar\w*"  # Turkish
    r"|cheia?" + _S + r"(?:api|secret[ăa])"  # Romanian
    r"|kunci" + _S + r"api|khóa" + _S + r"api"  # Indonesian, Vietnamese
)
# "is" in those languages, as `_CONNECTOR` has them, and "reads" (German "lautet", Turkish "şudur").
_KEY_IS = r"(?:is|was|es|est|ist|é|è|era|war|jest|to|je|это|är|er|on|lautet|şudur|budur)"
# The value may sit in quotes of any kind, guillemets, CJK corner brackets, backticks, square brackets or Markdown bold
# (`„…“`, `« … »`, `「…」`, `` `…` ``, `**…**`). Spaces are read possessively: the label's own spaces never re-split.
_KEY_VALUE = (
    r"[ \t]*+(?:(?:[\"'“”„‘’‚«»‹›`「『\[]|\*\*?)[ \t]?)?(?!" + _NOT_A_VALUE + r")"
    r"(?![0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
    r"(?=[A-Za-z0-9_./+=-]{0,199}\d)(?=[A-Za-z0-9_./+=-]{0,199}[A-Za-z])([A-Za-z0-9][A-Za-z0-9_./+=-]{19,})"
    r"(?![A-Za-z0-9_./+=-])"
)
_LABELLED_KEY = re.compile(
    r"(?i)(?<![\w.-])(?:[\w.-]*?(?:api[_ -]?key|apikey|access[_ -]?key|secret[_ -]?key|private[_ -]?key|_key|-key"
    r"|token|secret|credential|auth|bearer|signing[_ -]?key|client[_ -]?secret|webhook)s?|(?:[\w.-]*?[_.-])?(?:"
    + _KEY_LABELS_OTHER + r"))(?![\w.-])[\"']?"
    r"(?:[ \t]*+[:=](?:[ \t]*+\r?\n)?|[ \t]++" + _KEY_IS + r"\b[ \t]*+[:=]?|[ \t]++(?:bearer|token)\b|[ \t]*+[—–][ \t]|[ \t]++-[ \t]"
    r"|(?=[ \t]))" + _KEY_VALUE
)
# Chinese, Japanese and Korean labels join the words around them ("请用API密钥a5f5…", "APIキーは…"): read without word
# edges, then "is" (是 为 為 は が 는 은 이 가), a colon or "=", both, or nothing, then the same value. キー and 키 alone
# mean any key, so only after "API"; 令牌 トークン 토큰 are "token".
_CJK_LABELLED_KEY = re.compile(
    r"(?i)(?:(?:api[ \t]?)?(?:密钥|密鑰|秘钥|秘鑰)|api[ \t]?(?:キー|키)|アクセスキー|액세스[ \t]?키|令牌|トークン|토큰)"
    r"[ \t]*+(?:[是为為はが는은이가][ \t]*+)?(?:[:=：][ \t]*+)?" + _KEY_VALUE
)
# "key" alone as the label ("I'm testing the API with this key: waV5…", "key = …"): the word is everyday (a primary
# key, a cache key, the Esc key), so the value must look generated (_generated_key) and hold no dot (a file, an
# attribute, a translation id), and a word before "key" that names a key holding no secret (`public key`,
# `object key`, `sort key`) rules it out.
_BARE_KEY = re.compile(
    r"(?i)(?<![\w.-])keys?(?![\w.-])[\"']?(?:[ \t]*+[:=](?:[ \t]*+\r?\n)?|[ \t]++(?:is|was)\b[ \t]*+[:=]?|[ \t]*+[—–][ \t]|[ \t]++-[ \t]"
    r"|(?=[ \t]))[ \t]*+(?:(?:[\"'“”„‘’‚«»‹›`「『\[]|\*\*?)[ \t]?)?([A-Za-z0-9][A-Za-z0-9_+/=-]{19,199})"
    r"(?![A-Za-z0-9_/+=-])(?!\.\w)"
)
_NOT_SECRET_KEYS = frozenset(
    "public pub host primary foreign sort partition cache composite unique lookup translation i18n idempotency object "
    "s3 dictionary dict map hash row index music piano hot license licence product registry gpg pgp ssh".split())
_WORD_BEFORE_KEY = re.compile(r"([\w-]+)[ \t]+$")


_NAME_PART = re.compile(r"^[a-z]{3,}|[A-Z][a-z]{2,}|\d{4,}|[-_]")


def _generated_key(value: str) -> bool:
    """Upper and lower case letters and two or more digits, and under 45% of it made of what names are made of:
    words with a vowel (capitalised, or lower case at the start), runs of 4 or more digits (a year, a date) and
    `-` `_`. `waV5jq5Dp9fACvwh3JWr` qualifies, as do 96–99% of random keys of 20 to 40 characters (simulated);
    `enableNewCheckoutFlow2V2` (88%), `Order_2024_Q3_Report_Final_v2` (86%), `getUserById2Name3Fn4` (55%) and
    `IMG_20240315_Aa1_Bb2` don't."""
    if not (any(c.islower() for c in value) and any(c.isupper() for c in value) and sum(c.isdigit() for c in value) >= 2):
        return False
    named = sum(len(p) for p in (m.group() for m in _NAME_PART.finditer(value))
                if not p.isalpha() or re.search("[aeiouy]", p))
    return named < 0.45 * len(value)


def _bare_key(text: str, m: re.Match) -> bool:
    before = _WORD_BEFORE_KEY.search(text, max(0, m.start() - 40), m.start())
    return (_generated_key(m.group(1)) and not _PLACEHOLDER_KEY.search(m.group(1))
            and not (before and before.group(1).lower() in _NOT_SECRET_KEYS))


_PIECE = re.compile(r"[^_./+=-]+")


def _random_piece(value: str) -> bool:
    """A piece of 8 or more characters, between `_ . / + = -`, with a letter and a digit: `a8Fk29xQ…`, a hex string.
    Words joined into an identifier (`handler_2024_final`, `tokens_v2`) have none."""
    return any(len(p) >= 8 and not p.isalpha() and not p.isdigit() for p in _PIECE.findall(value))


# `sk-` then only lowercase words: a package or file name such as `sk-learn_pipeline_for_iris`, not an OpenAI key
# (those mix case and digits; `sk-ant-` and `sk-proj-` keys keep their own prefix).
_SK_AT_LINE_END = re.compile(r"(?<![A-Za-z0-9_-])sk-[a-z_-]+(?=[ \t]*\r?\n)")
_WORDS_AFTER_SK = re.compile(r"sk-(?!ant-|proj-|svcacct-|admin-)[a-z_-]+$")

# A key with a service prefix wrapped onto the next line, with or without indentation ("rk_live_51Hx…⏎    q8Zk…"):
# joined, it must still look like a key (_wrapped_key_ok).
_KEY_PREFIX = (r"(?<![A-Za-z0-9_-])(?:sk-ant-|sk-|(?:sk|rk|pk)_(?:live|test)_|whsec_|gh[pousr]_|github_pat_|xox[abeprs]-"
               r"|AIza|hf_|glpat-|npm_|pypi-|gsk_|xai-|r8_|lin_api_|AKIA|SG\.|\d{8,10}:AA)")
# A Twilio account SID ("AC" and 32 hex digits) names an account; its auth token (32 hex digits, no prefix) is the
# secret, often passed right next to it: `Client("AC…", "…")`. Either alone is left to the other rules (a SID in a
# log, an MD5 hash); the two in one text are a key.
_TWILIO_SID = re.compile(r"(?<![A-Za-z0-9])AC[0-9a-f]{32}(?![A-Za-z0-9])")
_HEX32 = re.compile(r"(?<![A-Za-z0-9])(?=[0-9]*[a-fA-F])(?=[a-fA-F]*[0-9])[0-9a-fA-F]{32}(?![A-Za-z0-9])")


def _twilio_pair(text: str) -> bool:
    """A SID and a token (letters and digits, as a random one has) within 200 characters of each other. A SID is a run
    of 34 hex-alphabet characters ("A" and "C" are hex), so a token is never inside one. Each pattern is run once
    over the text, so a long run of SID-shaped text stays linear."""
    tokens = [m.start() for m in _HEX32.finditer(text)]
    return any(bisect.bisect_left(tokens, m.start() - 232) < bisect.bisect_right(tokens, m.end() + 200)
               for m in _TWILIO_SID.finditer(text)) if tokens else False


_WRAPPED_KEY = re.compile(_KEY_PREFIX + r"[A-Za-z0-9_.-]{8,200}[ \t]*\r?\n[ \t]*[A-Za-z0-9_.-]{8,200}")
# The same, with a short piece on either line ("6676700453:AAYHUSw0O⏎Sf-FksRy…", 7 characters after the prefix): joined,
# the two lines must make a whole key of its service that goes on past the first line (_wrapped_whole_ok).
_WRAPPED_SHORT = re.compile(_KEY_PREFIX + r"[A-Za-z0-9_.-]{0,200}[ \t]*\r?\n[ \t]*[A-Za-z0-9_.-]{1,200}")


def _wrapped_whole_ok(match: str) -> bool:
    first = match.split("\n", 1)[0].strip()
    m = _BUILTIN["api_key"].match(re.sub(r"\s", "", match))
    return bool(m and m.end() > len(first) and _wrapped_key_ok(m.group()))


# The same keys split by spaces, as a terminal or a PDF breaks them: "npm_6XbC Hq3Lw P0zYd…", or into pieces of six
# whose last is shorter ("AIzaQ1 …Lm4kTq x7p"). Joined, the pieces must make a whole key that goes on past the first
# piece (_split_key_ok).
_SPLIT_KEY = re.compile(_KEY_PREFIX + r"[A-Za-z0-9_.-]{0,200}(?:[ \t]{1,3}[A-Za-z0-9_.-]{1,200}){1,16}")
# A piece that looks generated, not a word: a digit, or a capital after its first letter (`Hq3Lw`, `GqOMwE`; not `Then`).
_GENERATED = re.compile(r"\d|.[A-Z]")


def _split_key_ok(match: str) -> bool:
    first, *rest = match.split()
    key = first
    for piece in rest:
        if not _GENERATED.search(piece):
            # A short piece with no digit or inner capital ("…Lm4kTq xvp.") ends the key only if it completes it: the
            # key wasn't whole before and is whole up to the piece's last character, a full stop or dash after it aside.
            # A plain word that happens to complete a nearly whole key ("…e3FgUj the") is read as its end: kept local.
            piece = piece.rstrip(".-")
            m = _BUILTIN["api_key"].match(key + piece)
            if len(piece) <= 5 and not _BUILTIN["api_key"].match(key) and m and m.end() == len(key + piece):
                key += piece
            break
        key += piece
    m = _BUILTIN["api_key"].match(key)
    return bool(m and m.end() > len(first) and _wrapped_key_ok(m.group()))


# An AWS access key id typed in groups, as read off a screenshot or a form: "AKIA HCLU UXDI KTJD KOTN", lowercased,
# split by dashes, commas, slashes or one group per line, the prefix joined to the first group ("AKIAHCLU UXDI …"), or in
# groups of five. It has 20 characters, too short for the split-key rule (24 or more), and may hold no digit, so it is
# matched on its own form (_aws_groups_ok).
_AWS_SEP = r"(?:[ \t]{0,3}(?:\r?\n|[,/_:.\-–—])[ \t]{0,3}|[ \t]{1,3})"
_AWS_ID_GROUPS = re.compile(r"(?i)(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{0,16}(?:" + _AWS_SEP + r"[0-9A-Z]{1,16}){0,8}")


def _aws_groups_ok(match: str) -> bool:
    """The prefix and 16 more characters, split at least once, ending where a group ends; the groups between the first
    and the last of one size (3 or more), the last no longer; one case throughout. With no digit, as some ids have,
    the groups must be the usual four of four and one must have no vowel: "ASIA OVER THIS YEAR WILL" is all-caps
    prose, "AKIA QZTT WRMM PLKD XNVB" is not."""
    groups, total = [], 0
    for g in re.split(_AWS_SEP, match):
        groups.append(g)
        total += len(g)
        if total >= 20:
            break
    key = "".join(groups)
    if total != 20 or len(groups) < 2 or not (key.isupper() or key.islower()) or _PLACEHOLDER_KEY.search(key):
        return False
    sizes = [len(g) for g in groups]
    middle = set(sizes[1:-1])
    if middle and (len(middle) > 1 or min(middle) < 3 or sizes[-1] > sizes[1]):
        return False
    if any(c.isdigit() for c in key[4:]):
        return True
    return sizes == [4, 4, 4, 4, 4] and any(not set(g.upper()) & set("AEIOUY") for g in groups[1:])


def _wrapped_key_ok(match: str) -> bool:
    key = re.sub(r"\s", "", match)
    return len(key) >= 24 and _random_piece(key) and not _PLACEHOLDER_KEY.search(key)


# An address spelled with a space between every character: "a n a . k @ c o r p . e x a m p l e".
_SPACED_RUN = re.compile(r"(?<!\S)(?:\S ){5,200}\S(?!\S)")

_WORD_BEFORE = re.compile(r"(\S+) ?$")
_WORD_AFTER = re.compile(r" ?(\S+)")


def _spaced_email(text: str) -> bool:
    """An address with a space between every character, on one side of the "@" or both: "i n e s . v @ mail.pt" as
    OCR gives it, "ines.v@ m a i l . p t". A spaced run that ends in "@" takes the word after it; one that follows a
    word ending in "@" takes that word."""
    rx = _BUILTIN["email"]
    for m in _SPACED_RUN.finditer(text):
        joined = m.group().replace(" ", "")
        if joined.endswith("@") and (after := _WORD_AFTER.match(text, m.end(), m.end() + 120)):
            joined += after.group(1)
        if (before := _WORD_BEFORE.search(text, max(0, m.start() - 120), m.start())) and before.group(1).endswith("@"):
            joined = before.group(1) + joined
        if "@" in joined and any(_email_ok(e.group()) for e in rx.finditer(joined)):
            return True
    return False


# An address with a space or two around its "@" or its dots: "Daniil.Petrov @ Yandex . ru", "ana @gmail.com",
# "ivo.k@ mail . rs". A match starts only where the local part starts (never after a dot), and every run is read
# possessively, so a long run of "a . a . a" is read once. _gapped_email_ok then decides.
_GAPPED_EMAIL = re.compile(r"(?<![\w.+-])(?<!\.[ \t])(?<!\.[ \t]{2})[\w+-]++(?:[ \t]?\.[ \t]?[\w+-]++)*+"
                           r"[ \t]{0,2}@[ \t]{0,2}[\w-]++(?:[ \t]{0,2}\.[ \t]{0,2}[\w-]++)++")
_GAP_CHECK = re.compile(r"[ \t]@|@[ \t]|@[\w-]+(?:\.[\w-]+)*[ \t]{1,2}\.|@[\w.-]+\.[ \t]")  # cheap: run only where found
# The last part must be a top-level domain people use (_COMMON_TLDS; "x @ w . sum()", "Meet @ Starbucks . Then" end
# in none) and, after a dot with a space behind it and none before it, in lower case ("Lunch @ noon. It was fun" ends
# a sentence). The local part must show it names someone: a dot, "_", "+", "-" or a digit with its letters
# ("marta.k", "ivan84"); a lone word or number needs a mail host as the domain ("ana @gmail.com", "79161234567 @
# mail . ru"), so "Find us @ example.com", "look @ this . is", "Follow @twitter.com" and "numpy @ pkg.dev" stay.
_COMMON_TLDS = frozenset(
    "com net org edu gov mil int info biz name pro mobi app dev io ai co me tv cc xyz online site tech email cloud "
    "shop store live news blog eu uk de fr es it nl be ch at se no dk fi pl cz sk hu ro bg gr pt ie is ee lv lt si hr "
    "rs ba mk al md ua by ru kz uz ge am az tr il ae sa qa eg ma za ng ke in pk bd lk cn hk tw jp kr sg my id th vn ph "
    "au nz ca us mx br ar cl pe uy su рф рус срб укр бел мкд қаз".split())
_MAIL_HOSTS = frozenset(
    "gmail googlemail yandex ya mail rambler bk outlook hotmail yahoo ymail aol icloud proton protonmail gmx posteo "
    "tutanota tuta zoho fastmail yopmail qq 163 126 naver hanmail daum seznam wp onet interia libero laposte abv ukr "
    "eunet sbb posta".split())


def _gapped_email_ok(match: str) -> bool:
    """See the comment above. Parts are dropped from the end while the last fails ("ana @ mail.rs. Then" ends at
    "rs"); only the first six parts of the domain are read, so a long run of "bb. bb. " costs one pass."""
    local, _, domain = match.partition("@")
    local = local.strip()
    named = bool(re.search(r"[^\W\d_]", local) and re.search(r"[._+\-\d]", local))
    if not (named or local.isalpha() or (local.isdigit() and len(local) >= 5)):
        return False
    parts = re.split(r"([ \t]*\.[ \t]*)", domain.strip(), maxsplit=10)  # label, dot, label, ...
    host = parts[0].lower()
    if host == "www" or not (named or host in _MAIL_HOSTS):
        return False
    for k in range(len(parts), 2, -2):
        tld, dot = parts[k - 1], parts[k - 2]
        if (2 <= len(tld) <= 24 and tld.isalpha() and tld.lower() in _COMMON_TLDS
                and (tld.islower() or tld.isupper() or tld.istitle())
                and (tld.islower() or dot[-1:] not in " \t" or dot[:1] in " \t")):
            return True
    return False


# Characters with no width that can sit inside a key or a card number without showing: dropped before scanning. Also
# the direction marks and embeddings that text copied from a right-to-left page or a chat app carries, the combining
# grapheme joiner and the variation selectors.
_INVISIBLE = dict.fromkeys([*map(ord, "\u00ad\u034f\u061c\u180e\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063"
                                     "\u2064\ufeff"),
                            *range(0x202A, 0x202F), *range(0x2066, 0x206A), *range(0xFE00, 0xFE10)])


# The hyphens editors and models type for "-": U+2010 (which NFKC also makes of the non-breaking U+2011) and the minus
# sign anywhere, the en dash only between letters or digits, as it has a use of its own between words.
_HYPHENS = str.maketrans({"\u2010": "-", "\u2212": "-"})
_EN_DASH_INSIDE = re.compile(r"(?<=[^\W_])\u2013(?=[^\W_])")
_MARKDOWN_ESCAPE = re.compile(r"\\([_*.\-])")
_BROKEN_AFTER_DASH = re.compile(r"(?<=\w)-[ \t]*\r?\n[ \t]*(?=\w)")
# An address wrapped right after its "@": "ana.figueiredo@⏎clinic-sol.com.br". (Not before the "@": "pass⏎@app.get" is
# Python, a statement and a decorator.)
_BROKEN_AFTER_AT = re.compile(r"(?<=\w@)[ \t]*\r?\n[ \t]*(?=[\w-]+\.\w)")
# A card number wrapped over a line: 8 or more digits in groups on the first line, starting as cards do (2–6), the
# rest on the next. Joined with the first line's separator, the run must still pass _card_in, so a column of years or
# ports ("2021⏎2022⏎…", 4 digits a line) or of plain ids ("12345678⏎12345") is never joined.
_LINE_JOIN = r"[ \t]*(?:[" + _CARD_DASH + r"][ \t]*)?(?:\r?\n[ \t]*){1,2}(?:[" + _CARD_DASH + r"][ \t]*)?"
_DIGIT_BREAK = re.compile(r"\d" + _LINE_JOIN + r"\d")  # cheap: the line rules run only where this is found
_WRAPPED_DIGITS = re.compile(r"(?<![\w.-])[2-6]\d*[ .-]\d(?:[ .-]?\d){1,17}[ \t]*\r?\n[ \t]*\d(?:[ .-]?\d){1,14}(?![\w-])")
# A card number with a group or two of digits per line, as a PDF gives it: "3528⏎3670⏎8467⏎3375". Only a line that
# holds nothing else lets the run go on to the next (one blank line between is allowed, as a double-spaced paste
# gives), so the last line may end in a word. Numbers before the card that aren't 4-digit groups ("total 100 3528⏎…",
# a list number on the line above) are dropped. What is left must pass _card_in and start the way card numbers do
# (_ISSUER). The run takes the whole column, so a column of years, ports or ids is left alone: it is too long for a
# card, or it starts like none.
# Within a line the groups may be split as on one line (_CARD_SEP: "2204 - 3249⏎2705 - 6691"), and the dash may
# stay at the break ("2204 - 3249 -⏎2705 - 6691"). A column of ranges ("ports 5000 - 5100⏎6000 - 6100") is left alone.
_CARD_LINES = re.compile(r"(?<![\w.,-])\d{1,8}(?:" + _CARD_SEP + r"\d{1,8}){0,4}"
                         r"(?:" + _LINE_JOIN + r"\d{1,8}(?:" + _CARD_SEP + r"\d{1,8}){0,4}(?![\w" + _CARD_DASH + r"])(?![.,]\d))+")
_RANGE_LINE = re.compile(r"(\d{2,4})[ \t]*[" + _CARD_DASH + r"][ \t]*(\d{2,4})")
# Visa 4; Mastercard 51–55, 2221–2720; Mir 2200–2204; Amex 34, 37; Diners 300–305, 3095, 36, 38, 39; JCB 3528–3589
# and its old 3088–3159 and 3337–3349 ranges (a little wider here); Discover, UnionPay, Maestro, RuPay 5, 6, 81, 82;
# DinaCard 9891; Troy 9792.
_ISSUER = re.compile(r"(?:[4-6]|2(?:20[0-4]|22[1-9]|2[3-9]|[3-6]|7[01]|720)|3(?:0[0-589]|1[0-25]|3[34]|[4-9])|8[12]|9891|9792)")


# A whole row of digit groups on one line, at least one gap wider than a space ("4111  1111  1111  1111", or tabs).
# What follows the row is checked after the match: as a lookahead it made every number of a long row ending "14ms"
# start the search again, and 80 KB took half a minute.
_WIDE_ROW = re.compile(r"(?<![\w.,-])\d++(?:[ \t]++\d++)++")
_ROW_RUNS_ON = re.compile(r"[.,-]?\w")
_WIDE_CARD = {(4, 4, 4, 4), (4, 4, 4, 4, 1), (4, 4, 4, 4, 2), (4, 4, 4, 4, 3), (4, 6, 5), (4, 6, 4)}
_TABLE_ROW = re.compile(r"(?<![\d.,])\d[\d.,]*+(?:[ \t]++\d[\d.,]*+){3}")


def _wide_row_is_card(row: str) -> bool:
    groups = row.split()
    digits = "".join(groups)
    return tuple(map(len, groups)) in _WIDE_CARD and bool(_ISSUER.match(digits)) and _luhn_ok(digits)


def _wide_card(text: str, m: re.Match) -> bool:
    """A card number with wide gaps. A table row of four 4-digit numbers passes the checksum one time in ten, so a row
    with another row of numbers on the next line, above or below, that is no card itself is left alone."""
    if _ROW_RUNS_ON.match(text, m.end()) or m.group().count(" ") == len(m.group().split()) - 1:  # one space each: not wide
        return False
    if not _wide_row_is_card(m.group()) or _imei(text, m.start(), m.group()):
        return False
    above = text[max(0, m.start() - 200):m.start()].split("\n")[-2:-1]
    below = text[m.end():m.end() + 200].split("\n")[1:2]
    return not any((row := _TABLE_ROW.search(line)) and not _wide_row_is_card(row.group()) for line in above + below)


def _lines_card(text: str, m: re.Match) -> bool:
    ranges = [_RANGE_LINE.fullmatch(line.strip()) for line in m.group().splitlines() if line.strip()]
    if all(r and r[1][0] == r[2][0] and int(r[2]) > int(r[1]) for r in ranges):
        return False  # each line from a number to a larger one with the same first digit
    joined = " ".join(re.findall(r"\d+", m.group()))  # one separator for all, as lines may differ ("4 4⏎4 - 4")
    return any(_ISSUER.match(card) and not _imei(text, m.start(), card) for card in _cards(joined))


# Digits each split by one to three spaces, as a card number is read out or pasted from a form: "4 1 1 1  1 1 1 1 …".


_SPACED_DIGITS = re.compile(r"(?<!\d)(?<!\d )(?<!\d  )(?<!\d   )\d(?: {1,3}\d){12,18}(?!\d)(?! {1,3}\d)")
# A key that only shows where one goes: AKIAXXXXXXXXXXXXXXXX, sk-xxxxxxxxxxxxxxxxxxxxxxxx, "<your key>".
# AKIAIOSFODNN7EXAMPLE and the other keys AWS's documentation shows; `sample_key_1234…`.
_PLACEHOLDER_KEY = re.compile(r"(?i)(.)\1{7}|your|redacted|placeholder|sample|replace[_-]?me|change[_-]?me"
                              r"|(?-i:EXAMPLE(?:KEY)?$)")


def _scan_form(text: str) -> str:
    """What the detectors read: NFKC (a no-break space becomes a space, a full-width ＠ or digit the ASCII one) without
    invisible characters, so text copied from a web page or a PDF is read as it looks."""
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).translate(_HYPHENS)
    text = _EN_DASH_INSIDE.sub("-", text)
    text = _MARKDOWN_ESCAPE.sub(r"\1", text)  # sk\_live\_… as Markdown escapes it
    text = _BROKEN_AFTER_AT.sub("", text)
    return _BROKEN_AFTER_DASH.sub("-", text)  # an address or number wrapped after a dash: "brandt-⏎logistik.de"


def _wrapped_card(match: str) -> bool:
    first, rest = re.split(r"[ \t]*\r?\n[ \t]*", match, maxsplit=1)
    sep = next((c for c in first if not c.isdigit()), "")
    joined = first + sep + rest
    return sum(c.isdigit() for c in first) >= 8 and 13 <= sum(c.isdigit() for c in joined) <= 19 and _card_in(joined)


# A password written with no label next to it: "пароль от роутера Zr7!mKq2vP, логин admin", "mi correo del banco usa
# Lemon-Anvil-3308!" two sentences after "contraseñas". Only a strongly shaped value counts (_strong_password), within
# 160 characters after or 60 before a password or login word, on its line.
# The CJK words have no word edges (see _CJK_PASSWORD_WORDS). As with the Latin words, a strong word near one counts,
# even in a sentence that only talks about passwords ("忘记密码请访问 Reset#Page9x": kept local, like "forgot password?
# visit Reset#Page9x").
_CONTEXT_WORD = re.compile(
    r"(?i)(?:(?:(?<![\w-])|(?<=[^\W_]-))(?:" + _PASSWORD_PLURALS + "|" + _PASSWORD_WORDS + "|" + _LOGIN_WORDS + r")"
    r"|(?<=[^\W\d_]{2})(?:" + _COMPOUND_PASSWORD_WORDS + r"))(?![\w-])"
    r"|" + _CJK_PASSWORD_WORDS)
_WORD = re.compile(r"\S+")
_EMAIL_SHAPED = re.compile(r"\w@[\w-]+\.\w")


def _strong_password(word: str) -> bool:
    """8–64 characters with an upper- and a lower-case letter, a digit and a symbol other than `_ . - /`: `Zr7!mKq2vP`,
    `Lemon-Anvil-3308!`. Not `gmail.com`, `server01`, `iPhone15`, `user_table`, an address, a URL or path (`/login?a=1`,
    `~/src/v2`), a version (`v2.0+rc1`), `min_len=12` or a word in brackets."""
    word = word.strip(",.;:)?»”’\"'").lstrip("(«“‘\"'")
    if not 8 <= len(word) <= 64 or re.search(r"[\"'`<>()\[\]{},;]|://|^[/~.]|[?&]\w+=", word):
        return False
    if re.match(r"[A-Za-z_][\w.-]*=", word) or _EMAIL_SHAPED.search(word):
        return False
    return (any(c.isupper() for c in word) and any(c.islower() for c in word) and any(c.isdigit() for c in word)
            and any(c in "!#$%&*+=?@^~" for c in word) and not re.fullmatch(_NOT_A_VALUE, word))


def _strong_near_word(text: str) -> bool:
    spans: list[list[int]] = []
    for m in _CONTEXT_WORD.finditer(text):
        low = max(m.start() - 60, 0)  # only this far back: a search to the text's start made long texts slow
        a = max(text.rfind("\n", low, m.start()) + 1, low)
        b = m.end() + 160
        nl = text.find("\n", m.end(), b)
        b = nl if nl >= 0 else min(b, len(text))
        if spans and a <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], b)  # overlapping windows are read once
        else:
            spans.append([a, b])
    return any(_strong_password(w.group()) for a, b in spans for w in _WORD.finditer(text, a, b))


# A password word alone at the end of its line with a colon or "=", the value on the next line or one or two blank lines
# down: "Contraseña:⏎⏎   Blue Falcon Lamp 1987". Up to three words may come before the word ("WiFi password:", "The
# password"), a prefix may be joined to it (`my_password:`), and after it "is" ("La contraseña es:", "Das Passwort
# lautet:"), a preposition and one or two words ("Пароль от Wi-Fi:", "Passwort für WLAN:") or a bracket ("Password
# (guest):"). Plurals count ("Passwords:"), as do Markdown bold or italics around the label and `>` quote marks before
# both lines; a line may end in `\r` alone. _value_below then reads the value's line.
_NL = r"(?:\r\n|\r|\n)"
_QUOTE_MARKS = r"[ \t]*(?:>[ \t]*)*"
_LABEL_AFTER = (r"(?:[ \t]++(?:" + _KEY_IS + r"|sind|son|sont|são|are|were)(?![\w-])"
                r"|[ \t]++(?:for|of|to|on|at|für|zum|zur|vom|von|de|du|del|des|da|do|di|per|för|til|voor|van|dla|na|pro"
                r"|для|от|к|на|до|за)(?:[ \t]++[^\s:=()*]{1,24}+){1,2}"
                r"|[ \t]*+\([^()\n]{1,24}\))")
# The label line may also end in "is" with no colon, as a sentence broken before its value: "my wifi password is⏎
#    Hunter…", "La contraseña del router es⏎…".
_LABEL_IS = r"[ \t]++(?:" + _KEY_IS + r"|sind|son|sont|são|are|were)(?![\w-])"
_LABEL_ABOVE = re.compile(
    r"(?im)(?:^|(?<=\r))" + _QUOTE_MARKS + r"[*_]{0,2}(?:[^\s:=*]{1,24}[ \t]++){0,3}"
    r"(?:[\w.-]{0,24}[_.-]|[^\W\d_]{2,20}?(?=(?:" + _COMPOUND_PASSWORD_WORDS + r")(?![\w-])))?"
    r"(?:" + _PASSWORD_PLURALS + "|" + _PASSWORD_WORDS + r")(?![\w-])"
    # Spaces and tabs on the label line are taken whole (possessive): 100 KB of tabs after the word took 67 s.
    r"(?:(?:" + _LABEL_AFTER + r"){0,2}[ \t]*+[*_]{0,2}[ \t]*+[:=：]|(?P<is>(?:" + _LABEL_AFTER + r")?" + _LABEL_IS + r"))"
    r"[ \t]*+[*_]{0,2}[ \t]*+" + _NL + r"(?:" + _QUOTE_MARKS + _NL + r"){0,2}"
    + _QUOTE_MARKS + r"(?P<value>[^\r\n]{6,64}?)[ \t]*(?=[\r\n]|\Z)")
# Words that make a line a rule about passwords or a pointer to one, not a passphrase: "see the vault", "at least 12
# characters", "Minimaal 8 tekens", "co najmniej 8 znaków", "siehe Tresor 2", "One number & one symbol". One is enough.
_RULE_WORDS = frozenset(
    "see ask use same least characters character chars char length min max minimum maximum days digits digit letters "
    "letter symbols symbol number numbers uppercase lowercase upper lower special required optional must should vault "
    "manager stored saved check contact sent reset changed expires expired click enter type "
    "mismo misma caracteres carácter mínimo minimo máximo letras números ver pregunta mesmo mesma menos "
    "même caractères caractère voir moins mindestens zeichen siehe steht tresor bitte almeno caratteri carattere "
    "minimaal tekens karakters najmniej znaków znaki minst tecken najmanje karaktera znakova "
    "минимум символов символа знаков знака".split())
# Words of a sentence: a line made a third or more of them is prose ("la de siempre", "click the link in the email");
# fewer is a passphrase that happens to hold one ("My dog Rex 2015").
_PROSE_WORDS = frozenset(
    "the a an to of in on at for is are be it this that with from by or and not no your you my me as was will can "
    "el la los las de del en y o es un una que por para con su mi lo al se como "
    "os do da em e um uma seu sua não "
    "le les du des et ou est une pour avec son sa mon ne pas "
    "der die das den dem ein eine und oder ist im mit für von zu nicht "
    "il gli di della è che per "
    "и в на не с по для от к это как тот же".split())
_COMMANDS = frozenset("curl wget sudo ssh run git npm pip docker kubectl echo export set cd".split())
_PASSWORD_WORD = re.compile(r"(?i)(?<![\w-])(?:" + _PASSWORD_PLURALS + "|" + _PASSWORD_WORDS + r")(?![\w-])")
_WRAPPERS = (("**", "**"), ("*", "*"), ("`", "`"), ('"', '"'), ("'", "'"), ("(", ")"), ("[", "]"), ("{", "}"),
             ("«", "»"), ("“", "”"))


_LIST_MARK = r"^(?:[-*•][ \t]+|\d{1,2}[.)][ \t]+|#+[ \t]+)"


def _sentence_below(line: str) -> bool:
    """After a label line with no colon ("the password is⏎…") the next line may go on with the sentence: "Wrong,
    return 401", "SHA-256 hashed", "Valid until 2027-01-01". A comma or bracket, or words in lower case mixed with
    words with capitals, make it one; a passphrase keeps one style ("quiet river lamp 42", "Blue Falcon Lamp 1987")."""
    v = re.sub(_LIST_MARK, "", line.strip())
    words = [w for w in v.split() if any(c.isalpha() for c in w)]
    return len(words) >= 2 and (bool(re.search(r"[,()]", v)) or len({w == w.lower() for w in words}) > 1)


def _value_below(line: str) -> bool:
    """One password-shaped word (`hunter22`, `#Summer2024`, `dGVzdFBhc3N3b3Jk==`), or a passphrase of 2 to 6 words with
    a digit or symbol in it (`Blue Falcon Lamp 1987`), or of 4 to 6 lowercase words of 3 or more letters with neither
    (`correct horse battery staple`). A bullet, list number or heading mark, a pair of quotes or brackets around it, and one ending
    `.` `;` `,` are read past. Not a sentence (an ending `?` `:`), a label (`User: admin`), a config line
    (`API_KEY=<paste here>`, `user:pass2`: a name in one case before `=` or `:`), a placeholder, a command, a
    line that names a password again (`Confirm Password *`) or pairs two things (`Bitwarden / 1Password`), a line with a
    word from _RULE_WORDS, or a third or more of _PROSE_WORDS."""
    v = re.sub(_LIST_MARK, "", line)
    if re.match(r"(?:" + _NOT_A_VALUE + r")(?!\S)", v):
        return False
    for o, c in _WRAPPERS:
        if len(v) > len(o) + len(c) and v.startswith(o) and v.endswith(c):
            v = v[len(o):-len(c)].strip()
            break
    if v[-1:] in (".", ";", ","):
        v = v[:-1].rstrip()
    words = v.split()
    if (not 1 <= len(words) <= 6 or v[-1] in "?:" or re.match(r"[^\s:=]{1,30}[ \t]*[:=](?:[ \t]|$)", v)
            or re.match(r"(?:[a-z_][a-z_.-]*|[A-Z_][A-Z_.-]*)[ \t]*[:=]", v) or re.match(r"(?:" + _NOT_A_VALUE + r")(?!\S)", v)
            or _PASSWORD_WORD.search(v) or " / " in v or words[0].lower() in _COMMANDS):
        return False
    bare = [w.lower().strip(".,;:!?()[]{}\"'«»“”*") for w in words]
    if any(w in _RULE_WORDS for w in bare):
        return False
    if len(words) == 1:
        return bool(re.fullmatch(_prose_value(), v))
    prose = sum(w in _PROSE_WORDS for w in bare)
    if len(v) < 12 or any(len(w) > 24 for w in words) or sum(any(c.isalpha() for c in w) for w in words) < 2:
        return False
    if re.search(r"[\d!#$%&*+=@^~_]", v):
        return 3 * prose < len(words)
    return (4 <= len(words) and not prose and len(v) >= 20
            and all(len(w) >= 3 and w.isalpha() and w.islower() for w in words))


# "Authorization: Basic c3ZjOlMzY3JldA==" is a user name and password in base64: read when it decodes to one, so prose
# ("Authorization: Basic authentication") is left alone.
_BASIC_HEADER = re.compile(r"(?i)(?<![a-z])authorization[\"']?[ \t]*+[:=][ \t]*+[\"']?basic[ \t]++([a-z0-9+/_-]{4,}+={0,2})")
_SAMPLE_PASSWORD = re.compile(r"(?i)(?:" + _NOT_A_VALUE + r"|pass|pwd|open ?sesame)")  # Aladdin's is the standard's own


def _basic_login(value: str) -> bool:
    try:
        login = base64.b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4), altchars=b"-_" if re.search("[-_]", value) else None,
                                 validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return False
    user, colon, password = login.partition(":")
    if not colon or not login.isprintable():
        return False
    # Some services take a key as the user name, with no password.
    return not _SAMPLE_PASSWORD.fullmatch(password) if password else _random_piece(user)


# A noun right after the password word makes it a thing about passwords, not the password: "the password manager is
# bitwarden premium family plan", "the password hint is …".
_PASSWORD_THINGS = frozenset(
    "manager managers policy policies field fields hint hints reset resets length generator strength rule rules "
    "requirement requirements hash hashes column box prompt change changes expiry expiration history complexity "
    "recovery protection authentication auth input form dialog screen page file store storage vault list entry "
    "setting settings option options check checker validation validator attempt attempts update rotation format "
    "pattern mask salt app tool software program".split())

# Words that make a run after "is" read as the sentence going on, beside _PROSE_WORDS and _RULE_WORDS: "is enforced
# across all accounts", "is incorrect please try again", "is kept encrypted inside hardware modules".
_SENTENCE_WORDS = frozenset(
    "all any some every each both either neither few many much more most less other another such own "
    "across into onto over under above below after before during through throughout via using within without inside "
    "outside against among between toward towards upon about around behind beside besides beyond near off out up down "
    "when where which who whom whose what why how whether while until unless because since though although "
    "also just only very too quite really still always never often sometimes usually now then here there "
    "so but if than yet nor our their his her its they we he she them us him "
    "has have had been being were does did do done doing get gets got make makes made "
    "would could should might shall may need needs needed want wants let lets "
    "please try again later wrong incorrect invalid expired weak strong short long secure insecure safe unsafe "
    "empty blank missing sensitive hashed encrypted salted plain text plaintext default "
    "one two three four five six seven eight nine ten first second last next new old "
    "something nothing anything everything someone anyone everyone "
    "set changed updated required optional stored saved kept sent shown hidden visible".split())


def _plain_passphrase(m: re.Match) -> bool:
    """The run after "is" (see _PLAIN_RUN) is a passphrase: the password word is not followed by a noun that makes
    it a thing (_PASSWORD_THINGS), and the run is all lowercase, at least 20 characters, no word twice, and no word
    of a sentence (_PROSE_WORDS, _RULE_WORDS, _SENTENCE_WORDS, a word ending in "ly", a password word)."""
    gap, run = m["gap"].split(), m["run"]
    if gap and gap[0].lower().strip(".,;:!?") in _PASSWORD_THINGS:
        return False
    words = run.split()
    return (len(run) >= 20 and len(set(words)) == len(words) and not _PASSWORD_WORD.search(run)
            and all(w.islower() and not w.endswith("ly") and w not in _PROSE_WORDS and w not in _RULE_WORDS
                    and w not in _SENTENCE_WORDS for w in words))


# A phone's IMEI has 15 digits and passes the same Luhn check as a card. Some cards also have 15 digits (Amex,
# Maestro, JCB …), so the number alone can't tell them apart: one labelled "IMEI" earlier on its line is no card.
_IMEI_LABEL = re.compile(r"(?i)(?<![a-z])imei(?![a-z])[^\n,;.!?]{0,30}$")


def _imei(text: str, start: int, run: str) -> bool:
    return sum(c.isdigit() for c in run) == 15 and bool(_IMEI_LABEL.search(text, max(0, start - 60), start))


# An address with "at" and "dot" in brackets, as people write it on a site to keep it from bots:
# "mira [dot] kovac [at] example-lab [dot] org", "ana(at)studio.example", "ivo {at} example [dot] net". Only a
# bracketed "at" counts: a bare "at" is everyday prose ("worked at the dot com").
_W_OPEN, _W_CLOSE = r"\\?[\[({]", r"\\?[\])}]"  # "\[at\]" as Markdown escapes it
_W_DOT = r"(?:[ \t]*" + _W_OPEN + r"[ \t]*dot[ \t]*" + _W_CLOSE + r"[ \t]*|\.)"
_WORDED_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w+-]+(?:" + _W_DOT + r"[\w+-]+){0,5}"
                           r"[ \t]*" + _W_OPEN + r"[ \t]*at[ \t]*" + _W_CLOSE + r"[ \t]*[\w-]+(?:" + _W_DOT + r"[\w-]+){1,5}")
_W_AT = re.compile(r"(?i)" + _W_OPEN + r"[ \t]*at[ \t]*" + _W_CLOSE)  # cheap: the worded rule runs only where this is found
_W_TOKEN = re.compile(r"(?i)[ \t]*" + _W_OPEN + r"[ \t]*(at|dot)[ \t]*" + _W_CLOSE + r"[ \t]*")


# A sentence about the habit itself ("sites write [at] and [dot] instead") has the same shape; its "domain" is a word
# no domain is made of.
_NOT_A_DOMAIN = {"a", "an", "and", "or", "the", "to", "of", "in", "on", "for", "with", "by", "is", "not", "but",
                 "then", "also", "instead", "so", "as"}


def _unworded(match: str) -> str:
    return _W_TOKEN.sub(lambda t: "@" if t.group(1).lower() == "at" else ".", match)


def _worded_email_ok(match: str) -> bool:
    address = _unworded(match)
    return _email_ok(address) and address.split("@")[-1].split(".")[0].lower() not in _NOT_A_DOMAIN


# An SSH remote: "git@github.com:owner/repo.git", "git@gitlab.example.org:team/app", "deploy@host.example:repo.git".
# The user is "git" or the path ends in ".git". Any other address before a colon stays an address:
# "ana@example.org:Pa55/w0rd" is a login and password from a dump, and "ana@example.org:/srv" may name a person.
_REMOTE_PATH = re.compile(r":[\w~./-]*\.git\b")
_GIT_PATH = re.compile(r":[\w~.-]")


def _remote(text: str, m: re.Match) -> bool:
    return bool(_REMOTE_PATH.match(text, m.end())
                or (m.group().lower().startswith("git@") and _GIT_PATH.match(text, m.end())))


def _email_ok(match: str) -> bool:
    """The last part of the domain starts with a letter, as every top-level domain does: `left-pad@1.3.0` and
    `chart.js@4.4.1` are a package and its version, not addresses."""
    return match.rsplit(".", 1)[-1][:1].isalpha()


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
    return next(_cards(run), None) is not None


def _cards(run: str) -> Iterator[str]:
    """The card numbers in a run of digit groups (their digits), written the way cards are: 13–19 digits with no
    separator; a whole chain of 4-digit groups (a last group of 1–3 digits may end it); 4-6-5 / 4-6-4 (Amex, Diners);
    or 8-8 when it starts as cards do (_ISSUER). The groups in one number share one separator, so "pay 100 4111 1111
    1111 1111" finds the card after the amount; a card-length stretch of a longer chain of 4-digit numbers (a list of
    years or ids) does not count. All must pass Luhn."""
    if run.isdigit():
        if _luhn_ok(run):
            yield run
        return
    parts = re.split("(" + _CARD_SEP + ")", run)  # digits, separator, digits, ...
    chains: list[list[str]] = [[parts[0]]]
    for k in range(1, len(parts), 2):
        if k > 1 and parts[k] != parts[k - 2]:
            chains.append([parts[k - 1]])  # another separator, another number: the group between belongs to both
        chains[-1].append(parts[k + 1])
    for groups in chains:
        sizes = [len(g) for g in groups]
        for i in range(len(groups)):
            if 13 <= sizes[i] <= 19 and _luhn_ok(groups[i]):
                yield groups[i]
            if sizes[i:i + 3] in ([4, 6, 5], [4, 6, 4]) and _luhn_ok("".join(groups[i:i + 3])):
                yield "".join(groups[i:i + 3])
            # Two groups of 8 (an OCR or form split: "55005252 43862760"), starting as cards do. Up to two short groups
            # may follow (a CVV, an expiry) and one 8-digit number may come before (a date, an order number); a column
            # of four or more 8-digit numbers is a list of ids, not a card.
            if (sizes[i] == 8 and i + 2 <= len(sizes) <= i + 4 and sizes[i + 1] == 8
                    and all(n <= 4 for n in sizes[i + 2:]) and not (i >= 2 and sizes[i - 1] == sizes[i - 2] == 8)
                    and _ISSUER.match(groups[i]) and _luhn_ok(groups[i] + groups[i + 1])):
                yield groups[i] + groups[i + 1]
            if sizes[i] != 4 or (i and sizes[i - 1] == 4):
                continue  # a chain of 4-digit groups is read once, from its first group
            j = i
            while j < len(groups) and sizes[j] == 4:
                j += 1
            tries = [groups[i:j]] + ([groups[i:j + 1]] if j < len(groups) and sizes[j] < 4 else [])
            yield from ("".join(t) for t in tries if _luhn_ok("".join(t)))


# An IBAN copied from a PDF with a group or two per line: "PT50⏎0002⏎0123⏎…". Each line after the first starts with
# one to four groups of 1–5 letters or digits; only a line that holds nothing else lets the run go on to the next, so
# the last line may end in a word ("0012 gracias"). Joined, the groups must pass the IBAN check (_iban_in drops
# trailing groups that don't belong).
_IBAN_LINES = re.compile(r"(?ia)(?<![A-Z0-9])[A-Z]{2}\d{2}(?:[ .-][A-Z0-9]{1,5}){0,7}"
                         r"(?:[ \t]*\r?\n[ \t]*[A-Z0-9]{1,5}(?:[ .-][A-Z0-9]{1,5}){0,3}(?![A-Z0-9])){1,9}")


# An IBAN split into groups that aren't fours, as a bank or a person writes it: "rs35-260-0056010016113-79",
# "DE44 500 105 175 407 324 931". Every group is split from the next by one space, dot or dash; joined, the groups
# must pass the IBAN check (_iban_in), which a run of words or numbers almost never does.
_IBAN_UNEVEN = re.compile(r"(?ia)(?<![A-Z0-9.-])[A-Z]{2}\d{2}(?:[ .-][A-Z0-9]{1,30}){1,8}(?![A-Z0-9])")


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


def _iban_after_rf(rx: re.Pattern, text: str, m: re.Match, join=lambda g: g) -> bool:
    """A match that starts with an RF creditor reference may have run into an IBAN right after it ("RF18 5390 0754 7034
    DE89 3704 …") and stopped inside it: match again from the first later group that starts like an IBAN (one retry
    per match, so a long run of such groups stays linear)."""
    if m.group()[:2].upper() != "RF":
        return False
    g = re.search(r"(?i)(?<=[ \t.\n-])(?!RF)[A-Z]{2}\d{2}", m.group())  # not another RF reference
    n = g and rx.match(text, m.start() + g.start())
    return bool(n and _iban_in(join(n.group())))


def _iban_ok(text: str) -> bool:
    """Country and check digits moved to the end, letters as 10–35: the number mod 97 is 1. Not an RF creditor
    reference (ISO 11649, `RF18 5390 0754 7034` on a bill): it uses the same check, and RF is no country."""
    s = re.sub(r"[\s.-]", "", text).upper()
    if not 15 <= len(s) <= 34 or s.startswith("RF"):
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def detect_sensitive(text: str, privacy: Privacy) -> list[str]:
    """Return the names of detectors that fired (never the matched text)."""
    if not privacy.enabled or not text:
        return []
    sent, text = text, _scan_form(text)
    hits: list[str] = []
    if privacy.builtin_detectors:
        for name, rx in _BUILTIN.items():
            if name == "card_number":
                if (any(_card_in(m.group()) and not _imei(text, m.start(), m.group()) for m in rx.finditer(text))
                        or any(_luhn_ok(m.group().replace(" ", "")) and not _imei(text, m.start(), m.group())
                               for m in _SPACED_DIGITS.finditer(text))
                        or any(_wide_card(text, m) for m in _WIDE_ROW.finditer(text))
                        or (_DIGIT_BREAK.search(text)
                            and (any(_wrapped_card(m.group()) for m in _WRAPPED_DIGITS.finditer(text))
                                 or any(_lines_card(text, m) for m in _CARD_LINES.finditer(text))))):
                    hits.append(name)
            elif name == "api_key":
                if (any(not _PLACEHOLDER_KEY.search(re.split(r"[\s:=\"']", m.group())[-1]) and not _WORDS_AFTER_SK.match(m.group())
                        for m in rx.finditer(text))
                        or any(_random_piece(m.group(1)) and not _PLACEHOLDER_KEY.search(m.group(1))
                               for m in _LABELLED_KEY.finditer(text))
                        or any(_random_piece(m.group(1)) and not _PLACEHOLDER_KEY.search(m.group(1))
                               for m in _CJK_LABELLED_KEY.finditer(text))
                        or any(_bare_key(text, m) for m in _BARE_KEY.finditer(text))
                        or any(_wrapped_key_ok(m.group()) for m in _WRAPPED_KEY.finditer(text))
                        or any(_wrapped_whole_ok(m.group()) for m in _WRAPPED_SHORT.finditer(text))
                        or any(_split_key_ok(m.group()) for m in _SPLIT_KEY.finditer(text))
                        or any(_aws_groups_ok(m.group()) for m in _AWS_ID_GROUPS.finditer(text))
                        or ("AC" in text and _twilio_pair(text))):
                    hits.append(name)
            elif name == "email":
                if (any(_email_ok(m.group()) and not _remote(text, m) for m in rx.finditer(text))
                        or _spaced_email(text)
                        or (_GAP_CHECK.search(text) and any(_gapped_email_ok(m.group()) for m in _GAPPED_EMAIL.finditer(text)))
                        or (_W_AT.search(text) and any(_worded_email_ok(m.group()) for m in _WORDED_EMAIL.finditer(text)))):
                    hits.append(name)
            elif name == "password_text":
                if (any(m["run"] is None or _plain_passphrase(m) for m in rx.finditer(text)) or _strong_near_word(text)
                        or any(_basic_login(m.group(1)) for m in _BASIC_HEADER.finditer(text))
                        or any(_value_below(m["value"]) and not (m["is"] and _sentence_below(m["value"]))
                               for m in _LABEL_ABOVE.finditer(text))):
                    hits.append(name)
            elif name == "iban":
                lines = lambda g: re.sub(r"[ \t]*\r?\n[ \t]*", " ", g)  # noqa: E731
                if (any(_iban_in(m.group()) or _iban_after_rf(rx, text, m) for m in rx.finditer(text))
                        or any(_iban_in(lines(m.group())) or _iban_after_rf(_IBAN_LINES, text, m, lines)
                               for m in _IBAN_LINES.finditer(text))
                        or any(_iban_in(m.group()) or _iban_after_rf(_IBAN_UNEVEN, text, m)
                               for m in _IBAN_UNEVEN.finditer(text))):
                    hits.append(name)
            elif rx.search(text):
                hits.append(name)
        views = _shape_views(text)
        # The older kinds, in the same forms (`\n` before the key, `%3D`, Base64) and glued after "_".
        if "api_key" not in hits and (any(_prefixed_key(_BUILTIN["api_key"], view, text) for view in views[1:])
                                      or any("_" in view and _prefixed_key(_GLUED_KEY, view) for view in views)):
            hits.append("api_key")
        for name, prefixes, rx in _SHAPES:
            if name not in hits and any(p in view and _shape_hit(rx, view) for view in views for p in prefixes):
                hits.append(name)
    # The user's own keywords and patterns are read against the prompt as sent too: normalising rewrites "\.ssh",
    # a full-width letter or a no-break space. A keyword is also normalised like the text, so one typed decomposed
    # ("u" and a combining diaeresis) matches "ü".
    low, low_sent = text.lower(), sent.lower()
    for kw in privacy.keywords:
        form = _scan_form(kw).lower()
        if kw in low_sent or (form and form in low):
            hits.append(f"keyword:{kw}")
    for i, rx in enumerate(privacy.patterns):
        if rx.search(text) or (sent != text and rx.search(sent)):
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
    # A server reads header bytes as latin-1, so encoding that way gives back what the client sent: a key with
    # non-ASCII letters, written as UTF-8 (or as latin-1, as a browser does). surrogateescape gives back the bytes of
    # a variable that was no valid UTF-8.
    want = expected.encode("utf-8", "surrogateescape")
    try:
        sent = header[7:].encode("latin-1")
    except UnicodeEncodeError:  # not from a server: text a caller passed directly
        sent = header[7:].encode("utf-8", "surrogatepass")
    ok = hmac.compare_digest(sent, want)
    return hmac.compare_digest(header[7:].encode("utf-8", "surrogatepass"), want) or ok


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


_HOST_BRACKETS = re.compile(r"\[[^\[\]]+\](:[0-9]*)?")  # an IPv6 address, and nothing around it but a port


def host_header_is_local(header: str | None) -> bool:
    """True when a Host header names this computer: 127.0.0.1, [::1], localhost, *.localhost,
    with or without a port. Anything else is a web page using DNS rebinding, or a name we
    were never meant to answer to."""
    if not header:
        return False
    header = header.strip()
    # Older Pythons (3.11.9, say) read "[::1]evil.com" and "a[::1]" as ::1.
    if ("[" in header or "]" in header) and not _HOST_BRACKETS.fullmatch(header):
        return False
    try:
        name = urlsplit("//" + header).hostname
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
