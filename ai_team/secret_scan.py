"""Shared, conservative secret-like text detection for AI Team guardrails.

This module is the single canonical detector (#155, #164). Consumers call
``contains_secret_like_text`` / ``contains_secret_in_payload`` instead of
keeping local pattern copies (those diverged; #165).

Known conservative false positive (accepted, documented in #164): a bare
``token:`` key followed by a short unquoted phrase is treated as secret-like.
Fail-closed detection is preferred over leaking a real passphrase.
"""
from __future__ import annotations

import json
import re

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:[A-Z0-9]+[_-])?(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|"
        r"PLAYEROK[_-]?TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE[_-]?KEY|COOKIE|AUTH[_-]?TOKEN)"
        r"(?:[_-][A-Z0-9]+)*\s*[:=]\s*['\"]?[^\s'\"]{12,}"
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Telegram bot token: "<bot_id>:<35-char secret>" — bare, without a key
    # name, so the key-aware assignment patterns miss it (#276).
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    # Bare provider credentials without a key name — same gap/fix rationale
    # as Telegram (#276): GitLab PAT, Stripe live/restricted secret key, JWT.
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)

# Secret-bearing key names. The keyword must be delimited on the left by a
# separator-prefixed word, the start of the text or a non-alphanumeric char:
# "my_api_key" and "client_secret" match, "mytoken" does not (#164).
_KEY = (
    r"(?:[A-Za-z0-9]+[_-])?"
    r"(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN"
    r"|SECRET|PASSWORD|PASSWD|PRIVATE[_-]?KEY|COOKIE|AUTH[_-]?TOKEN|TOKEN)"
    r"(?:[_-][A-Za-z0-9_-]*)*"
)

# A secret value: quoted (12+ chars inside) or 1-6 single-line tokens. The value
# never crosses a line break ([ \t] only), so "api_key: x\nnext line" is not
# absorbed. Length and token-count rules are enforced in _is_secret_value.
_VALUE = (
    r'"(?:[^"\n]{12,})"'
    "|'(?:[^'\\n]{12,})'"
    r"|[^\s#'\x22]{1,20}(?:[ \t]+[^\s#'\x22]{1,20}){0,4}"
)

_SECRET_KEY_RE = re.compile(rf"(?i)(?<![A-Za-z0-9]){_KEY}(?![A-Za-z0-9])")
# Plural container keys: the singular keyword does not match the plural form,
# so a bare value under "tokens"/"secrets"/"keys" escaped JSON-aware redaction
# (#251 follow-up). They are secret-bearing only for string/non-empty
# container values; a number/bool is a count/flag and stays untouched
# ({"tokens": 123}, {"total_tokens": 123}). The trailing boundary rejects
# suffixed words like "secrets_manager" so config paths are not masked.
_PLURAL_SECRET_KEY_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])?"
    r"(?:TOKENS|SECRETS|KEYS|CREDENTIALS)(?![A-Za-z0-9_-])"
)
# Password-shaped plural keys are strict: a numeric PIN under "passwords" is
# also a secret, unlike a counter under "tokens". (#251 follow-up)
_PLURAL_STRICT_KEY_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])?"
    r"(?:PASSWORDS|PASSPHRASES)(?![A-Za-z0-9_-])"
)
# Plural keys in text form ("tokens=<value>", "passwords = <value>") are not
# covered by the singular assignment patterns ("tokens" does not match TOKEN
# plus a delimiter), so they get their own pass. Strict keys (passwords/
# passphrases) take a value of up to 5 whitespace-separated tokens (a
# passphrase may contain spaces), stop before a token starting with '#' (comment),
# and do not match a JSON container ('{'/'[') — those stay with the JSON path.
# Counter keys (tokens/secrets/keys/credentials) keep the old threshold: a
# quoted string, a multi-word run of 8+ char tokens, or a single 8+ char
# token. Short counters (123, 0, false) and trailing prose stay byte-for-byte
# intact. (#251 follow-up, #303 short strict values)
_PLURAL_KEY_PREFIX = r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])?"
_STRICT_PLAURAL_KEY = r"(?:PASSWORDS|PASSPHRASES)"
_COUNTER_PLAURAL_KEY = r"(?:TOKENS|SECRETS|KEYS|CREDENTIALS)"

