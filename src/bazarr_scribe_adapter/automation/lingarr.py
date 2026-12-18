"""Read Lingarr's translation requests. The worker never submits content to Lingarr."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation.models import digest, is_row, rows

if TYPE_CHECKING:
    import httpx

# Enough to cover the requests of several hours at the worker's concurrency.
RECENT = 100
_STATUSES = frozenset(("Pending", "InProgress", "Completed", "Failed", "Cancelled", "Interrupted"))


@dataclass(frozen=True)
class Request:
    id: int
    status: str
    media_type: str
    target: str
    # Digest of the source path Bazarr sent. None for requests without one.
    source_file: str | None
    error: str | None


def _json(response: httpx.Response) -> object:
    _ = response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("unexpected Lingarr response")
    try:
        return cast("object", response.json())
    except ValueError:
        # Decoding errors carry the body. Keep it out of anything that logs them.
        raise ValueError("invalid Lingarr response") from None


def _request(row: object) -> Request | None:
    if not is_row(row):
        raise ValueError("expected a Lingarr request")
    identifier = row.get("id")
    status = row.get("status")
    media_type = row.get("mediaType")
    target = row.get("targetLanguage")
    source = row.get("subtitleToTranslate")
    error = row.get("errorMessage")
    if (
        type(identifier) is not int
        or not isinstance(status, str)
        or status not in _STATUSES
        or not isinstance(media_type, str)
        or not isinstance(target, str)
        or not (source is None or isinstance(source, str))
        or not (error is None or isinstance(error, str))
    ):
        raise ValueError("invalid Lingarr request")
    if row.get("jobId") is not None:
        # Lingarr's own file jobs. Bazarr's content requests carry no job.
        return None
    return Request(identifier, status, media_type, target.lower(), source and digest(source), error)


@dataclass(frozen=True)
class Lingarr:
    """Use one client rooted at Lingarr's /api/ URL with its X-Api-Key header."""

    client: httpx.AsyncClient

    async def recent(self) -> list[Request]:
        """Bazarr's latest content requests, newest first."""
        # Lingarr's default order is the newest request first.
        payload = _json(
            await self.client.get("TranslationRequest/requests", params={"pageSize": RECENT})
        )
        if not is_row(payload):
            raise ValueError("expected a Lingarr page")
        return [r for row in rows(payload.get("items")) if (r := _request(row)) is not None]

    async def active(self) -> int:
        """Pending and running requests of any origin, including manual ones."""
        return len(rows(_json(await self.client.get("TranslationRequest/active"))))
