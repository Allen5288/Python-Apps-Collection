"""63 — Configuration and secrets: typed settings that
fail fast, and secrets that never reach code or logs.

Modules 60-62 each read a little environment config
strictly (feature flags, metrics, audit) and module 62
redacted secrets out of the audit trail. This module
treats configuration as a whole, because config bugs are
deployment bugs: the process that starts happily with a
missing database URL, a placeholder secret, or
``DEBUG=true`` in production fails later, in traffic,
in ways that look like application bugs. The rules:

- configuration comes from the environment (twelve-factor
  style), not from code, so the same artefact runs in
  dev, test, and prod and only the environment changes;
- it is parsed once, into typed settings, at startup,
  and every problem is reported together — a process
  with bad config should refuse to start, loudly, before
  it takes traffic, not discover it on the first request;
- secrets are a different class from settings: they come
  from the environment or a mounted secret file, never
  from code or a committed ``.env``, and they are masked
  in ``repr``, dumps, logs, and error messages by
  construction, not by remembering to be careful;
- rotation is planned, not improvised: for a stated
  overlap window both the old and the new credential are
  accepted, callers still on the old one are visible in
  stats, and then the old one is retired on schedule.

Everything is standard library plus Pydantic (already a
dependency): ``SecretStr`` does the masking, and the
loader below is deliberately small and visible. In a
larger app ``pydantic-settings`` gives the same shape
with less hand-rolled parsing; the rules are identical.

(a) **One typed settings object, parsed once, fail
fast with every problem listed.** ``load_settings``
reads ``APP_*`` variables, coerces types (int, bool,
list, datetime), and validates cross-field rules:
production requires a database URL and a current API
key of at least 32 characters, ``APP_DEBUG=true`` is
refused in production, CORS origins may not be ``*`` in
production, a previous key requires an expiry and vice
versa. Unknown ``APP_*`` names are errors too — a typo
like ``APP_DATABSE_URL`` must not be silently ignored
while the app runs on a default. All problems are
collected and raised together in one ``ConfigError`` so
one deploy fixes everything, and no problem message
ever contains a secret value, only the variable name.
Outside production, missing secrets fall back to clearly
labelled dev-only placeholders and are reported as
warnings, so a fresh clone runs with zero setup while
production cannot accidentally do the same.

(b) **Secrets enter through the environment or a file,
and the file form is the better default on platforms
that mount secrets.** ``APP_API_KEY_CURRENT`` sets a
value directly; ``APP_API_KEY_CURRENT_FILE`` points at a
file (Docker secrets, Kubernetes secret volumes) whose
contents are the value. Setting both is an error, not a
precedence puzzle. File contents have one trailing
newline stripped (editors add one; keys do not end with
one) and nothing else is trimmed, because silently
altering a secret makes two different secrets compare
equal. Provenance is tracked per field — ``env``,
``file``, ``default``, ``dev-placeholder`` — so "where
did this value come from" is answerable without seeing
the value. A committed ``.env.example`` documents every
variable with placeholders only; the real ``.env`` is
git-ignored, loaded only outside production, and never
overrides a variable already set in the real
environment.

(c) **Redaction by construction.** Secret fields are
``SecretStr``, so ``repr(settings)``, ``str`` of a field,
and ``model_dump()`` all show ``**********``. The
effective-config dump for debugging (``GET
/config/effective``, admin-only because even metadata
helps an attacker) shows each secret as set/unset,
length, source, and a short SHA-256 fingerprint prefix
so two replicas can be compared for "same key?" without
revealing it — a fingerprint is only safe for
high-entropy secrets, which is one more reason weak
ones are refused in production. A database URL is shown
as scheme and host only; its password never appears.
``scrub`` removes known secret values from arbitrary
text before logging, for the exception message that
helpfully embeds a connection string. Error responses,
stats, and the rotation endpoints follow the same rule:
names, slots, counts, and fingerprints, never values.

(d) **Rotation with an overlap window, then retire.**
``SecretRotator`` holds the current key and, during
rotation, the previous key with an expiry. Verification
uses ``secrets.compare_digest`` (constant time; a plain
``==`` leaks how many leading characters matched) and
reports which slot matched: ``current`` or ``previous``.
Accepting the previous key is counted and flagged with
an ``X-Api-Key-Rotation`` header so callers still on the
old key can be found and chased before the window
closes. After expiry the previous key is refused even
if nobody remembered to retire it, and retiring early
is one call. The order of operations for a real
rotation: issue the new key, deploy it as current with
the old as previous plus a stated overlap, watch the
previous-slot counter fall to zero, retire the old key
at the provider, then remove it from config. Rotating
without overlap breaks every caller that has not picked
up the new key yet; overlapping forever means the old
key was never really rotated.

(e) **Reload is atomic or not at all.** ``POST
/config/reload`` re-reads the environment, validates
the whole new settings object, and only then swaps it
in, bumping a generation counter and reporting which
field *names* changed. Invalid new config changes
nothing and returns every problem. This mirrors the
flag reload in module 60: a half-applied config is
worse than a stale one, because nobody can say which
half is live. (In production, prefer rolling deploys
over in-process reload for most settings; reload is for
the few values that genuinely change under a running
process, and secrets rotated by a platform usually
arrive as new files or a restart.)

Run it:

    fastapi dev 63_configuration_secrets.py
    # or, under the hub: fastapi dev  ->  /63/docs

Try it (admin header stands in for real authentication;
module 14 is the JWT version):

    curl localhost:8000/health
    curl localhost:8000/config/effective \\
      -H 'X-Actor-Roles: admin'
    curl localhost:8000/config/env-example
    curl -X POST localhost:8000/auth/check-api-key \\
      -H 'X-Api-Key: dev-only-api-key-not-for-production'
    APP_ENV=production fastapi dev 63_configuration_secrets.py
    # refuses to start: every missing/invalid item listed

Production-shaped start:

    APP_ENV=production \\
    APP_DATABASE_URL='postgresql://app:secret@db.internal:5432/app' \\
    APP_API_KEY_CURRENT_FILE=/run/secrets/api_key \\
    fastapi dev 63_configuration_secrets.py
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Mapping, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, SecretStr

# ---------------------------------------------------------------------------
# Vocabulary and limits
# ---------------------------------------------------------------------------

ENV_PREFIX = "APP_"
Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
KeySlot = Literal["current", "previous"]

MIN_PRODUCTION_SECRET_LENGTH = 32
MAX_SECRET_FILE_BYTES = 64 * 1024
# Placeholder values that must never reach production.
# Compared case-insensitively, whole value only.
WEAK_SECRET_VALUES = {
    "changeme",
    "change-me",
    "password",
    "secret",
    "test",
    "example",
    "placeholder",
    "your-api-key",
    "dev-only-api-key-not-for-production",
    "dev-only-database-url-not-for-production",
}
DEV_API_KEY = "dev-only-api-key-not-for-production"
DEV_DATABASE_URL = "sqlite:///./dev-only.db"

# Every variable this module understands. Anything else
# starting with APP_ is treated as a typo and refused.
KNOWN_VARIABLES = {
    "APP_ENV",
    "APP_SERVICE_NAME",
    "APP_HOST",
    "APP_PORT",
    "APP_LOG_LEVEL",
    "APP_DEBUG",
    "APP_CORS_ORIGINS",
    "APP_SESSION_TTL_SECONDS",
    "APP_DATABASE_URL",
    "APP_DATABASE_URL_FILE",
    "APP_API_KEY_CURRENT",
    "APP_API_KEY_CURRENT_FILE",
    "APP_API_KEY_PREVIOUS",
    "APP_API_KEY_PREVIOUS_FILE",
    "APP_API_KEY_PREVIOUS_EXPIRES_AT",
}
SECRET_FIELDS = ("database_url", "api_key_current", "api_key_previous")
_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


class ConfigError(Exception):
    """Configuration is invalid; ``problems`` lists every
    issue found. Messages name variables, never values."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__(
            "invalid configuration:\n- " + "\n- ".join(self.problems)
        )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class Settings(BaseModel):
    """Typed settings. Secret fields are ``SecretStr`` so
    repr/str/model_dump mask them without any help."""

    environment: Environment = "development"
    service_name: str = "guide-63"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: LogLevel = "INFO"
    debug: bool = False
    cors_origins: list[str] = Field(default_factory=list)
    session_ttl_seconds: int = Field(default=3600, ge=60, le=7 * 24 * 3600)
    database_url: Optional[SecretStr] = None
    api_key_current: Optional[SecretStr] = None
    api_key_previous: Optional[SecretStr] = None
    api_key_previous_expires_at: Optional[datetime] = None
    # Provenance per field: "env" | "file" | "default" |
    # "dev-placeholder". Metadata, never a secret value.
    sources: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


