"""Bazarr media identities and validation for untyped API responses."""

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypeGuard, cast

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import httpx

type Kind = Literal["episode", "movie"]
type Row = Mapping[str, object]


@dataclass(frozen=True)
class Ref:
    kind: Kind
    id: int
    series_id: int | None = None

    @property
    def id_field(self) -> str:
        return "episodeid" if self.kind == "episode" else "radarrid"


@dataclass(frozen=True)
class Subtitle:
    language: str
    path: str | None
    id: int
    forced: bool = False
    hi: bool = False


@dataclass(frozen=True)
class Item:
    ref: Ref
    path: str
    audio: tuple[str, ...]
    missing: tuple[str, ...]
    subtitles: tuple[Subtitle, ...]
    # Bazarr reported no audio language at all, so its WhisperAI provider checks it.
    untagged: bool = False


# Queue key for an item whose audio language must be checked first.
UNKNOWN_AUDIO = "und"


def digest(path: str) -> str:
    # Paths stay out of the state database. Rows keep only this digest.
    return hashlib.sha256(path.encode()).hexdigest()


def decode(response: httpx.Response) -> object:
    """A JSON body. A decoding error would carry the body, which may hold credentials."""
    try:
        return cast("object", response.json())
    except ValueError:
        pass
    # Raised outside the handler, so no exception context keeps the body either.
    raise ValueError("invalid JSON response")


def is_row(value: object) -> TypeGuard[Row]:
    # Keys in decoded JSON objects are always strings.
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list)


def rows(value: object) -> list[Row]:
    if not _is_list(value):
        raise ValueError("expected Bazarr list")
    result: list[Row] = []
    for row in value:
        if not is_row(row):
            raise ValueError("expected Bazarr object")
        result.append(row)
    return result


def integer(value: object, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid Bazarr integer")
    return value


def parse_ref(kind: Kind, row: Row) -> Ref:
    if kind == "movie":
        return Ref(kind, integer(row.get("radarrId")))
    return Ref(kind, integer(row.get("sonarrEpisodeId")), integer(row.get("sonarrSeriesId")))


def _flag(row: Row, name: str) -> bool:
    # Provider search serializes these flags as strings, the media index as booleans.
    value = row.get(name)
    if isinstance(value, bool):
        return value
    if value in ("True", "False"):
        return value == "True"
    raise ValueError("invalid Bazarr flag")


def _language(row: Row) -> str:
    code = row.get("code2")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z]{2,3}", code):
        raise ValueError("invalid Bazarr language")
    return code


def _audio(value: object) -> tuple[str, ...]:
    # Flask-RESTX can marshal absent audio metadata as a single all-null object.
    if value is None or (is_row(value) and value.get("code2") is None):
        return ()
    tracks = rows(value)
    if any(row.get("code2") is None for row in tracks):
        return ()
    return tuple(dict.fromkeys(_language(row) for row in tracks))


def _untagged(value: object) -> bool:
    return value is None or value == [] or (is_row(value) and value.get("code2") is None)


def _path(value: object) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError("expected a Bazarr absolute path")
    return value


def _subtitle(row: Row) -> Subtitle:
    path = row.get("path")
    if path is None:
        # Only a resolved embedded stream can be extracted. Translate takes the
        # subtitle database id below, not the stream index (which may be zero).
        _ = integer(row.get("embedded_track_id"), 0)
    return Subtitle(
        _language(row),
        None if path is None else _path(path),
        integer(row.get("id")),
        _flag(row, "forced"),
        _flag(row, "hi"),
    )


def parse_item(kind: Kind, row: Row) -> Item:
    return Item(
        parse_ref(kind, row),
        _path(row.get("path")),
        _audio(row.get("audio_language")),
        tuple(
            _language(sub)
            for sub in rows(row.get("missing_subtitles"))
            if not _flag(sub, "forced") and not _flag(sub, "hi")
        ),
        tuple(_subtitle(sub) for sub in rows(row.get("subtitles"))),
        _untagged(row.get("audio_language")),
    )


@dataclass(frozen=True)
class Search:
    token: str | None
    regular_score: int | None


def source_candidates(payload: Row, language: str) -> Search:
    token = None
    regular_score = None
    for row in rows(payload.get("data")):
        if row.get("language") != language or _flag(row, "forced"):
            continue
        if row.get("provider") != "whisperai":
            # The manual list includes low scores. Let Bazarr itself apply
            # minimum scores and HI preferences in a targeted search.
            # Bazarr truncates the display percentage even when the raw score crosses a cutoff.
            score = row.get("orig_score")
            if type(score) is not int:
                raise ValueError("invalid regular provider score")
            if regular_score is None or score > regular_score:
                regular_score = score
            continue
        # The task is only exposed via the provider's release description.
        info = row.get("release_info")
        if not (
            _is_list(info)
            and len(info) == 1
            and isinstance(info[0], str)
            and info[0].startswith("transcribe ")
        ):
            continue
        if _flag(row, "hearing_impaired"):
            continue
        candidate = row.get("subtitle")
        if token is not None or not isinstance(candidate, str) or not candidate.strip():
            raise ValueError("ambiguous or invalid Bazarr transcription candidate")
        token = candidate
    return Search(token, regular_score)
