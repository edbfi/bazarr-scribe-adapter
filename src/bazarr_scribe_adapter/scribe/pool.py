"""Preflight distinct ElevenLabs quotas while the caller holds job.lock."""

import logging
import math
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, cast

import httpx

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

logger = logging.getLogger(__name__)
_SUBSCRIPTION = "https://api.elevenlabs.io/v1/user/subscription"
_SPACING = 1.0


class PoolUnavailable(Exception):
    """No account can safely be used for this upload."""


@dataclass(frozen=True)
class Account:
    name: str
    key_file: Path = field(repr=False)
    credits_per_hour: int
    reserve_credits: int = 0

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", self.name):
            raise ValueError("invalid account name")
        if type(self.credits_per_hour) is not int or self.credits_per_hour <= 0:
            raise ValueError("credits_per_hour must be a positive integer")
        if type(self.reserve_credits) is not int or self.reserve_credits < 0:
            raise ValueError("reserve_credits must be a nonnegative integer")


@dataclass(frozen=True)
class Selection:
    name: str
    key: str = field(repr=False)


def read_key(path: Path) -> str:
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError, ValueError:
        raise PoolUnavailable("ElevenLabs key is unavailable") from None
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise PoolUnavailable("ElevenLabs key is invalid")
    return key


@contextmanager
def _connect(state_dir: Path) -> Generator[sqlite3.Connection]:
    try:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(state_dir / "pool.sqlite3", autocommit=True)) as conn:
            _ = conn.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    name TEXT PRIMARY KEY, ready REAL DEFAULT 0, last_used REAL DEFAULT 0,
                    get_failures INTEGER DEFAULT 0, post_failures INTEGER DEFAULT 0
                )
            """)
            yield conn
    except OSError, sqlite3.Error:
        raise PoolUnavailable("Account selection unavailable") from None


def _reserve(conn: sqlite3.Connection, name: str) -> float | None:
    """Reserve one request before I/O, even if a transport failure follows."""
    now = time.time()
    row = cast(
        "tuple[float] | None",
        conn.execute(
            """INSERT INTO accounts (name, ready) VALUES (?, ?)
               ON CONFLICT(name) DO UPDATE SET ready = excluded.ready WHERE ready <= ?
               RETURNING last_used""",
            (name, now + _SPACING, now),
        ).fetchone(),
    )
    return row[0] if row else None


def wait_for_spacing() -> None:
    """Let the request spacing lapse before the next request from this job."""
    time.sleep(_SPACING)


def select_single(key_file: Path, state_dir: Path) -> Selection:
    """Legacy mode requires only transcription access, without subscription reads."""
    selected = Selection("@single", read_key(key_file))
    with _connect(state_dir) as conn:
        if _reserve(conn, selected.name) is None:
            raise PoolUnavailable("ElevenLabs account cooling down")
    return selected


def _delay(response: httpx.Response, failures: int) -> float:
    try:
        retry = response.headers["Retry-After"]
        if retry.isascii() and retry.isdecimal():
            return max(_SPACING, float(int(retry)))
        return max(_SPACING, parsedate_to_datetime(retry).timestamp() - time.time())
    except KeyError, ValueError, OverflowError, OSError:
        return min(3600, 60 << min(failures, 6))


def _record(conn: sqlite3.Connection, name: str, response: httpx.Response, *, post: bool) -> None:
    # A successful quota check must not reset repeated POST throttling.
    column = "post_failures" if post else "get_failures"
    delay, failures = _SPACING, 0
    if response.status_code == 429:
        row = cast(
            "tuple[int] | None",
            conn.execute(f"SELECT {column} FROM accounts WHERE name = ?", (name,)).fetchone(),
        )
        previous = row[0] if row else 0
        delay, failures = _delay(response, previous), previous + 1
        logger.warning("Account %s · rate limited · waiting %.0fs", name, delay)
    _ = conn.execute(
        f"""INSERT INTO accounts (name, ready, {column}) VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET ready = max(ready, excluded.ready),
            {column} = excluded.{column}""",
        (name, time.time() + delay, failures),
    )


def record_response(state_dir: Path, name: str, response: httpx.Response) -> None:
    """Remember a submission result without interfering with transcript recovery."""
    try:
        with _connect(state_dir) as conn:
            _record(conn, name, response, post=True)
    except PoolUnavailable:
        logger.warning("Account %s · unable to persist submission cooldown", name)


def _capacity(response: httpx.Response, account: Account, duration: float) -> float:
    data = cast("object", response.json())
    if not isinstance(data, dict):
        raise ValueError("invalid subscription")
    # JSON object keys are strings. Only nonnegative integer balances are usable.
    fields = cast("dict[str, object]", data)
    used, limit = fields.get("character_count"), fields.get("character_limit")
    if type(used) is not int or used < 0 or type(limit) is not int or limit <= 0:
        raise ValueError("invalid credit balance")
    debit = math.ceil(duration * account.credits_per_hour / 3600)
    return (limit - used - account.reserve_credits - debit) / limit


def select_account(accounts: tuple[Account, ...], duration: float, state_dir: Path) -> Selection:
    """Choose the largest projected free fraction, rotating ties by oldest use."""
    if not math.isfinite(duration) or duration <= 0:
        raise PoolUnavailable("Invalid audio duration")
    seen: set[str] = set()
    choices: list[tuple[float, float, Selection]] = []
    with _connect(state_dir) as conn, httpx.Client(timeout=5, trust_env=False) as client:
        for account in accounts:
            name = account.name
            try:
                key = read_key(account.key_file)
            except PoolUnavailable:
                logger.warning("Account %s · key unavailable or invalid", name)
                continue
            if key in seen:
                logger.debug("Account %s · duplicate key skipped", name)
                continue
            seen.add(key)
            last_used = _reserve(conn, name)
            if last_used is None:
                logger.debug("Account %s · cooling down", name)
                continue
            try:
                response = client.get(_SUBSCRIPTION, headers={"xi-api-key": key})
                _record(conn, name, response, post=False)
                if response.status_code == 429:
                    continue
                _ = response.raise_for_status()
                remaining = _capacity(response, account, duration)
            except httpx.HTTPError, ValueError, OverflowError, RecursionError:
                logger.warning("Account %s · credit check failed", name)
                continue
            if remaining >= 0:
                choices.append((remaining, -last_used, Selection(name, key)))
            else:
                logger.info("Account %s · insufficient credits after reserve", name)

        if not choices:
            raise PoolUnavailable("No ElevenLabs account available")
        _, _, selected = max(choices, key=lambda item: item[:2])
        now = time.time()
        _ = conn.execute(
            "UPDATE accounts SET last_used = ?, ready = ? WHERE name = ?",
            (now, now + _SPACING, selected.name),
        )
        return selected
