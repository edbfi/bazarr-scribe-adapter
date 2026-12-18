"""Review saved responses, re-render, recheck or import subtitles, or release unbilled jobs."""

import math
import os
import stat
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.scribe import pcm
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.provider import load_response
from bazarr_scribe_adapter.scribe.rendering import render_srt
from bazarr_scribe_adapter.scribe.repair import Uncovered, rebuild
from bazarr_scribe_adapter.scribe.spans import TimingFault, Window, plan, spoken
from bazarr_scribe_adapter.scribe.transcript import parse_words
from bazarr_scribe_adapter.scribe.validation import validate_srt
from bazarr_scribe_adapter.settings import REVIEW_DIR
from bazarr_scribe_adapter.storage import repairs
from bazarr_scribe_adapter.storage.jobs import clear_unbilled, connect, exclusive_job

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path


def evidence_paths(profile: Profile, fingerprint: str) -> tuple[Path, Path]:
    directory = profile.evidence_dir(REVIEW_DIR)
    return directory / f"{fingerprint}.json", directory / f".{fingerprint}.json.pending"


def require_review_evidence(profile: Profile, fingerprint: str) -> None:
    for evidence_path in evidence_paths(profile, fingerprint):
        try:
            evidence = evidence_path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(evidence.st_mode)
            or evidence.st_uid != os.geteuid()
            or stat.S_IMODE(evidence.st_mode) != 0o600
        ):
            raise ValueError("review evidence must be a private regular file owned by the service")
        return
    raise ValueError("job has no saved response to review")


def _rejected(conn: sqlite3.Connection, video_file: str, profile: Profile) -> tuple[str, float]:
    # Connections use SQLite's default tuple row factory.
    rows = cast(
        "list[tuple[object, object]]",
        conn.execute(
            "SELECT fingerprint, duration FROM jobs WHERE revision = ? AND path_hash = ? AND status IN ('failed', 'claimed') LIMIT 2",
            (profile.revision, profile.permit_key(video_file)),
        ).fetchall(),
    )
    if len(rows) != 1:
        raise ValueError("expected exactly one rejected transcription for the video path")
    fingerprint, duration = rows[0]
    if not isinstance(fingerprint, str) or not isinstance(duration, (int, float)):
        raise ValueError("invalid transcription record")
    return fingerprint, float(duration)


