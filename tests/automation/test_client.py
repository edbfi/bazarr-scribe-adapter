import unittest
from urllib.parse import parse_qs

import httpx

from bazarr_scribe_adapter.automation import models
from bazarr_scribe_adapter.automation.client import Bazarr
from bazarr_scribe_adapter.automation.lifecycle import classify
from bazarr_scribe_adapter.automation.lingarr import Lingarr, Request
from bazarr_scribe_adapter.automation.models import Item, Ref, Subtitle, digest

EPISODE = Ref("episode", 456, 123)
MOVIE = Ref("movie", 42)
VIDEO = "/tv/Türkçe/S01E01.mkv"
SOURCE = "/tv/Türkçe/S01E01.tr.srt"
TRACK = {"code2": "tr", "forced": False, "hi": False}
CANDIDATE = {
    "provider": "whisperai",
    "language": "tr",
    "forced": "False",
    "hearing_impaired": "False",
    "release_info": ["transcribe Turkish audio -> Turkish SRT"],
    "subtitle": "token",
}


class BazarrTests(unittest.IsolatedAsyncioTestCase):
    async def test_wanted_and_batch_index_respect_prefix_flags_and_ids(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers["X-API-KEY"], "test")
            ids = [{"sonarrEpisodeId": n, "sonarrSeriesId": 123} for n in (456, 457, 458)]
            if request.url.path == "/prefix/api/episodes/wanted":
                self.assertEqual(dict(request.url.params), {"start": "5", "length": "3"})
                return httpx.Response(200, json={"data": ids, "total": 8})
            self.assertEqual(request.url.path, "/prefix/api/episodes")
            self.assertEqual(request.url.params.get_list("episodeid[]"), ["456", "457", "458"])
            # Bazarr reorders the results and one episode has left the index.
            return httpx.Response(
                200,
                json={
                    "data": [
                        {**ids[2], "path": "/other.mkv", "missing_subtitles": [], "subtitles": []},
                        {
                            **ids[0],
                            "path": VIDEO,
                            "audio_language": [{"code2": "tr"}],
                            "missing_subtitles": [
                                {**TRACK, "code2": "da"},
                                {**TRACK, "hi": True},
                                {**TRACK, "forced": True},
                            ],
                            "subtitles": [
                                {**TRACK, "id": 80, "path": SOURCE, "embedded_track_id": None},
                                {**TRACK, "id": 81, "path": None, "embedded_track_id": 0},
                            ],
                        },
                    ]
                },
            )

        async with httpx.AsyncClient(
            base_url="http://test/prefix/api/",
            headers={"X-API-KEY": "test"},
            transport=httpx.MockTransport(reply),
        ) as client:
            api = Bazarr(client)
            refs, total = await api.wanted("episode", 5, 3)
            self.assertEqual(
                (refs, total), ([EPISODE, Ref("episode", 457, 123), Ref("episode", 458, 123)], 8)
            )
            items = await api.items(refs)
            self.assertEqual(
                items,
                [
                    Item(
                        EPISODE,
                        VIDEO,
                        ("tr",),
                        ("da",),
                        (Subtitle("tr", SOURCE, 80), Subtitle("tr", None, 81)),
                    ),
                    Item(refs[2], "/other.mkv", (), (), (), untagged=True),
                ],
            )

    def test_only_missing_audio_languages_count_as_untagged(self) -> None:
        row = {"sonarrEpisodeId": 1, "sonarrSeriesId": 2, "path": VIDEO}
        row |= {"missing_subtitles": [], "subtitles": []}
        for audio, untagged in (
            (None, True),
            ([], True),
            ({"name": None, "code2": None}, True),
            # Bazarr's provider reads this tag itself and never asks for a language check.
            ([{"name": "Filipino", "code2": None}], False),
            ([{"name": "Turkish", "code2": "tr"}], False),
        ):
            with self.subTest(audio=audio):
                item = models.parse_item("episode", row | {"audio_language": audio})
                self.assertEqual(item.untagged, untagged)

    async def test_separate_regular_matches_from_transcription_candidates(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/providers/episodes")
            if request.method == "GET":
                self.assertEqual(dict(request.url.params), {"episodeid": "456"})
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                **CANDIDATE,
                                "release_info": ["translate Turkish audio -> English SRT"],
                            },
                            {**CANDIDATE, "release_info": ["Language detection failed"]},
                            {**CANDIDATE, "language": "en"},
                            {
                                **CANDIDATE,
                                "provider": "other",
                                "score": 100,
                                "orig_score": 360,
                                "subtitle": "regular",
                            },
                            {**CANDIDATE, "forced": "True"},
                            CANDIDATE,
                        ]
                    },
                )
            self.assertEqual(request.method, "POST")
            self.assertEqual(dict(request.url.params), {"episodeid": "456", "seriesid": "123"})
            self.assertEqual(
                parse_qs(request.content.decode()),
                {
                    "subtitle": ["token"],
                    "provider": ["whisperai"],
                    "hi": ["False"],
                    "forced": ["False"],
                    "original_format": ["False"],
                },
            )
            return httpx.Response(204)

        async with httpx.AsyncClient(
            base_url="http://test/api/", transport=httpx.MockTransport(reply)
        ) as client:
            api = Bazarr(client)
            item = Item(EPISODE, VIDEO, ("tr",), ("tr",), ())
            result = await api.candidates(item, "tr")
            self.assertEqual(result.regular_score, 360)
            token = result.token
            if token is None:
                self.fail("no transcription candidate")
            await api.download(EPISODE, token)

    async def test_translation_references_bazarrs_index(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "PATCH")
            self.assertEqual(str(request.url), "http://test/api/subtitles?action=translate")
            form = parse_qs(request.content.decode())
            self.assertEqual(form["language"], ["da"])
            self.assertEqual(form["type"], ["movie"])
            self.assertEqual(form["id"], ["42"])
            if "path" in form:
                self.assertEqual(form["path"], [SOURCE])
                self.assertNotIn("subtitles_id", form)
            else:
                self.assertEqual(form["subtitles_id"], ["81"])
            return httpx.Response(204)

        async with httpx.AsyncClient(
            base_url="http://test/api/", transport=httpx.MockTransport(reply)
        ) as client:
            api = Bazarr(client)
            await api.translate(MOVIE, Subtitle("tr", SOURCE, 80), "da")
            await api.translate(MOVIE, Subtitle("tr", None, 81), "da")

    async def test_ambiguous_candidates_and_unexpected_acknowledgements_fail_closed(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "http://test/api/providers/movies?radarrid=42")
            return httpx.Response(200, json={"data": [CANDIDATE, CANDIDATE]})

        async with httpx.AsyncClient(
            base_url="http://test/api/", transport=httpx.MockTransport(reply)
        ) as client:
            api = Bazarr(client)
            with self.assertRaises(ValueError):
                _ = await api.candidates(Item(MOVIE, VIDEO, ("tr",), ("tr",), ()), "tr")
            with self.assertRaises(ValueError):
                await api.download(MOVIE, "token")

    async def test_queue_providers_and_translator_settings(self) -> None:
        settings: dict[str, object] = {
            "translator_type": "lingarr",
            "lingarr_url": "http://lingarr:9876/ ",
            "lingarr_token": "secret",
        }
        garbled = False

        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            match request.url.path:
                case "/api/system/jobs":
                    names = [
                        ("Translating from TR to DA using Lingarr", "pending"),
                        ("Extracting and translating from TR to EN", "running"),
                        ("Translating from TR to DA using Lingarr", "running", "/tv/e.tr.srt"),
                        # Bazarr renames finished jobs, failed or not.
                        ("Translated from TR to UR using Lingarr", "failed"),
                        ("Translating from TR to UR using Lingarr", "completed"),
                        ("Searching missing subtitles", "running"),
                    ]
                    data = [
                        {"job_name": n, "status": s, "job_id": i, "progress_message": m}
                        for i, (n, s, m) in enumerate((*job, None)[:3] for job in names)
                    ]
                    return httpx.Response(200, json={"data": data})
                case "/api/providers":
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {"name": "opensubtitles", "status": "Good", "retry": "-"},
                                {
                                    "name": "whisperai",
                                    "status": "ConnectionError",
                                    "retry": "in 4 minutes",
                                },
                            ]
                        },
                    )
                case "/api/system/settings":
                    if garbled:
                        return httpx.Response(200, content=b'{"lingarr_token": "secret\xff"}')
                    return httpx.Response(200, json={"general": {}, "translator": settings})
                case _:
                    self.fail(f"unexpected {request.url}")

        async with httpx.AsyncClient(
            base_url="http://test/api/", transport=httpx.MockTransport(reply)
        ) as client:
            api = Bazarr(client)
            pairs, statuses, sources = await api.translation_jobs()
            self.assertEqual(dict(pairs), {("tr", "da"): 2, ("tr", "en"): 1})
            self.assertEqual(dict(statuses), {"pending": 1, "running": 2})
            self.assertEqual(dict(sources), {(digest("/tv/e.tr.srt"), "da"): 1})
            self.assertEqual(
                await api.provider_status("whisperai"), ("ConnectionError", "in 4 minutes")
            )
            self.assertIsNone(await api.provider_status("embeddedsubtitles"))
            translator = await api.translator()
            assert translator is not None
            self.assertEqual(
                (str(translator.url), translator.token), ("http://lingarr:9876", "secret")
            )
            self.assertNotIn("secret", repr(translator))
            settings["translator_type"] = "google_translate"
            self.assertIsNone(await api.translator())
            for url in ("ftp://lingarr", "http://user:pass@lingarr", "http://[::1"):
                settings |= {"translator_type": "lingarr", "lingarr_url": url}
                with self.subTest(url=url), self.assertRaises(ValueError):
                    _ = await api.translator()
            # Neither does an address httpx cannot parse.
            settings["lingarr_url"] = "http://lingarr:secret"
            with self.assertRaises(ValueError) as caught:
                _ = await api.translator()
            self.assertIsNone(caught.exception.__context__)
            # A body that does not decode stays out of the error.
            garbled = True
            with self.assertRaises(ValueError) as caught:
                _ = await api.translator()
            self.assertNotIn("secret", repr(caught.exception.args))
            self.assertIsNone(caught.exception.__context__)


class LingarrTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests_from_bazarr_are_read_newest_first(self) -> None:
        request = {
            "title": "Show - S01E01 · episode.tr.srt",
            "sourceLanguage": "tr",
            "mediaType": "Episode",
            "createdAt": "2026-12-18T03:54:00+00:00",
        }

        def reply(request_: httpx.Request) -> httpx.Response:
            self.assertEqual(request_.headers["X-Api-Key"], "secret")
            if request_.url.path == "/api/TranslationRequest/active":
                return httpx.Response(200, json=[{"mediaType": "Movie", "status": "Pending"}])
            self.assertEqual(request_.url.path, "/api/TranslationRequest/requests")
            self.assertEqual(dict(request_.url.params), {"pageSize": "100"})
            items = [
                {**request, "id": 3, "status": "Failed", "targetLanguage": "zh-CN",
                 "subtitleToTranslate": SOURCE,
                 "errorMessage": "All configured batch translation services failed."},
                # Lingarr's own file jobs are never Bazarr's.
                {**request, "id": 2, "jobId": "7", "status": "InProgress", "targetLanguage": "da",
                 "subtitleToTranslate": SOURCE},
                {**request, "id": 1, "status": "Completed", "targetLanguage": "da"},
            ]  # fmt: skip
            return httpx.Response(200, json={"items": items, "totalCount": 3})

        async with httpx.AsyncClient(
            base_url="http://lingarr/api/",
            headers={"X-Api-Key": "secret"},
            transport=httpx.MockTransport(reply),
        ) as client:
            api = Lingarr(client)
            self.assertEqual(
                await api.recent(),
                [
                    Request(3, "Failed", "Episode", "zh-cn", models.digest(SOURCE),
                            "All configured batch translation services failed."),
                    Request(2, "InProgress", "Episode", "da", None, None),
                    Request(1, "Completed", "Episode", "da", None, None),
                ],
            )  # fmt: skip
            self.assertEqual(await api.active(), 1)

    def test_failures_are_classified_by_who_must_act(self) -> None:
        for message, kind in (
            ("All configured batch translation services failed.", "backend"),
            ("All configured translation services failed for subtitle line.", "backend"),
            (
                "All configured batch translation services were skipped, no service supports tr->ur.",
                "permanent",
            ),
            ("The operation was canceled.", "backend"),
            ("The request timed out.", "backend"),
            ("Invalid subtitle format.", "item"),
            (None, "item"),
        ):
            with self.subTest(message=message):
                self.assertEqual(classify(message), kind)