def _fingerprint(secret: Optional[SecretStr]) -> Optional[str]:
    """Short SHA-256 prefix so replicas can be compared
    for 'same secret?' without revealing it. Only safe
    for high-entropy values; weak ones are refused in
    production before this matters."""
    if secret is None:
        return None
    digest = hashlib.sha256(
        secret.get_secret_value().encode("utf-8")
    ).hexdigest()
    return digest[:8]


def _parse_bool(name: str, raw: str, problems: list[str]) -> Optional[bool]:
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    problems.append(f"{name} must be one of true/false/yes/no/on/off/1/0")
    return None


def _parse_int(
    name: str,
    raw: str,
    problems: list[str],
    *,
    minimum: int,
    maximum: int,
) -> Optional[int]:
    try:
        value = int(raw.strip(), 10)
    except ValueError:
        problems.append(f"{name} must be an integer")
        return None
    if not minimum <= value <= maximum:
        problems.append(f"{name} must be between {minimum} and {maximum}")
        return None
    return value


def _read_secret_file(name: str, path_text: str, problems: list[str]) -> Optional[str]:
    path = Path(path_text)
    try:
        # Bounded read: a secret file is small; a huge one
        # is a misconfiguration, not a secret.
        with path.open("rb") as handle:
            raw = handle.read(MAX_SECRET_FILE_BYTES + 1)
    except OSError:
        problems.append(f"{name} points at a file that cannot be read")
        return None
    if len(raw) > MAX_SECRET_FILE_BYTES:
        problems.append(f"{name} file is larger than {MAX_SECRET_FILE_BYTES} bytes")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        problems.append(f"{name} file is not valid UTF-8")
        return None
    # Strip exactly one trailing newline (editors add one).
    # Anything else is part of the secret.
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if not text:
        problems.append(f"{name} file is empty")
        return None
    return text


def _secret_value(
    env: Mapping[str, str],
    field_name: str,
    variable: str,
    problems: list[str],
    sources: dict[str, str],
) -> Optional[str]:
    """Resolve one secret from ``VAR`` or ``VAR_FILE``.

    Both set is an error: precedence puzzles around
    secrets end with the wrong one live. An empty value
    counts as unset only when it comes from neither —
    explicitly empty is a mistake worth naming.
    """
    direct = env.get(variable)
    file_var = f"{variable}_FILE"
    file_path = env.get(file_var)
    if direct is not None and file_path is not None:
        problems.append(f"set only one of {variable} and {file_var}, not both")
        return None
    if file_path is not None:
        value = _read_secret_file(file_var, file_path, problems)
        if value is not None:
            sources[field_name] = "file"
        return value
    if direct is not None:
        if direct == "":
            problems.append(f"{variable} is set but empty")
            return None
        sources[field_name] = "env"
        return direct
    return None