def import_srt(
    video_file: str,
    file_path: Path,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> None:
    with file_path.open("rb") as file:
        data = file.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("subtitle exceeds the four MiB limit")
    try:
        srt = data.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("subtitle did not pass validation: invalid UTF-8") from None
    _publish(video_file, profile, lambda _fingerprint, _duration, _conn: srt, "imported")


def rerender(video_file: str, profile: Profile = DEFAULT_LEGACY_PROFILE) -> None:
    """Rebuild the subtitle offline from the saved primary and repair responses."""

    def render(fingerprint: str, duration: float, conn: sqlite3.Connection) -> str:
        primary = repairs.primary_response(profile, fingerprint)
        if primary is None:
            raise ValueError("job has no complete saved response")
        ledger = repairs.Ledger(
            conn, fingerprint, profile, profile.permit_key(video_file), duration
        )
        transcript = rebuild(load_response(primary), ledger.saved_slices(), duration, profile)
        return render_srt(transcript, duration, profile)

    _publish(video_file, profile, render, "rerendered")


def _publish(
    video_file: str,
    profile: Profile,
    subtitle: Callable[[str, float, sqlite3.Connection], str],
    source: str,
) -> None:
    with exclusive_job() as acquired:
        if not acquired:
            raise ValueError("a transcription is active")
        with closing(connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            fingerprint, duration = _rejected(conn, video_file, profile)
            require_review_evidence(profile, fingerprint)
            try:
                srt = subtitle(fingerprint, duration, conn)
                validate_srt(srt, duration)
            except ScribeError as error:
                raise ValueError(f"subtitle did not pass validation: {error}") from None
            _ = conn.execute(
                "UPDATE jobs SET status = 'success', srt = ? WHERE fingerprint = ? AND revision = ?",
                (srt, fingerprint, profile.revision),
            )
            # Record who published it. A recheck must not replace an imported subtitle.
            repairs.block(conn, fingerprint, profile, source)
            # Retire a permit re-armed for repairs so it cannot fund a new transcript.
            _ = conn.execute(
                "UPDATE permits SET claimed = 1 WHERE path_hash = ?",
                (profile.permit_key(video_file),),
            )


@dataclass(frozen=True)
class Recheck:
    """The repair plan a recheck found, empty when nothing changed, and the job's duration."""

    windows: list[Window]
    duration: float


def recheck(video_file: str, profile: Profile = DEFAULT_LEGACY_PROFILE) -> Recheck:
    """Check a delivered job against the current detector without any provider request.

    Returns the full repair plan and reopens the job for a repair-only retry when its saved
    responses no longer produce a valid subtitle. Returns no windows and changes nothing
    when they do. Running it again on a reopened job reports the same plan.
    """
    with exclusive_job() as acquired:
        if not acquired:
            raise ValueError("a transcription is active")
        with closing(connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            # Connections use SQLite's default tuple row factory.
            rows = cast(
                "list[tuple[object, object, object, object]]",
                conn.execute(
                    """
                    SELECT j.fingerprint, j.status, j.duration, b.reason FROM jobs AS j
                    LEFT JOIN repair_blocks AS b
                      ON b.fingerprint = j.fingerprint AND b.revision = j.revision
                    WHERE j.revision = ? AND j.path_hash = ? LIMIT 2
                    """,
                    (profile.revision, profile.permit_key(video_file)),
                ).fetchall(),
            )
            if len(rows) != 1:
                raise ValueError("expected exactly one transcription for the video path")
            fingerprint, status, duration, reason = rows[0]
            if not isinstance(fingerprint, str) or not isinstance(duration, (int, float)):
                raise ValueError("invalid transcription record")
            duration = float(duration)
            if status == "failed" and reason != "recheck":
                raise ValueError("job is rejected; use --arm, --rerender or --import-srt")
            if status not in ("success", "failed"):
                raise ValueError("job is not delivered")
            if reason not in (None, "rerendered", "recheck"):
                raise ValueError("subtitle was published by an operator; review it by hand")
            primary = repairs.primary_response(profile, fingerprint)
            if primary is None:
                raise ValueError("job has no complete saved response")
            # Unmetered: only the job's own repair cap applies to this check.
            ledger = repairs.Ledger(
                conn, fingerprint, profile, profile.permit_key(video_file), duration, False
            )
            try:
                transcript = load_response(primary)
                windows = plan(spoken(parse_words(transcript, duration, profile)), duration)
            except TimingFault as error:
                raise ValueError(f"repair would be blocked: {error}") from None
            except ScribeError as error:
                raise ValueError(f"saved response is unusable: {error}") from None
            try:
                rebuilt = rebuild(transcript, ledger.saved_slices(), duration, profile)
                # The same checks a re-render or a repair applies before publishing.
                validate_srt(render_srt(rebuilt, duration, profile), duration)
            except Uncovered as error:
                # Each uncovered window needs at least its interior re-transcribed.
                needed = sum(
                    max(0, math.floor((w.right[0] - w.left[1]) * pcm.SAMPLE_RATE))
                    for w in error.windows
                )
                try:
                    ledger.admit_locked(needed)
                except TimingFault:
                    raise ValueError("a retry would exceed the job's repair allowance") from None
            except ScribeError:
                pass
            else:
                if status != "success":
                    raise ValueError("saved responses pass again; publish them with --rerender")
                return Recheck([], duration)
            if status == "success":
                # Keep the cached subtitle for review. Only a re-armed permit pays the retry.
                _ = conn.execute(
                    "UPDATE jobs SET status = 'failed' WHERE fingerprint = ? AND revision = ?",
                    (fingerprint, profile.revision),
                )
                repairs.block(conn, fingerprint, profile, "recheck")
            return Recheck(windows, duration)


def release(video_file: str, profile: Profile = DEFAULT_LEGACY_PROFILE) -> None:
    """Release an idle failed or claimed job with no saved provider response."""
    if not video_file.startswith("/"):
        raise ValueError("requires an absolute video path")
    with exclusive_job() as acquired:
        if not acquired:
            raise ValueError("a transcription is active")
        with closing(connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            # Connections use SQLite's default tuple row factory.
            rows = cast(
                "list[tuple[object, object]]",
                conn.execute(
                    "SELECT fingerprint, status FROM jobs WHERE revision = ? AND path_hash = ? LIMIT 2",
                    (profile.revision, profile.permit_key(video_file)),
                ).fetchall(),
            )
            if len(rows) != 1 or rows[0][1] not in ("failed", "claimed"):
                raise ValueError("expected exactly one failed or claimed job")
            fingerprint = rows[0][0]
            if not isinstance(fingerprint, str):
                raise ValueError("invalid transcription record")
            published, pending = evidence_paths(profile, fingerprint)
            for path in (published, pending):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if (
                    path != pending
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o200
                ):
                    raise ValueError("saved response exists; keep the job blocked for review")
                # The operator confirmed no charge. Keep the interrupted upload
                # privately for inspection, clear of the next job's staging path.
                _ = pending.rename(pending.with_suffix(f".incomplete-{uuid4().hex}"))
                directory = os.open(pending.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            clear_unbilled(conn, fingerprint, profile, video_file)
