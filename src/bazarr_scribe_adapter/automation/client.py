"""Bazarr's Wanted, provider selection and subtitle translation HTTP contracts."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation import models

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from bazarr_scribe_adapter.automation.models import Item, Kind, Ref, Row, Subtitle

logger = logging.getLogger(__name__)


def _accepted(response: httpx.Response) -> None:
    _ = response.raise_for_status()
    if response.status_code != 204:
        raise ValueError("unexpected Bazarr job response")


@dataclass(frozen=True)
class Bazarr:
    """Use one authenticated client rooted at the instance's /api/ URL."""

    client: httpx.AsyncClient

    async def _get(self, path: str, params: Mapping[str, int | list[int]]) -> Row:
        response = await self.client.get(path, params=params)
        _ = response.raise_for_status()
        payload = cast("object", response.json())
        if not models.is_row(payload):
            raise ValueError("invalid Bazarr response")
        return payload

    async def wanted(self, kind: Kind, start: int, length: int) -> tuple[list[Ref], int]:
        payload = await self._get(f"{kind}s/wanted", {"start": start, "length": length})
        return [
            models.parse_ref(kind, row) for row in models.rows(payload.get("data"))
        ], models.integer(payload.get("total"), 0)

    async def items(self, refs: list[Ref]) -> list[Item]:
        if not refs:
            return []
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
        return [items[ref] for ref in refs if ref in items]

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