def _check_secret_strength(
    variable: str,
    value: Optional[str],
    *,
    production: bool,
    problems: list[str],
    warnings: list[str],
) -> None:
    if value is None:
        return
    weak = (
        value.strip().lower() in WEAK_SECRET_VALUES
        or len(set(value)) < 8
    )
    short = len(value) < MIN_PRODUCTION_SECRET_LENGTH
    if production and (weak or short):
        problems.append(
            f"{variable} is too weak for production "
            f"(needs at least {MIN_PRODUCTION_SECRET_LENGTH} "
            "characters and must not be a placeholder)"
        )
    elif weak or short:
        warnings.append(
            f"{variable} is short or placeholder-like; "
            "production would refuse it"
        )


def load_settings(
    env: Optional[Mapping[str, str]] = None,
    *,
    now: Optional[datetime] = None,
) -> Settings:
    """Parse and validate settings from ``env`` (default
    ``os.environ``). Raises ``ConfigError`` listing every
    problem; never includes a secret value in a message.

    Call this once at startup and let it raise: refusing
    to start is the feature.
    """
    source_env: Mapping[str, str] = os.environ if env is None else env
    moment = now or datetime.now(timezone.utc)
    problems: list[str] = []
    warnings: list[str] = []
    sources: dict[str, str] = {}

    for name in sorted(source_env):
        if name.startswith(ENV_PREFIX) and name not in KNOWN_VARIABLES:
            problems.append(
                f"unknown variable {name} (typo? known names are "
                "documented in /config/env-example)"
            )

    raw_env = source_env.get("APP_ENV", "development").strip().lower()
    if raw_env not in ("development", "test", "production"):
        problems.append("APP_ENV must be development, test, or production")
        raw_env = "development"
    environment: Environment = raw_env  # type: ignore[assignment]
    production = environment == "production"
    sources["environment"] = "env" if "APP_ENV" in source_env else "default"

    values: dict[str, Any] = {"environment": environment}

    for field_name, variable in (
        ("service_name", "APP_SERVICE_NAME"),
        ("host", "APP_HOST"),
    ):
        raw = source_env.get(variable)
        if raw is not None:
            if not raw.strip():
                problems.append(f"{variable} is set but empty")
            else:
                values[field_name] = raw.strip()
                sources[field_name] = "env"
        else:
            sources[field_name] = "default"

    raw_port = source_env.get("APP_PORT")
    if raw_port is not None:
        port = _parse_int("APP_PORT", raw_port, problems, minimum=1, maximum=65535)
        if port is not None:
            values["port"] = port
            sources["port"] = "env"
    else:
        sources["port"] = "default"

    raw_level = source_env.get("APP_LOG_LEVEL")
    if raw_level is not None:
        level = raw_level.strip().upper()
        if level in ("DEBUG", "INFO", "WARNING", "ERROR"):
            values["log_level"] = level
            sources["log_level"] = "env"
        else:
            problems.append("APP_LOG_LEVEL must be DEBUG, INFO, WARNING, or ERROR")
    else:
        sources["log_level"] = "default"

    raw_debug = source_env.get("APP_DEBUG")
    debug = False
    if raw_debug is not None:
        parsed = _parse_bool("APP_DEBUG", raw_debug, problems)
        if parsed is not None:
            debug = parsed
            sources["debug"] = "env"
    else:
        sources["debug"] = "default"
    values["debug"] = debug
    if production and debug:
        problems.append("APP_DEBUG must not be true in production")

    raw_cors = source_env.get("APP_CORS_ORIGINS")
    origins: list[str] = []
    if raw_cors is not None:
        origins = [item.strip() for item in raw_cors.split(",") if item.strip()]
        sources["cors_origins"] = "env"
        for origin in origins:
            if origin != "*" and not re.match(r"^https?://[^/\s]+$", origin):
                problems.append(
                    "APP_CORS_ORIGINS entries must be origins like "
                    "https://app.example.com (no path)"
                )
                break
    else:
        sources["cors_origins"] = "default"
    values["cors_origins"] = origins
    if production and "*" in origins:
        problems.append("APP_CORS_ORIGINS must not contain * in production")

    raw_ttl = source_env.get("APP_SESSION_TTL_SECONDS")
    if raw_ttl is not None:
        ttl = _parse_int(
            "APP_SESSION_TTL_SECONDS", raw_ttl, problems,
            minimum=60, maximum=7 * 24 * 3600,
        )
        if ttl is not None:
            values["session_ttl_seconds"] = ttl
            sources["session_ttl_seconds"] = "env"
    else:
        sources["session_ttl_seconds"] = "default"

    database_url = _secret_value(
        source_env, "database_url", "APP_DATABASE_URL", problems, sources
    )
    api_key_current = _secret_value(
        source_env, "api_key_current", "APP_API_KEY_CURRENT", problems, sources
    )
    api_key_previous = _secret_value(
        source_env, "api_key_previous", "APP_API_KEY_PREVIOUS", problems, sources
    )

    expires_at: Optional[datetime] = None
    raw_expiry = source_env.get("APP_API_KEY_PREVIOUS_EXPIRES_AT")
    if raw_expiry is not None:
        try:
            expires_at = datetime.fromisoformat(
                raw_expiry.strip().replace("Z", "+00:00")
            )
        except ValueError:
            problems.append(
                "APP_API_KEY_PREVIOUS_EXPIRES_AT must be an ISO 8601 datetime"
            )
        else:
            if expires_at.tzinfo is None:
                problems.append(
                    "APP_API_KEY_PREVIOUS_EXPIRES_AT must include a timezone"
                )
                expires_at = None
            else:
                sources["api_key_previous_expires_at"] = "env"
    if api_key_previous is not None and raw_expiry is None:
        problems.append(
            "APP_API_KEY_PREVIOUS requires "
            "APP_API_KEY_PREVIOUS_EXPIRES_AT (rotation overlap "
            "must have a stated end)"
        )
    if api_key_previous is None and raw_expiry is not None:
        problems.append(
            "APP_API_KEY_PREVIOUS_EXPIRES_AT is set but "
            "APP_API_KEY_PREVIOUS is not"
        )
    if expires_at is not None and expires_at <= moment:
        # An already-expired previous key is dead weight
        # that looks like rotation cover. Refuse it so it
        # gets removed instead of trusted.
        problems.append(
            "APP_API_KEY_PREVIOUS_EXPIRES_AT is in the past; "
            "remove the previous key instead of keeping it"
        )

    if production:
        if database_url is None and not any(
            "APP_DATABASE_URL" in p for p in problems
        ):
            problems.append("APP_DATABASE_URL (or _FILE) is required in production")
        if api_key_current is None and not any(
            "APP_API_KEY_CURRENT" in p for p in problems
        ):
            problems.append(
                "APP_API_KEY_CURRENT (or _FILE) is required in production"
            )
    else:
        if database_url is None:
            database_url = DEV_DATABASE_URL
            sources["database_url"] = "dev-placeholder"
            warnings.append(
                "APP_DATABASE_URL not set; using a dev-only placeholder"
            )
        if api_key_current is None:
            api_key_current = DEV_API_KEY
            sources["api_key_current"] = "dev-placeholder"
            warnings.append(
                "APP_API_KEY_CURRENT not set; using a dev-only placeholder"
            )

    if database_url is not None:
        scheme = urlsplit(database_url).scheme
        if scheme not in ("postgresql", "postgres", "mysql", "sqlite"):
            problems.append(
                "APP_DATABASE_URL scheme must be postgresql, "
                "postgres, mysql, or sqlite"
            )
    if sources.get("api_key_current") != "dev-placeholder":
        _check_secret_strength(
            "APP_API_KEY_CURRENT", api_key_current,
            production=production, problems=problems, warnings=warnings,
        )
    _check_secret_strength(
        "APP_API_KEY_PREVIOUS", api_key_previous,
        production=production, problems=problems, warnings=warnings,
    )
    if (
        api_key_current is not None
        and api_key_previous is not None
        and hmac.compare_digest(api_key_current, api_key_previous)
    ):
        problems.append(
            "APP_API_KEY_PREVIOUS must differ from APP_API_KEY_CURRENT"
        )

    if problems:
        raise ConfigError(problems)

    values.update(
        database_url=SecretStr(database_url) if database_url else None,
        api_key_current=SecretStr(api_key_current) if api_key_current else None,
        api_key_previous=(
            SecretStr(api_key_previous) if api_key_previous else None
        ),
        api_key_previous_expires_at=expires_at,
        sources=sources,
        warnings=warnings,
    )
    return Settings(**values)