_STRICT_PLAURAL_ASSIGN_RE = re.compile(
    _PLURAL_KEY_PREFIX
    + rf"(?:{_STRICT_PLAURAL_KEY})(?![A-Za-z0-9_-])\s*[:=]\s*"
    r"(?P<sval>"
    r'"(?:[^"\n]*)"'
    r"|'(?:[^'\n]*)'"
    # Unquoted: no JSON structural chars/commas, no leading '#' (comment).
    r"|(?![#])[^\s\",{}\[\]]+(?:[ \t]+(?![#])[^\s\",{}\[\]]+){0,4}"
    r")"
)
_COUNTER_PLAURAL_ASSIGN_RE = re.compile(
    _PLURAL_KEY_PREFIX
    + rf"(?:{_COUNTER_PLAURAL_KEY})(?![A-Za-z0-9_-])\s*[:=]\s*"
    r"(?P<cval>"
    r'"(?:[^"\n]{1,})"'
    r"|'(?:[^'\n]{1,})'"
    # Multi-word counter values only when every token is 8+ chars (old guard);
    # the single-token alternative then captures just the first token so a
    # short counter or trailing prose cannot be swallowed into the value.
    r"|[^\s]{8,}(?:[ \t]+(?![^\s]*[:=])[^\s]{8,}){0,4}"
    r"|[^\s]{1,}"
    r")"
)
_NON_SECRET_LITERAL_RE = re.compile(
    r"-|\.|~|n/a|na|todo|null|nil|none|true|false", re.I
)
_BARE_LITERAL_RE = re.compile(r"-?\d+(?:\.\d+)?|true|false|null", re.I)


def _plural_secret_key(key: str) -> bool:
    return bool(
        _PLURAL_SECRET_KEY_RE.search(str(key))
        or _PLURAL_STRICT_KEY_RE.search(str(key))
    )


def _is_strict_plural_secret_key(key: str) -> bool:
    """True for password-shaped plural keys (fail-closed for scalars too)."""
    return bool(_PLURAL_STRICT_KEY_RE.search(str(key)))


def is_plural_secret_key(key: str) -> bool:
    """True for plural container keys (tokens/secrets/keys/credentials).

    Public for redaction paths that need key context (runtime monitor
    records); the value is masked only for strings/non-empty containers,
    while numbers/bools/None remain counts/flags.
    """
    return _plural_secret_key(key)


def _plural_value_is_secret(value: object, strict: bool = False) -> bool:
    """Fail-closed for plural keys, but not for counts/flags.

    A string or non-empty container under "tokens"/"secrets"/"keys"/
    "credentials" is treated as a secret; numbers/bools are usage counters
    and booleans, not secrets, so benign JSON ({"tokens": 123}) stays
    byte-for-byte unchanged. Password-shaped keys (passwords/passphrases)
    are strict: any non-None scalar is a secret (a numeric PIN included).
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) > 0
    return strict
_ASSIGN_DOUBLE_RE = re.compile(
    rf'(?i)(?<![A-Za-z0-9])"(?P<dkey>{_KEY})"\s*[:=]\s*(?P<dval>{_VALUE})'
)
_ASSIGN_SINGLE_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])'(?P<skey>{_KEY})'\s*[:=]\s*(?P<sval>{_VALUE})"
)
_ASSIGN_PLAIN_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])(?P<key>{_KEY})\s*[:=]\s*(?P<pval>{_VALUE})"
)


def _is_secret_value(value: str) -> bool:
    """Validate a captured value: 12+ single token, or a multi-token phrase.

    Long values are never rejected: a 257- or 300-char quoted secret (JWT/base64)
    is still a secret (#164).
    """
    candidate = value.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1].strip()
    if not candidate:
        return False
    if any(ch.isspace() for ch in candidate):
        tokens = candidate.split()
        return len(tokens) >= 2 and len(candidate) >= 8
    return len(candidate) >= 12


def _contains_secret_assignment(text: str) -> bool:
    for pattern, value_group in (
        (_ASSIGN_DOUBLE_RE, "dval"),
        (_ASSIGN_SINGLE_RE, "sval"),
        (_ASSIGN_PLAIN_RE, "pval"),
    ):
        for match in pattern.finditer(text):
            if _is_secret_value(match.group(value_group)):
                return True
    return False


def _strip_quoted(value: str) -> str:
    """Remove one layer of matching quotes and surrounding whitespace."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1].strip()
    return value


def _strict_plural_value_is_secret(raw: str) -> bool:
    """True for a strict-key value that carries a secret (fail-closed).

    Empty containers (``[]``/``{}``), even with trailing prose, and
    non-secret placeholders (``null``/``false``/``none``/``n/a``/...) are not
    secrets.  Quoted and unquoted values of any length are secrets, including
    short PINs/passphrases and values containing '#' (no comment splitting
    inside an unquoted token).
    """
    value = raw.strip()
    if not value:
        return False
    first = value.split(None, 1)[0]
    if first in ("[]", "{}"):
        return False
    if _NON_SECRET_LITERAL_RE.fullmatch(value):
        return False
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1].strip()
        return inner not in ("", "[]", "{}")
    return True


