"""Operator commands for permits, transcript recovery and pending translations."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from bazarr_scribe_adapter.automation.queue import forget
from bazarr_scribe_adapter.profiles import (
    DEFAULT_LEGACY_PROFILE,
    configured_languages,
    default_captions,
    profile_for,
)
from bazarr_scribe_adapter.settings import load_settings
from bazarr_scribe_adapter.storage.jobs import arm, connect
from bazarr_scribe_adapter.storage.recovery import import_srt, release, rerender


class OperatorArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.forget_translation: list[str] | None = None
        self.arm: list[str] | None = None
        self.import_srt: list[str] | None = None
        self.rerender: str | None = None
        self.release: str | None = None
        self.confirm_no_charge: bool = False
        self.language: str | None = None
        self.captions: bool | None = None


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group(required=True)
    _ = commands.add_argument(
        "--forget-translation", nargs=4, metavar=("INSTANCE", "KIND", "MEDIA_ID", "LANGUAGE")
    )
    _ = commands.add_argument("--arm", nargs=2, metavar=("BAZARR_VIDEO_PATH", "MAX_SECONDS"))
    _ = commands.add_argument("--import-srt", nargs=2, metavar=("BAZARR_VIDEO_PATH", "SRT_FILE"))
    _ = commands.add_argument("--rerender", metavar="BAZARR_VIDEO_PATH")
    _ = commands.add_argument("--release", metavar="BAZARR_VIDEO_PATH")
    _ = parser.add_argument("--confirm-no-charge", action="store_true")
    _ = parser.add_argument("--language", metavar="CODE")
    _ = parser.add_argument("--captions", action=argparse.BooleanOptionalAction, default=None)
    args = OperatorArguments()
    _ = parser.parse_args(namespace=args)
    try:
        if args.forget_translation is not None:
            instance, kind, media_id, target = args.forget_translation
            with closing(connect()) as db:
                forget(db, instance, kind, int(media_id), target)
            return
        language = args.language
        if (
            language is None
            and "SCRIBE_LANGUAGES" not in os.environ
            and load_settings().languages is None
        ):
            # Existing operator commands without a language authorized Turkish dialogue.
            language = DEFAULT_LEGACY_PROFILE.language
        if language is None:
            languages = configured_languages()
            if len(languages) != 1:
                parser.error("--language is required when multiple languages are configured")
            language = languages[0]
        captions = default_captions() if args.captions is None else args.captions
        profile = profile_for(language, captions)
        if args.arm is not None:
            try:
                max_seconds = float(args.arm[1])
            except ValueError:
                parser.error("invalid maximum duration")
            arm(args.arm[0], max_seconds, profile)
        elif args.import_srt is not None:
            import_srt(args.import_srt[0], Path(args.import_srt[1]), profile)
        elif args.rerender is not None:
            rerender(args.rerender, profile)
        elif args.release is not None:
            if not args.confirm_no_charge:
                parser.error("--release requires --confirm-no-charge after checking provider usage")
            release(args.release, profile)
    except OSError:
        parser.error("could not read subtitle or state")
    except sqlite3.Error:
        parser.error("could not read or update state")
    except ValueError as exc:
        parser.error(str(exc))