# ---------------------------------------------------------------------------
# .env handling and the committed example file
# ---------------------------------------------------------------------------

ENV_EXAMPLE = """\
# Copy to .env for local development only. .env is
# git-ignored and must never be committed; this example
# carries placeholders, never real values. In production,
# inject variables from the platform or a secret store,
# and prefer the _FILE form where secrets are mounted.

APP_ENV=development
APP_SERVICE_NAME=guide-63
APP_HOST=127.0.0.1
APP_PORT=8000
APP_LOG_LEVEL=INFO
APP_DEBUG=false
APP_CORS_ORIGINS=https://app.example.com
APP_SESSION_TTL_SECONDS=3600

# Secrets: set the value OR the _FILE path, never both.
APP_DATABASE_URL=postgresql://app:REPLACE_ME@db.internal:5432/app
# APP_DATABASE_URL_FILE=/run/secrets/database_url
APP_API_KEY_CURRENT=REPLACE_WITH_AT_LEAST_32_RANDOM_CHARACTERS
# APP_API_KEY_CURRENT_FILE=/run/secrets/api_key_current

# Only during rotation: the old key, with a stated end
# to the overlap window. Remove both lines afterwards.
# APP_API_KEY_PREVIOUS=REPLACE_WITH_THE_OLD_KEY
# APP_API_KEY_PREVIOUS_FILE=/run/secrets/api_key_previous
# APP_API_KEY_PREVIOUS_EXPIRES_AT=2027-01-15T00:00:00+00:00
"""

_DOTENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse ``.env`` text: ``KEY=value`` lines, ``#``
    comments, optional ``export``, optional matching
    single/double quotes. Malformed lines raise
    ``ConfigError`` naming the line number, never its
    content (the content might be a secret)."""
    values: dict[str, str] = {}
    problems: list[str] = []
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _DOTENV_LINE_RE.match(line)
        if match is None:
            problems.append(f".env line {number} is not KEY=value")
            continue
        name, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in values:
            problems.append(f".env line {number} repeats {name}")
            continue
        values[name] = value
    if problems:
        raise ConfigError(problems)
    return values


def merge_env(
    environ: Mapping[str, str], dotenv: Mapping[str, str]
) -> dict[str, str]:
    """Real environment wins over ``.env``: a value the
    platform injected must never be shadowed by a file
    that happened to be in the image."""
    merged = dict(dotenv)
    merged.update(environ)
    return merged


# ---------------------------------------------------------------------------
# Redacted views and log scrubbing
# ---------------------------------------------------------------------------


def _secret_view(secret: Optional[SecretStr], source: Optional[str]) -> dict[str, Any]:
    if secret is None:
        return {"set": False, "source": source}
    return {
        "set": True,
        "length": len(secret.get_secret_value()),
        "fingerprint": _fingerprint(secret),
        "source": source,
    }


def _database_url_view(settings: Settings) -> dict[str, Any]:
    view = _secret_view(settings.database_url, settings.sources.get("database_url"))
    if settings.database_url is not None:
        parts = urlsplit(settings.database_url.get_secret_value())
        # Scheme and host only: enough to answer "which
        # database am I pointed at", nothing to log in with.
        view["scheme"] = parts.scheme
        view["host"] = parts.hostname
    return view


def effective_config(settings: Settings) -> dict[str, Any]:
    """The debugging dump: every setting, secrets as
    metadata only. Safe to paste into an incident thread."""
    return {
        "environment": settings.environment,
        "service_name": settings.service_name,
        "host": settings.host,
        "port": settings.port,
        "log_level": settings.log_level,
        "debug": settings.debug,
        "cors_origins": list(settings.cors_origins),
        "session_ttl_seconds": settings.session_ttl_seconds,
        "database_url": _database_url_view(settings),
        "api_key_current": _secret_view(
            settings.api_key_current, settings.sources.get("api_key_current")
        ),
        "api_key_previous": _secret_view(
            settings.api_key_previous, settings.sources.get("api_key_previous")
        ),
        "api_key_previous_expires_at": (
            settings.api_key_previous_expires_at.isoformat()
            if settings.api_key_previous_expires_at
            else None
        ),
        "sources": dict(settings.sources),
        "warnings": list(settings.warnings),
    }


def scrub(text: str, settings: Settings) -> str:
    """Remove known secret values from arbitrary text
    before it is logged or returned. Defence in depth
    for exception messages that embed a connection
    string; the primary defence is never putting secrets
    in messages at all."""
    cleaned = text
    for field_name in SECRET_FIELDS:
        secret = getattr(settings, field_name)
        if secret is not None:
            value = secret.get_secret_value()
            if value:
                cleaned = cleaned.replace(value, "[redacted]")
    # A database URL's password on its own, in case only
    # part of the URL reached the message.
    if settings.database_url is not None:
        password = urlsplit(
            settings.database_url.get_secret_value()
        ).password
        if password:
            cleaned = cleaned.replace(password, "[redacted]")
    return cleaned


def startup_log_line(settings: Settings) -> str:
    """One line that is safe to log at boot and answers
    the first incident question: what config is live?"""
    view = effective_config(settings)
    return (
        f"starting {settings.service_name} env={settings.environment} "
        f"host={settings.host} port={settings.port} "
        f"log_level={settings.log_level} debug={settings.debug} "
        f"db={view['database_url'].get('scheme')}://"
        f"{view['database_url'].get('host')} "
        f"api_key_fingerprint={view['api_key_current'].get('fingerprint')} "
        f"warnings={len(settings.warnings)}"
    )


# ---------------------------------------------------------------------------
# Rotation: accept old and new during a stated overlap
# ---------------------------------------------------------------------------


@dataclass
class SecretRotator:
    """Current key plus an optional previous key with an
    expiry. Verification is constant-time and reports
    which slot matched, so callers still on the old key
    are countable before the window closes."""

    current: SecretStr
    previous: Optional[SecretStr] = None
    previous_expires_at: Optional[datetime] = None
    counters: Counter = field(default_factory=Counter)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def from_settings(cls, settings: Settings) -> "SecretRotator":
        if settings.api_key_current is None:
            raise ConfigError(["APP_API_KEY_CURRENT is required to verify keys"])
        return cls(
            current=settings.api_key_current,
            previous=settings.api_key_previous,
            previous_expires_at=settings.api_key_previous_expires_at,
        )

    def verify(
        self, presented: Optional[str], *, now: Optional[datetime] = None
    ) -> Optional[KeySlot]:
        """Return the matching slot, or ``None``. An
        expired previous key never matches, even if
        nobody retired it."""
        moment = now or datetime.now(timezone.utc)
        with self._lock:
            if not presented:
                self.counters["rejected_missing"] += 1
                return None
            if hmac.compare_digest(
                presented, self.current.get_secret_value()
            ):
                self.counters["accepted_current"] += 1
                return "current"
            if self.previous is not None and hmac.compare_digest(
                presented, self.previous.get_secret_value()
            ):
                if (
                    self.previous_expires_at is not None
                    and moment < self.previous_expires_at
                ):
                    self.counters["accepted_previous"] += 1
                    return "previous"
                self.counters["rejected_expired_previous"] += 1
                return None
            self.counters["rejected_unknown"] += 1
            return None

    def begin_rotation(
        self,
        new_key: str,
        *,
        overlap: timedelta,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Promote ``new_key`` to current; the old current
        becomes previous until ``now + overlap``. Refuses
        a same-key 'rotation' and a non-positive overlap —
        both are how rotations silently do nothing."""
        moment = now or datetime.now(timezone.utc)
        problems: list[str] = []
        warnings: list[str] = []
        _check_secret_strength(
            "new_api_key", new_key,
            production=True, problems=problems, warnings=warnings,
        )
        if hmac.compare_digest(new_key, self.current.get_secret_value()):
            problems.append("new key must differ from the current key")
        if overlap <= timedelta(0):
            problems.append("overlap must be positive")
        if problems:
            raise ConfigError(problems)
        with self._lock:
            self.previous = self.current
            self.previous_expires_at = moment + overlap
            self.current = SecretStr(new_key)
            self.counters["rotations_started"] += 1
            return self.status(now=moment)

    def retire_previous(self) -> dict[str, Any]:
        """End the overlap early: the previous key stops
        working immediately."""
        with self._lock:
            had_previous = self.previous is not None
            self.previous = None
            self.previous_expires_at = None
            if had_previous:
                self.counters["previous_retired"] += 1
            return self.status()

    def status(self, *, now: Optional[datetime] = None) -> dict[str, Any]:
        moment = now or datetime.now(timezone.utc)
        previous_active = (
            self.previous is not None
            and self.previous_expires_at is not None
            and moment < self.previous_expires_at
        )
        return {
            "current": _secret_view(self.current, None),
            "previous": _secret_view(self.previous, None),
            "previous_active": previous_active,
            "previous_expires_at": (
                self.previous_expires_at.isoformat()
                if self.previous_expires_at
                else None
            ),
            "counters": dict(self.counters),
        }


