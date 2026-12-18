"""Operator commands for permits, transcript recovery and tracked translations."""

import argparse
import json
import math
import os
import shlex
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation.lifecycle import Lifecycle, forget, initialize
from bazarr_scribe_adapter.profiles import (
    DEFAULT_LEGACY_PROFILE,
    configured_languages,
    default_captions,
    profile_for,
)
from bazarr_scribe_adapter.settings import load_settings
from bazarr_scribe_adapter.storage.jobs import arm, connect
from bazarr_scribe_adapter.storage.recovery import import_srt, recheck, release, rerender

if TYPE_CHECKING:
    from collections.abc import Iterable

    from bazarr_scribe_adapter.profiles import Profile
    from bazarr_scribe_adapter.storage.recovery import Recheck


def _clock(seconds: int) -> str:
    minutes, rest = divmod(seconds, 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{rest:02d}"


def _report(video_file: str, profile: Profile, result: Recheck) -> None:
    if result.published:
        print("Saved responses now pass. Their subtitle replaced the cached one.")
        return
    if not result.marked:
        print("Saved responses pass the current checks. Nothing to repair.")
        return
    windows = result.windows
    seconds = sum(window.longest for window in windows)
    print(f"Marked for a repair-only retry · {len(windows)} window(s) cover {seconds:.1f}s")
    for window in windows:
        print(f"  {_clock(math.floor(window.left[0]))} to {_clock(math.ceil(window.right[1]))}")
    captions = "--captions" if profile.captions else "--no-captions"
    options = f"--language {profile.language} {captions}"
    command = f"{options} --arm {shlex.quote(video_file)} {math.ceil(result.duration)}"
    print(f"Run {command}, then search for the subtitle again in Bazarr.")
    print("The cached subtitle stays in service until the retry succeeds.")


def _time(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds")


def pipeline_status(db: sqlite3.Connection, instances: Iterable[str]) -> dict[str, object]:
    """Each instance's breaker and tracked translations, without paths or credentials."""
    initialize(db)
    names = sorted({*instances, *(name for (name,) in _instances(db))})
    report: dict[str, object] = {}
    now = time.time()
    for name in names:
        lifecycle = Lifecycle(db, name)
        breaker = lifecycle.breaker()
        rows = lifecycle.rows()
        report[name] = {
            "breaker": {
                "state": breaker.state,
                "failures": breaker.failures,
                "reason": breaker.reason,
                "next_probe": _time(breaker.ready_at) if breaker.state != "closed" else None,
            },
            "translations": dict(Counter(row.state for row in rows)),
            "tracked": [
                {
                    "kind": row.ref.kind,
                    "id": row.ref.id,
                    "pair": f"{row.source}→{row.language}",
                    "state": row.state,
                    "attempts": row.attempts,
                    "since": _time(row.changed_at),
                    **(
                        {"next_retry": _time(row.ready_at)}
                        if row.state == "retry" and row.ready_at
                        else {}
                    ),
                    # In flight for longer than any translation takes. Lingarr may be stuck.
                    **({"stalled": True} if Lifecycle.stalled(row, now) else {}),
                    **({"reason": row.reason} if row.reason else {}),
                }
                for row in rows
            ],
        }
    return report


def _instances(db: sqlite3.Connection) -> list[tuple[str]]:
    return cast(
        "list[tuple[str]]",
        db.execute(
            "SELECT instance FROM translations UNION SELECT instance FROM breakers"
        ).fetchall(),
    )


class OperatorArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.forget_translation: list[str] | None = None
        self.status: bool = False
        self.arm: list[str] | None = None
        self.import_srt: list[str] | None = None
        self.rerender: str | None = None
        self.recheck: str | None = None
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
    _ = commands.add_argument("--status", action="store_true")
    _ = commands.add_argument("--arm", nargs=2, metavar=("BAZARR_VIDEO_PATH", "MAX_SECONDS"))
    _ = commands.add_argument("--import-srt", nargs=2, metavar=("BAZARR_VIDEO_PATH", "SRT_FILE"))
    _ = commands.add_argument("--rerender", metavar="BAZARR_VIDEO_PATH")
    _ = commands.add_argument("--recheck", metavar="BAZARR_VIDEO_PATH")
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
        if args.status:
            instances = (instance.name for instance in load_settings().instances)
            with closing(connect()) as db:
                print(json.dumps(pipeline_status(db, instances), indent=2, ensure_ascii=False))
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
        elif args.recheck is not None:
            _report(args.recheck, profile, recheck(args.recheck, profile))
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