def _counter_plural_value_is_secret(raw: str) -> bool:
    """True for a counter-key value; short numbers/bools/flags stay counts."""
    value = _strip_quoted(raw.strip())
    if not value:
        return False
    if _BARE_LITERAL_RE.fullmatch(value):
        return False
    return len(value) >= 8


def _contains_plural_secret_assignment(text: str) -> bool:
    """Text assignments of plural keys ("passwords = <secret>") (#298).

    Mirrors the plural pass in :func:`redact_secret_like_text`: password-shaped
    keys are strict (any non-empty value, including a numeric PIN or a short
    passphrase), while counter keys (``tokens``/``keys``/``credentials``/
    ``secrets``) keep bare numeric/bool/null literals untouched and still
    require a value of 8+ chars.
    """
    for match in _STRICT_PLAURAL_ASSIGN_RE.finditer(text):
        if _strict_plural_value_is_secret(match.group("sval")):
            return True
    for match in _COUNTER_PLAURAL_ASSIGN_RE.finditer(text):
        if _counter_plural_value_is_secret(match.group("cval")):
            return True
    return False


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for obviously credential-shaped text."""
    if not isinstance(value, str):
        return False
    # A whole JSON document may put a secret under a plural key
    # ("{\"passwords\": \"...\"}") which the text assignment patterns miss.
    if _contains_secret_json_document(value):
        return True
    # "passwords: [...]" / "passphrases: {...}" in non-JSON text.
    if _STRICT_PLAURAL_BRACKET_RE.search(value):
        return True
    # Text assignment of a plural key ("passwords = <secret>") — the singular
    # assignment patterns and the bracket pass miss it; redaction does mask it
    # (#298), so detection must too.
    if _contains_plural_secret_assignment(value):
        return True
    if any(pattern.search(value) for pattern in SECRET_PATTERNS):
        return True
    return _contains_secret_assignment(value)


def _container_has_secret_value(value: object) -> bool:
    """A container placed directly under a secret key carries the secret (#164)."""
    if isinstance(value, str):
        return _is_secret_value(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _is_secret_value(bytes(value).decode("utf-8", errors="replace"))
    if isinstance(value, dict):
        return any(_container_has_secret_value(item) for item in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_container_has_secret_value(item) for item in value)
    return False


def _secret_value_under_plural_key(key_text: str, value: object) -> bool:
    """Plural-aware value check for one key/value pair (#287 follow-up).

    Mirrors the redaction policy: password-shaped plural keys are strict
    (any non-None scalar, including a numeric PIN), while container plural
    keys treat strings/non-empty containers as secrets and numbers/bools as
    counters. Non-plural keys are handled by the legacy path below.
    """
    if _is_strict_plural_secret_key(key_text):
        return _plural_value_is_secret(value, strict=True)
    if _plural_secret_key(key_text):
        return _plural_value_is_secret(value)
    return False


def _contains_secret_json_document(text: str) -> bool:
    """True when any JSON object/array embedded in text contains a secret.

    ``contains_secret_like_text`` works on text, but a task request may be
    JSON (``{"passwords": "..."}``) or embedded after a title/newline, and
    the assignment patterns miss plural keys. Scan complete JSON values with
    ``raw_decode`` and use the structured detector; benign JSON stays False.
    """
    if len(text) > 200_000:
        return False
    decoder = json.JSONDecoder()
    i = 0
    n = len(text)
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        try:
            parsed, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(parsed, (dict, list)) and contains_secret_in_payload(parsed):
            return True
        i = end
    return False


_STRICT_PLAURAL_BRACKET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:\"|')?(?:[A-Za-z0-9]+[_-])?(?:PASSWORDS|PASSPHRASES)(?:\"|')?"
    r"\s*[:=]\s*(?P<bracket>\[[^\]\n]{1,200}\]|\{[^{}\n]{1,200}\})"
)


def contains_secret_in_payload(payload: object) -> bool:
    """Check the exact serializable payload, including nested structures."""
    if isinstance(payload, str):
        return contains_secret_like_text(payload)
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key)
            # Plural keys need their own policy: "passwords"/"passphrases"
            # are strict (a numeric PIN is a secret), while "tokens"/"keys"
            # stay counters. The legacy key regex does not match plural forms.
            if _secret_value_under_plural_key(key_text, value):
                return True
            if _SECRET_KEY_RE.search(key_text):
                if isinstance(value, str):
                    # A secret key paired with a string value is the secret;
                    # checking key and value separately misses
                    # "api_key": "super secret value".
                    if _contains_secret_assignment(f"{key_text}: {value}"):
                        return True
                elif _container_has_secret_value(value):
                    return True
            if contains_secret_like_text(key_text) or contains_secret_in_payload(value):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(contains_secret_in_payload(value) for value in payload)
    if payload is None or isinstance(payload, (bool, int, float)):
        return False
    return contains_secret_like_text(str(payload))