# ---------------------------------------------------------------------------
# Demo service
# ---------------------------------------------------------------------------

# Loaded once at import: bad production config refuses to
# start here, before any traffic. Dev runs on labelled
# placeholders so a fresh clone works with zero setup.
settings = load_settings()
rotator = SecretRotator.from_settings(settings)
_generation = 1
_state_lock = threading.Lock()


def _require_admin(x_actor_roles: Optional[str]) -> None:
    # Demo stand-in for authentication (module 14 does the
    # real JWT version). Even redacted config metadata is
    # admin-only: it tells an attacker what to aim at.
    roles = {
        role.strip() for role in (x_actor_roles or "").split(",") if role.strip()
    }
    if "admin" not in roles:
        raise HTTPException(status_code=403, detail="admin role required")


app = FastAPI(title="63 — Configuration and Secrets")


class RotateIn(BaseModel):
    # SecretStr in the request model too, so a validation
    # error or a logged body cannot echo the new key.
    new_api_key: SecretStr
    overlap_seconds: int = Field(default=3600, ge=1, le=30 * 24 * 3600)


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "module": "63_configuration_secrets",
        "environment": settings.environment,
        "try": [
            "/health",
            "/config/effective (admin)",
            "/config/env-example",
            "POST /auth/check-api-key",
            "/rotation/status (admin)",
            "/stats",
        ],
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "environment": settings.environment,
        "config_generation": _generation,
        "secrets_set": {
            name: getattr(settings, name) is not None for name in SECRET_FIELDS
        },
        "warnings": len(settings.warnings),
    }


