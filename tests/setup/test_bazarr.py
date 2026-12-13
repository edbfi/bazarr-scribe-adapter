"""Bazarr's GET settings shape and form contract on bfe4593b and 63233e50."""

from collections import deque
from urllib.parse import parse_qs

import httpx
import pytest

from bazarr_scribe_adapter.setup.bazarr import plan
from bazarr_scribe_adapter.setup.model import SetupError

_URL = "http://bazarr.private/sub/api/"
_ADAPTER = "https://adapter.private/base"
_LINGARR = "https://lingarr.private"
_SECRET = "a+b-c_d"
_GENERAL = {"enabled_providers": ["first", "second"], "use_whisper_fallback": True}
_WHISPER = {"endpoint": "https://previous.private", "pass_video_name": False}
_TRANSLATOR = {
    "translator_type": "google_translate",
    "lingarr_url": "https://other.private",
    "lingarr_token": "old-secret",
}
_BEFORE = {
    "general": _GENERAL,
    "whisperai": _WHISPER,
    "translator": _TRANSLATOR,
    "auth": {"apikey": "unrelated-secret"},
}
_ITEM = {"language": "tr", "hi": "False", "forced": "False", "audio_exclude": "False"}
_PROFILES = [{"items": [_ITEM, {**_ITEM, "language": "da", "hi": "Excluded"}]}]


def test_narrow_form_and_readback() -> None:
    after = {
        "general": {
            "enabled_providers": ["first", "second", "whisperai"],
            "use_whisper_fallback": False,
        },
        "whisperai": {"endpoint": _ADAPTER, "pass_video_name": True},
        "translator": {
            "translator_type": "lingarr",
            "lingarr_url": _LINGARR,
            "lingarr_token": _SECRET,
        },
    }
    settings = deque([_BEFORE, _BEFORE, after, after, after])
    posts: list[dict[str, list[str]]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sub/api/system/languages/profiles":
            assert request.method == "GET"
            return httpx.Response(200, json=_PROFILES)
        assert request.url.path == "/sub/api/system/settings"
        if request.method == "GET":
            return httpx.Response(200, json=settings.popleft())
        assert request.method == "POST"
        posts.append(parse_qs(request.content.decode(), keep_blank_values=True))
        return httpx.Response(204)

    with httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client:
        edit = plan(
            client,
            adapter_url=_ADAPTER,
            lingarr_url=_LINGARR,
            lingarr_key=_SECRET,
            sources=("tr",),
            targets=("da",),
        )
        assert not posts and not edit.warnings
        assert len(edit.changes) == 7
        assert [(c.current, c.proposed) for c in edit.changes if c.private] == [
            (_WHISPER["endpoint"], _ADAPTER),
            (_TRANSLATOR["lingarr_url"], _LINGARR),
            ("old-secret", _SECRET),
        ]
        for value in (".private", _SECRET, "old-secret", "unrelated-secret"):
            assert value not in repr((edit, edit.changes))
        edit.apply(client)
        repeat = plan(client, adapter_url=_ADAPTER, lingarr_url=_LINGARR, lingarr_key=_SECRET)
        assert not repeat.changes
        repeat.apply(client)
    assert not settings
    assert posts == [
        {
            "settings-general-enabled_providers": ["first", "second", "whisperai"],
            "settings-whisperai-endpoint": [_ADAPTER],
            "settings-whisperai-pass_video_name": ["true"],
            "settings-general-use_whisper_fallback": ["false"],
            "settings-translator-translator_type": ["lingarr"],
            "settings-translator-lingarr_url": [_LINGARR],
            "settings-translator-lingarr_token": [_SECRET],
        }
    ]


@pytest.mark.parametrize("drift", ["providers", "unchanged", "wrong-instance"])
def test_no_write_on_drift(drift: str) -> None:
    general = dict(_GENERAL, use_whisper_fallback=False)

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path.endswith("/profiles"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"general": general, "whisperai": _WHISPER})

    with httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client:
        edit = plan(client, adapter_url=_ADAPTER, lingarr_url=None)
        assert edit.warnings
        if drift == "providers":
            general["enabled_providers"] = ["added-later"]
        elif drift == "unchanged":
            general["use_whisper_fallback"] = True
        else:
            client.base_url = "https://different.private/api/"
        with pytest.raises(SetupError, match=r"changed|different"):
            edit.apply(client)


