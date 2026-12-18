import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bazarr_scribe_adapter.scribe.pool import Account
from bazarr_scribe_adapter.settings import (
    Instance,
    Settings,
    configure_logging,
    load_settings,
    parse_settings,
)
from bazarr_scribe_adapter.storage.budget import Limits

BAZARR = """
[[bazarr]]
name = "tv"
url = "https://media.local/bazarr/"
key_file = "/keys/tv"
"""
ACCOUNT = """
[[account]]
name = "primary"
key_file = "/keys/one"
credits_per_hour = 120
"""
BUDGET = """
[budget]
max_seconds = 5400
daily_seconds = 10800
monthly_seconds = 54000
"""


class SettingsTests(unittest.TestCase):
    def test_opt_in_and_translate_without_paid_budget(self) -> None:
        instance = Instance("tv", "https://media.local/bazarr", Path("/keys/tv"))
        self.assertEqual(parse_settings(BAZARR), Settings(instances=(instance,)))
        self.assertEqual(
            parse_settings('mode = "translate"\n' + BAZARR),
            Settings(instances=(instance,), mode="translate"),
        )
        self.assertEqual(
            parse_settings(BAZARR + 'sources = "all"'),
            Settings(instances=(replace(instance, sources="all"),)),
        )
        self.assertEqual(
            parse_settings(ACCOUNT),
            Settings(accounts=(Account("primary", Path("/keys/one"), 120),)),
        )

    def test_automatic_with_target_filter_and_multiple_accounts(self) -> None:
        text = (
            'mode = "automatic"\ninterval_seconds = 10\ngrace_seconds = 0\n'
            + BUDGET
            + BAZARR
            + 'targets = ["en", "ur", "da"]\n'
            + 'sources = ["tr", "ar"]\n'
            + "max_translations = 5\n"
            + 'lingarr_url = "http://lingarr.local:9876/"\n'
            + ACCOUNT
            + "reserve_credits = 60\n"
            + ACCOUNT.replace("primary", "backup").replace("/one", "/two")
        )
        self.assertEqual(
            parse_settings(text),
            Settings(
                instances=(
                    Instance(
                        "tv",
                        "https://media.local/bazarr",
                        Path("/keys/tv"),
                        ("en", "ur", "da"),
                        ("tr", "ar"),
                        5,
                        "http://lingarr.local:9876",
                    ),
                ),
                accounts=(
                    Account("primary", Path("/keys/one"), 120, 60),
                    Account("backup", Path("/keys/two"), 120),
                ),
                mode="automatic",
                interval_seconds=10,
                grace_seconds=0,
                limits=Limits(5400, 10800, 54000),
            ),
        )

    def test_reject_unsafe_or_unknown_settings(self) -> None:
        for text in (
            "",
            'mode = "auto"\n' + BAZARR,
            'mode = "translate"\n' + ACCOUNT,
            'mode = "automatic"\n' + BAZARR,
            "interval_seconds = 9\n" + BAZARR,
            "grace_seconds = false\n" + BAZARR,
            "unknown = true\n" + BAZARR,
            "bazarr = []\n" + ACCOUNT,
            "account = []\n" + BAZARR,
            "account = [1]\n" + BAZARR,
            BUDGET.replace("5400\n", "10801\n") + BAZARR,
            BUDGET.replace("10800", "true") + BAZARR,
            BUDGET + "unknown = true\n" + BAZARR,
            BAZARR + "targets = []",
            BAZARR + 'targets = ["en", "ur:forced"]',
            BAZARR + "sources = []",
            BAZARR + 'sources = "tr"',
            BAZARR + 'sources = "ALL"',
            BAZARR + 'sources = ["all"]',
            BAZARR + "sources = [1]",
            BAZARR + "unknown = true",
            BAZARR + "max_translations = 0",
            BAZARR + 'max_translations = "3"',
            BAZARR + 'lingarr_url = "ftp://lingarr"',
            BAZARR + 'lingarr_url = "http://user:secret@lingarr"',
            BAZARR + 'lingarr_url = ""',
            BAZARR.replace("https://", "https://user:password@"),
            BAZARR.replace("bazarr/", "bazarr/?key=value"),
            BAZARR.replace("/keys", "keys"),
            ACCOUNT + "unknown = true",
            ACCOUNT + "reserve_credits = -1",
            ACCOUNT.replace("120", "0"),
            ACCOUNT.replace("/keys", "keys"),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _ = parse_settings(text)

    def test_reject_duplicate_instances_and_accounts(self) -> None:
        for text in (
            BAZARR + BAZARR.replace("media.local", "other.local"),
            BAZARR + BAZARR.replace("tv", "movies").replace("bazarr/", "bazarr"),
            ACCOUNT + ACCOUNT.replace("/one", "/two"),
            ACCOUNT + ACCOUNT.replace("primary", "backup"),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _ = parse_settings(text)

    def test_startup_errors_hide_config_and_settings_are_read_once(self) -> None:
        load_settings.cache_clear()
        self.addCleanup(load_settings.cache_clear)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.toml"
        with patch.dict(os.environ, SCRIBE_CONFIG=str(path)):
            _ = path.write_text(BAZARR.replace("https://", "https://secret@"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "^Invalid SCRIBE_CONFIG") as error:
                _ = load_settings()
            self.assertNotIn("secret", str(error.exception))
            _ = path.write_text(BAZARR, encoding="utf-8")
            self.assertEqual(load_settings(), parse_settings(BAZARR))
            path.unlink()
            self.assertEqual(load_settings(), parse_settings(BAZARR))

    def test_logging_filters_and_emits_one_utc_line_per_event(self) -> None:
        logger = logging.Logger("bazarr_scribe_adapter")
        output = io.StringIO()
        with (
            patch.object(logging, "getLogger", return_value=logger),
            patch.dict(os.environ, SCRIBE_LOG_LEVEL="warning"),
            redirect_stderr(output),
        ):
            configure_logging()
            configure_logging()
            logger.info("hidden")
            logger.warning("quota low")
        self.assertRegex(
            output.getvalue(),
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z +WARNING +test_settings +quota low\n$",
        )
        with patch.dict(os.environ, SCRIBE_LOG_LEVEL="typo"), self.assertRaises(ValueError):
            configure_logging()
