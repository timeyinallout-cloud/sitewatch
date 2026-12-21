"""Keep secrets out of logs. Standard library only; one file, copied into each app.

    from . import logsafe      # in the app package's __init__.py, so every way
    logsafe.install()          # of starting it (web, CLI, timer) is covered

Every log record, from any library (httpx, uvicorn's access log, urllib3, our own),
is redacted the moment it is created: the record factory is wrapped, so it works no
matter which handlers or formatters are configured, before or after. Exception text
is redacted too (httpx error messages carry the full URL), and so are tracebacks
that escape to sys.excepthook or threading.excepthook.

What gets redacted:
  - the VALUE of every environment variable whose name looks secret
    (TOKEN, KEY, SECRET, PASSWORD, DSN, DATABASE_URL, WEBHOOK, ...), as written or
    URL-encoded, replaced by <redacted:NAME>, so the log still says WHICH secret was
    there. Variables that load_dotenv() adds later are picked up by themselves;
  - known token shapes, even if the value isn't in the environment: Telegram bot
    tokens, ?token=/?key=/?api_key=... query values, Bearer tokens, common API keys,
    private keys, Web Push endpoint paths, user:password@ in URLs.

What it does NOT cover: print(), files an app writes itself, and output from other
programs it runs.

Why: httpx logs every request URL at INFO, and some services take the token in the
URL (Telegram in the path, others as ?token=). Quietening one library is not enough.

The master copy is logsafe.py in the security-audit repo; security-audit's check 17
reports app copies that have drifted from it. Edit the master, then copy it out.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
import traceback
from urllib.parse import quote, quote_plus

MIN_SECRET_LEN = 8
SECRET_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|(?:^|_)PASS$|API_?KEY|_KEYS?$|DSN$|DATABASE_URL|WEBHOOK|CREDENTIAL|PRIVATE",
    re.IGNORECASE)
# Names that match SECRET_NAME but hold nothing secret.
NOT_SECRET = re.compile(r"(_ID|_HOST|_PORT|_USER|_USERNAME|_PATH|_FILE|_DIR|_ENABLED)$", re.IGNORECASE)

PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Private keys, whole block.
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
     "<redacted:private-key>"),
    # Telegram: /bot123456:AA...  (the token is in the URL path)
    (re.compile(r"(?<=bot)\d{6,12}(?::|%3A)[A-Za-z0-9_-]{30,}", re.IGNORECASE), "<redacted:telegram>"),
    # Query-string credentials: ?token=..., &api_key=..., &client_secret=..., &sig=...
    (re.compile(r"(?i)(?<=[?&;])((?:[\w.-]{0,40}(?:token|key|secret|password|passwd|signature))|sig|code)=[^&\s\"'<>]+"),
     r"\1=<redacted>"),
    # Authorization headers. The value must contain a digit or capital, so prose
    # such as "token authentication-middleware" is left alone.
    (re.compile(r"\b((?i:bearer|basic|token|vapid))\s+(?=\S*[0-9A-Z])[A-Za-z0-9._~+/=,-]{16,}"), r"\1 <redacted>"),
    # user:password@host in URLs (database, SMTP, Redis).
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,20}://[^/\s:@]{0,100}):([^@\s/]+)@"), r"\1:<redacted>@"),
    # Well-known key formats.
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "<redacted:api-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}"), "<redacted:github>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted:aws>"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "<redacted:slack>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), "<redacted:google>"),
    # Web Push subscription endpoints are capability URLs.
    (re.compile(r"(https://(?:fcm\.googleapis\.com/(?:fcm/send|wp)|[a-z0-9.-]*push\.services\.mozilla\.com/wpush"
                r"|[a-z0-9.-]*\.push\.apple\.com|[a-z0-9.-]*\.notify\.windows\.com))/[^\s\"'<>]+"), r"\1/<redacted>"),
]

_env_seen: dict[str, str] = {}
_values: list[tuple[str, str]] = []   # (value, NAME), longest first
_installed = False


def secret_values(environ: dict[str, str]) -> list[tuple[str, str]]:
    """(value, name) for every secret-looking variable, longest value first."""
    out = set()
    for name, value in environ.items():
        value = value.strip()
        if len(value) < MIN_SECRET_LEN or not SECRET_NAME.search(name) or NOT_SECRET.search(name):
            continue
        out.update((form, name) for form in (value, quote(value, safe=""), quote_plus(value)))
    return sorted(out, key=lambda vn: (-len(vn[0]), vn))


def redact(text: str) -> str:
    """`text` with every known secret replaced."""
    global _env_seen, _values
    if not text:
        return text
    env = dict(os.environ)
    if env != _env_seen:            # first call, or a .env file was loaded since
        _values = secret_values(env)
        _env_seen = env
    for value, name in _values:
        if value in text:
            text = text.replace(value, f"<redacted:{name}>")
    for pattern, repl in PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _clean_arg(arg: object) -> object:
    # Numbers stay numbers (%d needs them). Anything else that would print a secret,
    # e.g. an httpx.URL object, becomes its redacted text.
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    text = str(arg)
    clean = redact(text)
    return arg if clean == text else clean


def _clean(record: logging.LogRecord) -> logging.LogRecord:
    # Arguments are redacted one by one and KEPT: uvicorn's access log unpacks them.
    if isinstance(record.args, dict):
        record.args = {k: _clean_arg(v) for k, v in record.args.items()}
    elif record.args:
        record.args = tuple(_clean_arg(a) for a in record.args)
    # Then the finished line, for a secret only visible once it is put together
    # ("...?token=%s") or one written into the message itself.
    try:
        message = record.getMessage()
    except Exception:  # a bad format string: logging reports that itself
        message = None
    if message is None:
        record.msg = redact(str(record.msg))
    elif (clean := redact(message)) != message and record.name != "uvicorn.access":
        record.msg, record.args = clean, ()
    if record.exc_info and record.exc_info[0] and not record.exc_text:
        record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))
    if record.stack_info:
        record.stack_info = redact(record.stack_info)
    return record


def _write_traceback(kind, value, tb, intro: str = "") -> None:
    if sys.stderr is not None:
        sys.stderr.write(redact(intro + "".join(traceback.format_exception(kind, value, tb))))
        sys.stderr.flush()


def _thread_hook(args) -> None:
    if args.exc_type is not SystemExit:
        name = args.thread.name if args.thread else "unknown"
        _write_traceback(args.exc_type, args.exc_value, args.exc_traceback, f"Exception in thread {name}:\n")


def install() -> None:
    """Redact every log record from now on. Safe to call more than once."""
    global _installed
    if _installed:
        return
    _installed = True
    make = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = make(*args, **kwargs)
        try:
            return _clean(record)
        except Exception:  # logging must never break the app, nor print what we could not check
            record.msg, record.args = "<log line withheld: logsafe could not check it>", ()
            record.exc_info = record.exc_text = record.stack_info = None
            return record
    logging.setLogRecordFactory(factory)
    # Leave a hook someone else (Sentry, a test runner) already put there.
    if sys.excepthook is sys.__excepthook__:
        sys.excepthook = _write_traceback
    if threading.excepthook is threading.__excepthook__:
        threading.excepthook = _thread_hook