@pytest.mark.parametrize("response", [200, 204])
def test_translation_only_refuses_unconfirmed_update(response: int) -> None:
    translator = {**_TRANSLATOR, "translator_type": "lingarr", "lingarr_url": _LINGARR}
    posts: list[bytes] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.content)
            return httpx.Response(response)
        if request.url.path.endswith("/profiles"):
            return httpx.Response(200, json=_PROFILES)
        return httpx.Response(200, json={"general": {}, "translator": translator})

    with httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client:
        existing = plan(client, adapter_url=None, lingarr_url=_LINGARR)
        assert not existing.changes
        edit = plan(client, adapter_url=None, lingarr_url=_LINGARR, lingarr_key="new-key")
        assert len(edit.changes) == 1
        assert edit.changes[0].private
        with pytest.raises(SetupError, match="did not confirm"):
            edit.apply(client)
    assert posts == [b"settings-translator-lingarr_token=new-key"]


def test_profile_limits_duplicate_jobs_and_private_unrecognized_translator() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/profiles"):
            return httpx.Response(
                200,
                json=[
                    {
                        "items": [
                            {**_ITEM, "audio_exclude": "True"},
                            {**_ITEM, "language": "da", "hi": "True"},
                            {**_ITEM, "language": "da", "forced": "True"},
                        ]
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                **_BEFORE,
                "translator": {
                    **_TRANSLATOR,
                    "translate_fallback_enabled": True,
                    "translator_type": "private",
                },
                "whisperai": {"endpoint": _ADAPTER + "/", "pass_video_name": True},
                "general": {"enabled_providers": ["whisperai"], "use_whisper_fallback": False},
            },
        )

    with httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client:
        edit = plan(
            client, adapter_url=_ADAPTER, lingarr_url=_LINGARR, targets=("da",), sources=("tr",)
        )
        assert all(c.private for c in edit.changes)
        assert len(edit.changes) == 3
        assert any("matching audio" in warning for warning in edit.warnings)
        assert any("targets" in warning for warning in edit.warnings)
        assert any("duplicate" in warning for warning in edit.warnings)


@pytest.mark.parametrize("token", ["00123", "true", "false", "null", "None", "undefined"])
def test_reject_lossy_token(token: str) -> None:
    with (
        httpx.Client(
            base_url=_URL,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=_BEFORE)),
        ) as client,
        pytest.raises(SetupError, match="alter"),
    ):
        _ = plan(client, adapter_url=None, lingarr_url=_LINGARR, lingarr_key=token)


@pytest.mark.parametrize("value", [None, "first", [None], [""], ["null"], [42]])
def test_bad_providers_cannot_be_overwritten(value: object) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200, json={**_BEFORE, "general": {**_GENERAL, "enabled_providers": value}}
        )

    with (
        httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client,
        pytest.raises(SetupError, match="provider"),
    ):
        _ = plan(client, adapter_url=_ADAPTER, lingarr_url=None)


@pytest.mark.parametrize("endpoint", ["settings", "profile", "html"])
def test_unrecognized_responses_fail_before_writing(endpoint: str) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if endpoint == "html":
            return httpx.Response(200, text="login required at private")
        if endpoint == "settings":
            return httpx.Response(200, json={**_BEFORE, "whisperai": {"pass_video_name": True}})
        if request.url.path.endswith("/profiles"):
            return httpx.Response(200, json=[{"items": [{"language": "private"}]}])
        return httpx.Response(200, json=_BEFORE)

    with (
        httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client,
        pytest.raises(SetupError) as error,
    ):
        _ = plan(client, adapter_url=_ADAPTER, lingarr_url=None)
    assert "private" not in str(error.value)


def test_matching_audio_only_target_and_new_unauthenticated_destination() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/profiles"):
            return httpx.Response(
                200,
                json=[
                    {"items": [_ITEM, {**_ITEM, "language": "da", "audio_only_include": "True"}]}
                ],
            )
        return httpx.Response(200, json=_BEFORE)

    with httpx.Client(base_url=_URL, transport=httpx.MockTransport(serve)) as client:
        edit = plan(client, adapter_url=None, lingarr_url=_LINGARR, targets=("da",))
        assert any("require matching audio" in warning for warning in edit.warnings)
        assert any(c.current == "old-secret" and not c.proposed and c.private for c in edit.changes)
