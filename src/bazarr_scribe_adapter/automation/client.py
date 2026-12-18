"""Bazarr's Wanted, provider selection and subtitle translation HTTP contracts."""

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.automation import models
from bazarr_scribe_adapter.automation.lifecycle import ANY_PAIR

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bazarr_scribe_adapter.automation.models import Item, Kind, Ref, Row, Subtitle

logger = logging.getLogger(__name__)
# Bazarr names translation jobs after their language pair only, in upper case.
_TRANSLATION_JOB = re.compile(r"(?:Translating|Extracting and translating) from (\S+) to (\S+)")
# While it runs, an embedded translation is renamed after its extraction instead.
_EXTRACTION_JOB = re.compile(r"Extracting embedded subtitles for |Extracted ")


@dataclass(frozen=True)
class Translator:
    """Where Bazarr sends translations, from its translator settings."""

    url: httpx.URL
    token: str = field(repr=False)


def _accepted(response: httpx.Response) -> None:
    _ = response.raise_for_status()
    if response.status_code != 204:
        raise ValueError("unexpected Bazarr job response")


@dataclass(frozen=True)
class Bazarr:
    """Use one authenticated client rooted at the instance's /api/ URL."""

    client: httpx.AsyncClient

    async def _get(self, path: str, params: Mapping[str, int | list[int]] | None = None) -> Row:
        response = await self.client.get(path, params=params)
        _ = response.raise_for_status()
        payload = models.decode(response)
        if not models.is_row(payload):
            raise ValueError("invalid Bazarr response")
        return payload

    async def wanted(self, kind: Kind, start: int, length: int) -> tuple[list[Ref], int]:
        payload = await self._get(f"{kind}s/wanted", {"start": start, "length": length})
        return [
            models.parse_ref(kind, row) for row in models.rows(payload.get("data"))
        ], models.integer(payload.get("total"), 0)

    async def items(self, refs: list[Ref]) -> list[Item]:
        return (await self.lookup(refs))[0]

    async def lookup(self, refs: list[Ref]) -> tuple[list[Item], set[Ref]]:
        """Usable items, and the refs Bazarr no longer knows."""
        if not refs:
            return [], set()
        first = refs[0]
        if any(ref.kind != first.kind for ref in refs):
            raise ValueError("mixed Bazarr media types")
        payload = await self._get(
            f"{first.kind}s", {f"{first.id_field}[]": [ref.id for ref in refs]}
        )
        expected = set(refs)
        items: dict[Ref, Item] = {}
        for row in models.rows(payload.get("data")):
            ref = models.parse_ref(first.kind, row)
            if ref not in expected:
                raise ValueError("unexpected or repeated Bazarr media")
            expected.remove(ref)
            try:
                items[ref] = models.parse_item(first.kind, row)
            except ValueError:
                # A missing embedded track ID or unknown language should only
                # defer this item, never trigger a paid fallback for it.
                logger.warning("%s %d · incomplete Bazarr metadata, skipping", ref.kind, ref.id)
        # Bazarr sorts movies by title and does not guarantee episode order.
        return [items[ref] for ref in refs if ref in items], expected

    async def candidates(self, item: Item, language: str) -> models.Search:
        ref = item.ref
        payload = await self._get(f"providers/{ref.kind}s", {ref.id_field: ref.id})
        return models.source_candidates(payload, language)

    async def search_regular(self, ref: Ref, language: str) -> None:
        data = {ref.id_field: str(ref.id), "language": language, "hi": "False", "forced": "False"}
        if ref.kind == "episode":
            data["seriesid"] = str(models.integer(ref.series_id))
        response = await self.client.patch(f"{ref.kind}s/subtitles", data=data)
        _accepted(response)

    async def download(self, ref: Ref, token: str) -> None:
        params = {ref.id_field: ref.id}
        if ref.kind == "episode":
            params["seriesid"] = models.integer(ref.series_id)
        response = await self.client.post(
            f"providers/{ref.kind}s",
            params=params,
            data={
                "provider": "whisperai",
                "subtitle": token,
                "hi": "False",
                "forced": "False",
                "original_format": "False",
            },
        )
        _accepted(response)

    async def translate(self, ref: Ref, source: Subtitle, target: str) -> None:
        data = {
            "type": ref.kind,
            "id": str(ref.id),
            "language": target,
            "hi": "False",
            "forced": "False",
            "original_format": "False",
        }
        if source.path is None:
            data["subtitles_id"] = str(source.id)
        else:
            data["path"] = source.path
        response = await self.client.patch("subtitles", params={"action": "translate"}, data=data)
        _accepted(response)

    async def translation_jobs(
        self,
    ) -> tuple[Counter[tuple[str, str]], Counter[str], Counter[tuple[str, str]]]:
        """Pending and running translation jobs by language pair, by status and by source.

        A running Lingarr job reports its source path, the one Lingarr records, as its
        progress message. Only its digest is kept, with the job's target language.
        """
        counts = Counter[tuple[str, str]]()
        statuses = Counter[str]()
        sources = Counter[tuple[str, str]]()
        for row in models.rows((await self._get("system/jobs")).get("data")):
            name = row.get("job_name")
            status = row.get("status")
            if not isinstance(name, str) or not isinstance(status, str):
                raise ValueError("invalid Bazarr job")
            if status not in ("pending", "running"):
                continue
            if match := _TRANSLATION_JOB.match(name):
                counts[match[1].lower(), match[2].lower()] += 1
                message = row.get("progress_message")
                if status == "running" and isinstance(message, str) and message:
                    sources[models.digest(message), match[2].lower()] += 1
            elif status == "running" and _EXTRACTION_JOB.match(name):
                counts[ANY_PAIR] += 1
            else:
                continue
            statuses[status] += 1
        return counts, statuses, sources

    async def provider_status(self, name: str) -> tuple[str, str] | None:
        """An enabled provider's throttle reason ("Good" when usable) and retry text."""
        for row in models.rows((await self._get("providers")).get("data")):
            if row.get("name") == name:
                status = row.get("status")
                retry = row.get("retry")
                if not isinstance(status, str) or not status or not isinstance(retry, str):
                    raise ValueError("invalid Bazarr provider status")
                return status, retry
        return None

    async def translator(self) -> Translator | None:
        """Lingarr's address and key as Bazarr uses them, or None for another translator."""
        # The settings response includes every stored credential. Read only these fields.
        section = (await self._get("system/settings")).get("translator")
        if not models.is_row(section):
            raise ValueError("invalid Bazarr translator settings")
        if section.get("translator_type") != "lingarr":
            return None
        url = section.get("lingarr_url")
        token = section.get("lingarr_token")
        if not isinstance(url, str) or not isinstance(token, str):
            raise ValueError("invalid Bazarr Lingarr settings")
        try:
            address = httpx.URL(url.strip().rstrip("/"))
        except httpx.InvalidURL:
            address = None
        if address is None:
            # Raised outside the handler, so no exception context keeps the URL text.
            raise ValueError("invalid Bazarr Lingarr URL")
        token = token.strip()
        if (
            address.scheme not in ("http", "https")
            or not address.host
            or address.userinfo
            or address.query
            or address.fragment
            or not token.isascii()
            or not token.isprintable()
        ):
            raise ValueError("invalid Bazarr Lingarr settings")
        return Translator(address, token)