def _nonempty(value: object) -> bool:
    """Fail-closed: any non-empty JSON value under a secret key is a secret.

    Empty containers/strings stay untouched; numbers/bools under a secret key
    are masked too (conservative, no false negatives).
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) > 0
    return True


def _json_has_secret_key(payload: object) -> bool:
    """True when a non-empty value sits under a secret-looking key.

    Deliberately independent of ``contains_secret_in_payload``: that detector
    requires a long/spaced value, while fail-closed redaction must also catch
    short placeholders such as ``{"api_key": "***"}`` (#251 note).
    """
    if isinstance(payload, dict):
        for key, value in payload.items():
            if _SECRET_KEY_RE.search(str(key)) and _nonempty(value):
                return True
            if _plural_secret_key(key) and _plural_value_is_secret(
                    value, _is_strict_plural_secret_key(key)):
                return True
            if _json_has_secret_key(value):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(_json_has_secret_key(item) for item in payload)
    return False


def _mask_secrets_in_json(value: object) -> object:
    """Recursively mask secret strings/containers in a parsed JSON value."""
    if isinstance(value, dict):
        masked: dict[object, object] = {}
        for key, item in value.items():
            key_text = str(key)
            if contains_secret_like_text(key_text):
                # Fail closed: a secret-shaped key leaks when kept verbatim
                # (e.g. {"sk-live-...": "x"}) (#251 S-2 follow-up).
                masked["[REDACTED]"] = "[REDACTED]"
                continue
            if _SECRET_KEY_RE.search(key_text) and _nonempty(item):
                # Fail-closed: the key itself is enough; do not trust the
                # value length/detector for a placeholder under a secret key.
                masked[key] = "[REDACTED]"
            elif _plural_secret_key(key_text) and _plural_value_is_secret(
                item, _is_strict_plural_secret_key(key_text)
            ):
                # Plural key: mask strings/containers (and all scalars for
                # password-shaped keys), leave counters/flags untouched.
                masked[key] = "[REDACTED]"
            else:
                masked[key] = _mask_secrets_in_json(item)
        return masked
    if isinstance(value, list):
        return [_mask_secrets_in_json(item) for item in value]
    if isinstance(value, str) and contains_secret_like_text(value):
        return "[REDACTED]"
    return value


def _redact_embedded_json(text: str) -> str:
    """Mask secrets in JSON objects/arrays embedded in a larger string.

    ``json.loads`` only handles a whole document, but real diagnostics contain
    ``task done: {...} ok`` or a BOM-prefixed payload. Scan with
    ``raw_decode`` and replace only spans that contain a secret; benign JSON
    and all surrounding text stay byte-for-byte unchanged.
    """
    decoder = json.JSONDecoder()
    parts: list[str] = []
    last = 0
    i = 0
    n = len(text)
    changed = False
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        start = i
        try:
            parsed, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        # RecursionError is intentionally not caught here: the caller fails
        # closed for deeply nested input instead of returning the original.
        if isinstance(parsed, (dict, list)) and (
            _json_has_secret_key(parsed)
            or contains_secret_in_payload(parsed)
        ):
            parts.append(text[last:start])
            parts.append(
                json.dumps(_mask_secrets_in_json(parsed), ensure_ascii=False)
            )
            last = end
            i = end
            changed = True
            continue
        i = end  # skip a benign JSON candidate; it contains no secret

    if not changed:
        return text
    parts.append(text[last:])
    return "".join(parts)


def redact_json_text(text: str) -> str:
    """Mask secrets inside JSON documents/containers, including embedded ones.

    Text-only redactors miss JSON like ``{"api_key": ["super secret value"]}``:
    the assignment pattern only accepts a scalar, while
    ``contains_secret_in_payload`` correctly detects the container. Parse
    first, mask recursively, and re-serialize only when a secret is present;
    non-JSON and benign JSON are returned unchanged (no formatting churn).
    Embedded JSON (prefix/suffix/BOM/trailing text) is handled separately.
    Deep nesting fails closed with a single redaction marker instead of
    raising or leaking the original.
    """
    if not isinstance(text, str):
        return text
    try:
        parsed = json.loads(text)
    except RecursionError:
        # Too deep to parse safely: mask the whole input (fail closed).
        return "[REDACTED]"
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        try:
            has_secret = _json_has_secret_key(parsed) or contains_secret_in_payload(
                parsed
            )
        except RecursionError:
            return "[REDACTED]"
        if has_secret:
            try:
                return json.dumps(_mask_secrets_in_json(parsed), ensure_ascii=False)
            except RecursionError:
                return "[REDACTED]"
    try:
        return _redact_embedded_json(text)
    except RecursionError:
        return "[REDACTED]"


def _is_assignment_value(value: str) -> bool:
    """Validate an assignment value for redaction (legacy >= 8 chars).

    Assignment-shaped credentials are redacted at the older 8-char threshold
    even when the generic detector would need 12, so redaction stays at least
    as aggressive as the previous warning sanitizer.  Detection remains the
    canonical (fail-closed) predicate.
    """
    candidate = value.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1].strip()
    if not candidate:
        return False
    if any(ch.isspace() for ch in candidate):
        tokens = candidate.split()
        return len(tokens) >= 2 and len(candidate) >= 8
    return len(candidate) >= 8


def _is_bare_literal(value: str) -> bool:
    """True for numeric/bool/null literals kept under plural counters."""
    candidate = value.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1]
    return bool(_BARE_LITERAL_RE.fullmatch(candidate))


def redact_secret_like_text(text: str) -> str:
    """Redact every secret-like token/assignment in ``text``.

    Uses the same detectors as :func:`contains_secret_like_text`, so what is
    flagged is always redacted (fail-closed per match).  Counter assignment
    values are redacted at the legacy >= 8 char threshold; strict
    password-shaped keys are redacted at any non-empty value (a numeric PIN
    or short passphrase included).  Only secret-shaped values are touched,
    so benign text is left byte-for-byte intact.
    """
    if not isinstance(text, str):
        return text
    result = text
    for pattern in SECRET_PATTERNS:
        result = pattern.sub("[redacted]", result)
    for pattern, group in (
        (_ASSIGN_DOUBLE_RE, "dval"),
        (_ASSIGN_SINGLE_RE, "sval"),
        (_ASSIGN_PLAIN_RE, "pval"),
    ):
        def _replace(match: re.Match[str], _group: str = group) -> str:
            value = match.group(_group)
            if not _is_assignment_value(value):
                return match.group(0)
            start = match.start(_group) - match.start(0)
            end = match.end(_group) - match.start(0)
            return match.group(0)[:start] + "[redacted]" + match.group(0)[end:]

        result = pattern.sub(_replace, result)

    def _mask_plural_value(match: re.Match[str], group: str) -> str:
        """Replace the trimmed value span of a plural assignment."""
        raw = match.group(group)
        stripped = raw.strip()
        if stripped == raw:
            rel_start, rel_end = 0, len(raw)
        else:
            lead = len(raw) - len(raw.lstrip())
            rel_start = lead
            rel_end = lead + len(stripped)
        base = match.start(group) - match.start(0)
        return match.group(0)[: base + rel_start] + "[redacted]" + match.group(0)[base + rel_end:]

    def _replace_strict_plural(match: re.Match[str]) -> str:
        if not _strict_plural_value_is_secret(match.group("sval")):
            return match.group(0)
        return _mask_plural_value(match, "sval")

    def _replace_counter_plural(match: re.Match[str]) -> str:
        if not _counter_plural_value_is_secret(match.group("cval")):
            return match.group(0)
        return _mask_plural_value(match, "cval")

    def _replace_strict_bracket(match: re.Match[str]) -> str:
        start = match.start("bracket") - match.start(0)
        end = match.end("bracket") - match.start(0)
        return match.group(0)[:start] + "[redacted]" + match.group(0)[end:]

    result = _STRICT_PLAURAL_ASSIGN_RE.sub(_replace_strict_plural, result)
    result = _COUNTER_PLAURAL_ASSIGN_RE.sub(_replace_counter_plural, result)
    result = _STRICT_PLAURAL_BRACKET_RE.sub(_replace_strict_bracket, result)
    return result
