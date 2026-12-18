import os
from typing import cast, final
from unittest.mock import patch

from bazarr_scribe_adapter.gateway import routes
from bazarr_scribe_adapter.storage import jobs

from .case import ASR_PARAMS, PCM, SRT, TURKISH, VIDEO, GatewayCase


@final
class RoutesTests(GatewayCase):
    def test_unsupported_requests_are_empty(self) -> None:
        for key, value in (
            ("task", "translate"),
            ("language", "fr"),
            ("encode", "true"),
            ("video_file", ""),
        ):
            response = self.asr(**{key: value})
            self.assertEqual((response.status_code, response.content), (400, b""))
        response = self.client.post("/detect-language")
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        status = cast("object", self.client.get("/status").json())
        self.assertIsInstance(status, dict)
        self.assertIn("version", cast("dict[object, object]", status))
        self.assertEqual(self.provider.calls, [])

    def test_invalid_output_and_captions_are_rejected(self) -> None:
        jobs.arm(VIDEO, 2)
        for overrides in ({"output": "json"}, {"captions": "yes"}):
            with self.subTest(**overrides):
                response = self.asr(**overrides)
                self.assertEqual((response.status_code, response.content), (400, b""))
        response = self.client.post(
            "/asr",
            params=[*ASR_PARAMS.items(), ("captions", "false"), ("captions", "false")],
            files={"audio_file": PCM},
        )
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_extra_multipart_fields_leave_permit_available(self) -> None:
        jobs.arm(VIDEO, 2)
        response = self.client.post(
            "/asr", params=ASR_PARAMS, files=[("audio_file", PCM), ("audio_file", PCM)]
        )
        self.assertEqual((response.status_code, response.content), (400, b""))
        response = self.client.post(
            "/asr", params=ASR_PARAMS, data={"extra": "value"}, files={"audio_file": PCM}
        )
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_malformed_configuration_fails_closed(self) -> None:
        jobs.arm(VIDEO, 2)
        for name, value in (("SCRIBE_LANGUAGES", "tr"), ("SCRIBE_CAPTIONS", "flase")):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                self.assertEqual(self.client.get("/healthz").status_code, 503)
                response = self.asr()
                self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])

    def test_explicit_captions_override_bypasses_malformed_default(self) -> None:
        jobs.arm(VIDEO, 2)
        with patch.dict(os.environ, {"SCRIBE_CAPTIONS": "flase"}):
            self.assertEqual(self.client.get("/healthz").status_code, 503)
            response = self.asr(captions="false")
        self.assertEqual((response.status_code, response.text), (200, SRT))
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_duplicate_parameters_and_incomplete_form_leave_permit_available(self) -> None:
        jobs.arm(VIDEO, 2)
        for key in ASR_PARAMS:
            with self.subTest(key=key):
                response = self.client.post(
                    "/asr",
                    params=[*ASR_PARAMS.items(), (key, ASR_PARAMS[key])],
                    files={"audio_file": PCM},
                )
                self.assertEqual((response.status_code, response.content), (400, b""))
        request = self.client.build_request(
            "POST", "/asr", params=ASR_PARAMS, files={"audio_file": PCM}
        )
        body = request.read()
        end = body.rindex(b"--\r\n")
        response = self.client.post(
            "/asr",
            params=ASR_PARAMS,
            headers={"content-type": request.headers["content-type"]},
            content=body[:end] + b"\r\n",
        )
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_short_audio_preserves_permit(self) -> None:
        jobs.arm(VIDEO, 2)
        response = self.asr(bytes(3198))
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_size_cap_and_partial_sample(self) -> None:
        with patch.object(routes, "MAX_PCM_BYTES", 8):
            self.assertEqual(self.asr(bytes(10)).status_code, 413)
            self.assertEqual(self.asr(bytes(3)).status_code, 400)
            self.assertEqual(self.asr(bytes(32_000)).status_code, 413)
        self.assertEqual(self.provider.calls, [])
