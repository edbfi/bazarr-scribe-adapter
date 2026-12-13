import tempfile
import time
import unittest
from email.utils import formatdate
from functools import cached_property
from pathlib import Path
from typing import override
from unittest.mock import patch

import httpx

from bazarr_scribe_adapter.scribe import pool
from bazarr_scribe_adapter.scribe.pool import (
    Account,
    PoolUnavailable,
    record_response,
    select_account,
    select_single,
)


def balance(used: int, limit: int) -> httpx.Response:
    return httpx.Response(200, json={"character_count": used, "character_limit": limit})


class PoolTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.now: float = 1_800_000_000
        self.calls: list[str] = []
        self.responses: dict[str, httpx.Response] = {}

    @cached_property
    def root(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @override
    def setUp(self) -> None:
        client = httpx.Client

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), "https://api.elevenlabs.io/v1/user/subscription")
            key = request.headers["xi-api-key"]
            self.calls.append(key)
            if key not in self.responses:
                raise httpx.ReadTimeout("private failure")
            return self.responses[key]

        def build(*, timeout: int, trust_env: bool) -> httpx.Client:
            self.assertEqual(timeout, 5)
            self.assertFalse(trust_env)
            return client(transport=httpx.MockTransport(respond), trust_env=False)

        _ = self.enterContext(patch.object(httpx, "Client", side_effect=build))
        _ = self.enterContext(patch.object(time, "time", side_effect=lambda: self.now))

    def account(self, name: str, key: str, rate: int = 100, reserve: int = 0) -> Account:
        path = self.root / f"{name}.secret"
        _ = path.write_text(f"{key}\n")
        return Account(name, path, rate, reserve)

    def test_projected_fraction_reserves_and_fair_ties(self) -> None:
        accounts = (
            self.account("large", "key1", rate=700),
            self.account("small", "key2", reserve=10),
            self.account("tied", "key3", rate=50),
        )
        self.responses = {
            "key1": balance(400, 1000),  # 25% left after debit
            "key2": balance(10, 100),  # 30%
            "key3": balance(115, 200),  # 30%
        }
        for expected in ("small", "tied", "small"):
            self.assertEqual(select_account(accounts, 1800, self.root).name, expected)
            self.now += 2

    def test_insufficient_credit_bad_subscription_and_bad_keys_are_skipped(self) -> None:
        accounts = (
            Account("missing", self.root / "missing", 100),
            self.account("invalid", "invalid key"),
            self.account("timeout", "private1"),
            self.account("bad", "private2"),
            self.account("badjson", "private3"),
            self.account("insufficient", "private4", reserve=1),
            self.account("alias", "private4"),
            self.account("exact", "private5", reserve=1),
        )
        self.responses = {
            "private2": balance(False, 10),
            "private3": httpx.Response(200, text="private data"),
            "private4": balance(8, 10),
            "private5": balance(7, 10),
        }
        with self.assertLogs(pool.logger, level="DEBUG") as logs:
            selected = select_account(accounts, 36.1, self.root)
        self.assertEqual(selected.key, "private5")
        self.assertEqual(self.calls, [f"private{i}" for i in range(1, 6)])
        self.assertNotIn("private", repr(selected) + str(logs.output))
        self.assertNotIn(str(self.root), str(logs.output))
        self.assertNotIn(b"private", (self.root / "pool.sqlite3").read_bytes())

    def test_subscription_429_and_spacing_survive_reopening_database(self) -> None:
        accounts = (self.account("a", "key1"), self.account("b", "key2"))
        self.responses = {
            "key1": httpx.Response(429, headers={"Retry-After": "30"}),
            "key2": balance(50, 100),
        }
        self.assertEqual(select_account(accounts, 1, self.root).name, "b")
        with self.assertRaises(PoolUnavailable):
            _ = select_account(accounts, 1, self.root)
        self.responses["key1"] = balance(0, 100)
        self.now += 29
        self.assertEqual(select_account(accounts, 1, self.root).name, "b")
        self.now += 1
        self.assertEqual(select_account(accounts, 1, self.root).name, "a")
        self.assertEqual(self.calls, ["key1", "key2", "key2", "key1", "key2"])

    def test_successful_preflight_does_not_reset_post_backoff(self) -> None:
        accounts = (self.account("a", "key1"),)
        self.responses = {"key1": balance(20, 100)}
        for seconds in (60, 120):
            selected = select_account(accounts, 1, self.root)
            record_response(self.root, selected.name, httpx.Response(429))
            self.now += seconds - 1
            with self.assertRaises(PoolUnavailable):
                _ = select_account(accounts, 1, self.root)
            self.now += 1
        self.assertEqual(len(self.calls), 2)

    def test_legacy_account_honors_http_date_without_subscription_calls(self) -> None:
        path = self.account("legacy", "key1").key_file
        selected = select_single(path, self.root)
        with self.assertRaises(PoolUnavailable):
            _ = select_single(path, self.root)
        retry = formatdate(self.now + 12, usegmt=True)
        record_response(
            self.root, selected.name, httpx.Response(429, headers={"Retry-After": retry})
        )
        self.now += 11
        with self.assertRaises(PoolUnavailable):
            _ = select_single(path, self.root)
        self.now += 1
        self.assertEqual(select_single(path, self.root), selected)
        self.assertEqual(self.calls, [])

    def test_storage_failure_blocks_preflight_but_preserves_paid_response(self) -> None:
        account = self.account("a", "key1")
        broken = self.root / "not-a-directory"
        broken.touch()
        with self.assertRaises(PoolUnavailable):
            _ = select_account((account,), 1, broken)
        self.assertEqual(self.calls, [])
        with self.assertLogs(pool.logger, level="WARNING"):
            record_response(broken, account.name, httpx.Response(200))

    def test_invalid_configuration(self) -> None:
        for name, rate, reserve in (
            ("bad\nname", 10, 0),
            ("a", True, 0),
            ("a", 0, 0),
            ("b", 1, -1),
        ):
            with self.assertRaises(ValueError):
                _ = Account(name, self.root / "key", rate, reserve)