@app.get("/config/effective")
def config_effective(
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    return {"generation": _generation, "config": effective_config(settings)}


@app.get("/config/env-example", response_class=PlainTextResponse)
def config_env_example() -> str:
    """The committed ``.env.example``: every variable,
    placeholders only. Safe to serve because it contains
    no real value by construction."""
    return ENV_EXAMPLE


@app.post("/auth/check-api-key")
def check_api_key(
    x_api_key: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Verify a presented key against current/previous.
    The response names the slot, never the key; a
    previous-slot match is flagged so the caller knows
    to move before the overlap window closes."""
    slot = rotator.verify(x_api_key)
    if slot is None:
        raise HTTPException(status_code=401, detail="invalid api key")
    body: dict[str, Any] = {"accepted": True, "key_slot": slot}
    if slot == "previous":
        body["rotation_notice"] = (
            "this key is the previous one; move to the current "
            "key before the overlap window closes"
        )
    return body


@app.get("/rotation/status")
def rotation_status(
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    return rotator.status()


@app.post("/rotation/begin")
def rotation_begin(
    body: RotateIn,
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    try:
        return rotator.begin_rotation(
            body.new_api_key.get_secret_value(),
            overlap=timedelta(seconds=body.overlap_seconds),
        )
    except ConfigError as exc:
        raise HTTPException(status_code=422, detail=exc.problems) from exc


@app.post("/rotation/retire-previous")
def rotation_retire_previous(
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    return rotator.retire_previous()


@app.post("/config/reload")
def config_reload(
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Re-read the environment and swap atomically: the
    whole new settings object validates first, or the
    old one stays live untouched. Reports changed field
    names only."""
    global settings, rotator, _generation
    _require_admin(x_actor_roles)
    try:
        candidate = load_settings()
    except ConfigError as exc:
        raise HTTPException(status_code=422, detail=exc.problems) from exc
    with _state_lock:
        before = effective_config(settings)
        after = effective_config(candidate)
        changed = sorted(
            name for name in after if before.get(name) != after.get(name)
        )
        settings = candidate
        rotator = SecretRotator.from_settings(candidate)
        _generation += 1
        return {"generation": _generation, "changed_fields": changed}


@app.get("/stats")
def stats() -> dict[str, Any]:
    return {
        "config_generation": _generation,
        "environment": settings.environment,
        "rotation": rotator.status(),
        "startup_log_line": startup_log_line(settings),
    }


@app.post("/reset")
def reset() -> dict[str, str]:
    """Demo-only reset to dev-placeholder settings; a
    real service has no such route."""
    global settings, rotator, _generation
    with _state_lock:
        settings = load_settings({})
        rotator = SecretRotator.from_settings(settings)
        _generation = 1
    return {"status": "reset"}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Actor-Roles": "admin"}
STRONG_KEY = "k7f2-9Qx4-mZ8p-L3vN-rT6w-Y1sD-hJ5b"
NEWER_KEY = "p4wR-8nK2-xQ7m-V5tZ-jH9d-F3sL-cB6y"
PROD_ENV = {
    "APP_ENV": "production",
    "APP_DATABASE_URL": "postgresql://app:s3cret-pw@db.internal:5432/app",
    "APP_API_KEY_CURRENT": STRONG_KEY,
    "APP_CORS_ORIGINS": "https://app.example.com",
}


def test_dev_defaults_are_labelled_placeholders() -> None:
    loaded = load_settings({})
    assert loaded.environment == "development"
    assert loaded.sources["api_key_current"] == "dev-placeholder"
    assert loaded.sources["database_url"] == "dev-placeholder"
    assert len(loaded.warnings) == 2


def test_production_requires_secrets_and_lists_every_problem() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings({"APP_ENV": "production", "APP_DEBUG": "true"})
    problems = excinfo.value.problems
    assert any("APP_DATABASE_URL" in p for p in problems)
    assert any("APP_API_KEY_CURRENT" in p for p in problems)
    assert any("APP_DEBUG" in p for p in problems)
    assert len(problems) == 3


def test_production_happy_path_and_provenance() -> None:
    loaded = load_settings(PROD_ENV)
    assert loaded.is_production
    assert loaded.sources["api_key_current"] == "env"
    assert loaded.cors_origins == ["https://app.example.com"]
    assert loaded.warnings == []


def test_unknown_variable_is_a_typo_error() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings({"APP_DATABSE_URL": "postgresql://x"})
    assert any("APP_DATABSE_URL" in p for p in excinfo.value.problems)


def test_weak_or_short_production_key_refused_without_echoing_it() -> None:
    env = dict(PROD_ENV, APP_API_KEY_CURRENT="changeme")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(env)
    assert "changeme" not in str(excinfo.value)
    assert any("too weak" in p for p in excinfo.value.problems)


def test_production_refuses_wildcard_cors_and_bad_types() -> None:
    env = dict(
        PROD_ENV,
        APP_CORS_ORIGINS="*",
        APP_PORT="not-a-port",
        APP_LOG_LEVEL="chatty",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_settings(env)
    text = str(excinfo.value)
    assert "APP_CORS_ORIGINS" in text
    assert "APP_PORT" in text
    assert "APP_LOG_LEVEL" in text


def test_secret_file_form_and_both_forms_refused(tmp_path: Any) -> None:
    key_file = tmp_path / "api_key"
    key_file.write_text(STRONG_KEY + "\n", encoding="utf-8")
    env = {
        k: v for k, v in PROD_ENV.items() if k != "APP_API_KEY_CURRENT"
    }
    env["APP_API_KEY_CURRENT_FILE"] = str(key_file)
    loaded = load_settings(env)
    assert loaded.sources["api_key_current"] == "file"
    assert loaded.api_key_current is not None
    assert loaded.api_key_current.get_secret_value() == STRONG_KEY

    env["APP_API_KEY_CURRENT"] = NEWER_KEY
    with pytest.raises(ConfigError) as excinfo:
        load_settings(env)
    assert any("not both" in p for p in excinfo.value.problems)


def test_secret_file_missing_or_empty_is_named_not_echoed(
    tmp_path: Any,
) -> None:
    empty = tmp_path / "empty"
    empty.write_text("", encoding="utf-8")
    for path in (str(tmp_path / "nope"), str(empty)):
        with pytest.raises(ConfigError) as excinfo:
            load_settings({"APP_API_KEY_CURRENT_FILE": path})
        assert "APP_API_KEY_CURRENT_FILE" in str(excinfo.value)


def test_previous_key_needs_expiry_and_must_differ() -> None:
    with pytest.raises(ConfigError):
        load_settings(dict(PROD_ENV, APP_API_KEY_PREVIOUS=NEWER_KEY))
    future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    with pytest.raises(ConfigError) as excinfo:
        load_settings(
            dict(
                PROD_ENV,
                APP_API_KEY_PREVIOUS=STRONG_KEY,
                APP_API_KEY_PREVIOUS_EXPIRES_AT=future,
            )
        )
    assert any("must differ" in p for p in excinfo.value.problems)
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with pytest.raises(ConfigError) as excinfo:
        load_settings(
            dict(
                PROD_ENV,
                APP_API_KEY_PREVIOUS=NEWER_KEY,
                APP_API_KEY_PREVIOUS_EXPIRES_AT=past,
            )
        )
    assert any("in the past" in p for p in excinfo.value.problems)


def test_repr_and_dump_mask_secrets() -> None:
    loaded = load_settings(PROD_ENV)
    assert STRONG_KEY not in repr(loaded)
    assert "s3cret-pw" not in repr(loaded)
    dumped = loaded.model_dump()
    assert STRONG_KEY not in str(dumped)
    assert dumped["api_key_current"] is not None
    assert "**********" in str(dumped["api_key_current"])


def test_effective_config_shows_metadata_not_values() -> None:
    view = effective_config(load_settings(PROD_ENV))
    assert view["api_key_current"]["set"] is True
    assert view["api_key_current"]["length"] == len(STRONG_KEY)
    assert len(view["api_key_current"]["fingerprint"]) == 8
    assert view["database_url"]["scheme"] == "postgresql"
    assert view["database_url"]["host"] == "db.internal"
    rendered = str(view)
    assert STRONG_KEY not in rendered
    assert "s3cret-pw" not in rendered


def test_fingerprint_matches_same_secret_across_replicas() -> None:
    one = effective_config(load_settings(PROD_ENV))
    two = effective_config(load_settings(dict(PROD_ENV)))
    assert (
        one["api_key_current"]["fingerprint"]
        == two["api_key_current"]["fingerprint"]
    )


def test_scrub_removes_secret_values_and_db_password() -> None:
    loaded = load_settings(PROD_ENV)
    message = f"connect failed key={STRONG_KEY} pw=s3cret-pw retrying"
    cleaned = scrub(message, loaded)
    assert STRONG_KEY not in cleaned
    assert "s3cret-pw" not in cleaned
    assert cleaned.count("[redacted]") == 2


def test_startup_log_line_is_safe() -> None:
    line = startup_log_line(load_settings(PROD_ENV))
    assert "env=production" in line
    assert STRONG_KEY not in line
    assert "s3cret-pw" not in line


def test_dotenv_parsing_quotes_comments_and_duplicates() -> None:
    parsed = parse_dotenv(
        "# comment\nAPP_PORT=9000\nexport APP_DEBUG='true'\n"
        'APP_SERVICE_NAME="my svc"\n'
    )
    assert parsed == {
        "APP_PORT": "9000",
        "APP_DEBUG": "true",
        "APP_SERVICE_NAME": "my svc",
    }
    with pytest.raises(ConfigError):
        parse_dotenv("APP_PORT=1\nAPP_PORT=2\n")
    with pytest.raises(ConfigError) as excinfo:
        parse_dotenv("not a setting with secret-value\n")
    assert "secret-value" not in str(excinfo.value)


def test_real_environment_wins_over_dotenv() -> None:
    merged = merge_env({"APP_PORT": "8000"}, {"APP_PORT": "9000", "X": "1"})
    assert merged == {"APP_PORT": "8000", "X": "1"}


def test_env_example_documents_every_variable_with_placeholders() -> None:
    for name in KNOWN_VARIABLES:
        assert name in ENV_EXAMPLE, name
    assert STRONG_KEY not in ENV_EXAMPLE


def test_rotation_overlap_accepts_both_then_expires() -> None:
    start = datetime(2026, 12, 30, tzinfo=timezone.utc)
    rotator = SecretRotator(current=SecretStr(STRONG_KEY))
    status = rotator.begin_rotation(
        NEWER_KEY, overlap=timedelta(hours=1), now=start
    )
    assert status["previous_active"] is True
    assert rotator.verify(NEWER_KEY, now=start) == "current"
    assert rotator.verify(STRONG_KEY, now=start) == "previous"
    later = start + timedelta(hours=2)
    assert rotator.verify(STRONG_KEY, now=later) is None
    assert rotator.counters["accepted_previous"] == 1
    assert rotator.counters["rejected_expired_previous"] == 1
    assert STRONG_KEY not in str(rotator.status(now=start))
    assert NEWER_KEY not in str(rotator.status(now=start))


def test_rotation_refuses_same_weak_or_no_overlap() -> None:
    rotator = SecretRotator(current=SecretStr(STRONG_KEY))
    for new_key, overlap in (
        (STRONG_KEY, timedelta(hours=1)),
        ("short", timedelta(hours=1)),
        (NEWER_KEY, timedelta(0)),
    ):
        with pytest.raises(ConfigError):
            rotator.begin_rotation(new_key, overlap=overlap)
    assert rotator.verify(STRONG_KEY) == "current"


def test_retire_previous_ends_overlap_immediately() -> None:
    rotator = SecretRotator(current=SecretStr(STRONG_KEY))
    rotator.begin_rotation(NEWER_KEY, overlap=timedelta(days=7))
    assert rotator.verify(STRONG_KEY) == "previous"
    rotator.retire_previous()
    assert rotator.verify(STRONG_KEY) is None
    assert rotator.verify(NEWER_KEY) == "current"
    assert rotator.verify(None) is None
    assert rotator.verify("wrong-key-that-is-long-enough-1234") is None


@pytest.fixture()
def client() -> Any:
    with TestClient(app) as test_client:
        test_client.post("/reset")
        yield test_client


def test_health_and_effective_config_endpoints(client: TestClient) -> None:
    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["secrets_set"]["api_key_current"] is True
    assert client.get("/config/effective").status_code == 403
    view = client.get("/config/effective", headers=ADMIN)
    assert view.status_code == 200
    assert DEV_API_KEY not in view.text
    assert view.json()["config"]["api_key_current"]["source"] == (
        "dev-placeholder"
    )
    example = client.get("/config/env-example")
    assert example.status_code == 200
    assert "APP_API_KEY_CURRENT" in example.text


def test_check_api_key_and_rotation_endpoints(client: TestClient) -> None:
    ok = client.post(
        "/auth/check-api-key", headers={"X-Api-Key": DEV_API_KEY}
    )
    assert ok.json() == {"accepted": True, "key_slot": "current"}
    assert (
        client.post("/auth/check-api-key", headers={"X-Api-Key": "nope"})
        .status_code
        == 401
    )
    assert client.post("/auth/check-api-key").status_code == 401

    rotated = client.post(
        "/rotation/begin",
        json={"new_api_key": STRONG_KEY, "overlap_seconds": 3600},
        headers=ADMIN,
    )
    assert rotated.status_code == 200
    assert STRONG_KEY not in rotated.text
    previous = client.post(
        "/auth/check-api-key", headers={"X-Api-Key": DEV_API_KEY}
    )
    assert previous.json()["key_slot"] == "previous"
    assert "rotation_notice" in previous.json()

    client.post("/rotation/retire-previous", headers=ADMIN)
    assert (
        client.post(
            "/auth/check-api-key", headers={"X-Api-Key": DEV_API_KEY}
        ).status_code
        == 401
    )
    current = client.post(
        "/auth/check-api-key", headers={"X-Api-Key": STRONG_KEY}
    )
    assert current.json()["key_slot"] == "current"


def test_reload_is_atomic_and_reports_changed_names(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setenv("APP_SERVICE_NAME", "renamed-service")
    reloaded = client.post("/config/reload", headers=ADMIN)
    assert reloaded.status_code == 200
    assert "service_name" in reloaded.json()["changed_fields"]
    generation = reloaded.json()["generation"]

    monkeypatch.setenv("APP_PORT", "not-a-port")
    refused = client.post("/config/reload", headers=ADMIN)
    assert refused.status_code == 422
    assert client.get("/health").json()["config_generation"] == generation
    view = client.get("/config/effective", headers=ADMIN).json()
    assert view["config"]["service_name"] == "renamed-service"


def test_works_under_hub_mount() -> None:
    hub = FastAPI()
    hub.mount("/63", app)
    with TestClient(hub) as mounted:
        mounted.post("/63/reset")
        assert mounted.get("/63/health").json()["status"] == "ok"
        ok = mounted.post(
            "/63/auth/check-api-key", headers={"X-Api-Key": DEV_API_KEY}
        )
        assert ok.json()["key_slot"] == "current"
