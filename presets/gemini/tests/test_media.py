"""Exercise inline media through the HTTP gateway and worker exchange."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from socket import socketpair
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.registration import source_snapshot
from portico.broker import Config
from portico.public import read_json
from runtime.common.inference_worker import run_worker
from runtime.common.lane_daemon import LaneDaemon, exchange_with_lane
from runtime.common.lane_gateway import build_lane_service
from runtime.mac.tests.test_lane_gateway import mock_channel
from tests.public_http import Harness, LOCAL


MIB = 1024 * 1024
FLASH = "gemini-3.8-flash"
PRO = "gemini-pro-latest"
MP4 = b"\0\0\0\x18ftypmp42"


def encoded(data):
    return b64encode(data).decode("ascii")


def video(data):
    return {"type": "file", "file": {"filename": "clip.mp4",
                                    "file_data": "data:video/mp4;base64," + encoded(data)}}


def audio(data, format):
    return {"type": "input_audio", "input_audio": {"data": encoded(data), "format": format}}


class GeminiMediaTests(TestCase):
    def setUp(self):
        self.snapshot = source_snapshot()
        self.auth = Mock()
        self.auth.exchange.side_effect = lambda request, decode: decode(
            b'{"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"fixture"}]}}],'
            b'"usageMetadata":{"promptTokenCount":42,"promptTokensDetails":'
            b'[{"modality":"VIDEO","tokenCount":30},{"modality":"AUDIO","tokenCount":12}]}}')
        self.config = Config(LOCAL, body_limit=32 * MIB, image_limit=MIB)
        lanes = {model.lane_id for model in self.snapshot.catalog.models if model.state == "enabled"}
        self.service = build_lane_service(self.config, self.snapshot, dict.fromkeys(lanes),
                                          dict.fromkeys(lanes, 430), exchange=self.exchange)
        self.harness = Harness(self, config=self.config)
        self.harness.server.service = self.service

    @contextmanager
    def launch(self, assignment, uid):
        entry, worker = socketpair()
        credential, peer = socketpair()
        with ThreadPoolExecutor(1) as pool, peer, entry:
            future = pool.submit(run_worker, worker, credential, assignment, self.snapshot,
                                 image_limit=self.config.image_limit, body_limit=self.config.body_limit,
                                 auth_factory=lambda *args, **kwargs: self.auth)
            yield entry
            future.result()

    def exchange(self, path, owner, assignment, payload, deadline, *, request_limit):
        daemon = LaneDaemon(assignment.lane_id, owner, {"501": {"seats": [assignment.seat]}},
                            launch=self.launch, validate=lambda _: None,
                            maximum_seconds=60, peer_uid=lambda _: 501, snapshot=self.snapshot,
                            runtime={"body_limit": self.config.body_limit})
        entry, peer = socketpair()
        with ThreadPoolExecutor(1) as pool, entry, peer:
            def open_channel(*_):
                return mock_channel(entry, lambda _: pool.submit(daemon.serve_peer, peer))

            with patch("runtime.common.lane_daemon.socket", side_effect=open_channel):
                return exchange_with_lane(path, owner, assignment, payload, deadline,
                                          peer_uid=lambda _: owner, snapshot=self.snapshot,
                                          request_limit=request_limit)

    def request(self, *parts, model=FLASH, **options):
        return self.harness.http({**options,"model": model, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Review the clip."}, *parts]}]})

    def test_inline_video_and_audio_and_usage(self):
        wav = b"RIFF\0\0\0\0WAVE"
        mp3 = b"\xff\xfb\x90\x64"
        status, _, body = self.request(video(MP4), audio(wav, "wav"), audio(mp3, "mp3"), audio(b"ID3", "mp3"), model=PRO)
        self.assertEqual(status, 200)
        self.assertEqual(read_json(body)["usage"], {
            "prompt_tokens": 42, "prompt_tokens_details": {"modality_tokens": {"VIDEO": 30, "AUDIO": 12}}})
        request = self.auth.exchange.call_args.args[0]
        self.assertIn("/models/" + PRO + ":generateContent", request.url)
        self.assertEqual(read_json(request.body)["contents"][0]["parts"], [
            {"text": "Review the clip."},
            *({"inline_data": {"mime_type": mime, "data": encoded(data)}} for mime, data in
              (("video/mp4", MP4), ("audio/wav", wav), ("audio/mpeg", mp3), ("audio/mpeg", b"ID3"))),
        ])
        status, _, stream = self.request(audio(wav, "wav"), stream=True, stream_options={"include_usage": True})
        self.assertEqual(status, 200)
        usage = read_json(stream.split(b"\n\n")[-3][6:])["usage"]
        self.assertEqual(usage, read_json(body)["usage"])

    def test_exactly_16_mib_through_http_and_worker_frames(self):
        data = MP4.ljust(16 * MIB, b"\0")
        self.assertEqual(self.request(video(data))[0], 200)
        part = read_json(self.auth.exchange.call_args.args[0].body)["contents"][0]["parts"][1]
        self.assertEqual(part["inline_data"]["data"], encoded(data))

    def test_invalid_media_stops_before_upstream_with_part_details(self):
        for part, model, reason in (
            (video(MP4.ljust(16 * MIB + 1, b"\0")), FLASH, "media_limit_exceeded"),
            (video(b"wrong"), FLASH, "media_signature_mismatch"),
            (audio(b"wrong", "wav"), FLASH, "media_signature_mismatch"),
            ({"type": "input_audio", "input_audio": {"data": "%%%=", "format": "mp3"}},
             FLASH, "media_base64_invalid"),
            (audio(b"ID3", "ogg"), FLASH, "media_format_unsupported"),
            (video(MP4), "glm-5.3-flash", "part_type_unsupported"),
            (audio(b"ID3", "mp3"), "glm-5.3-flash", "part_type_unsupported"),
            ({"type": "video_url", "video_url": {}}, FLASH, "part_type_unsupported"),
            ({"type": "image_url", "image_url": {"url": video(MP4)["file"]["file_data"]}},
             FLASH, "media_in_image_url"),
        ):
            with self.subTest(type=part["type"], model=model, reason=reason):
                status, _, body = self.request(part, model=model)
                self.assertEqual(status, 400)
                report = read_json(body)
                self.assertEqual(report["error"]["code"], "invalid_request")
                details = report["error_details"]
                self.assertEqual(details, {
                    "message_index": 0, "part_index": 1, "part_type": part["type"], "reason": reason,
                    **({"decoded_bytes": 16 * MIB + 1, "limit_bytes": 16 * MIB}
                       if reason == "media_limit_exceeded" else {}),
                })
        self.auth.exchange.assert_not_called()

    def test_cli_preserves_media_error_details(self):
        request = {"model": FLASH, "messages": [{"role": "user", "content": [video(b"wrong")]}]}
        status, body = self.harness.cli(request)
        self.assertEqual(status, 1)
        self.assertEqual(body["error_code"], "invalid_request")
        self.assertEqual(body["error_details"], {
            "message_index": 0, "part_index": 0, "part_type": "file", "reason": "media_signature_mismatch",
        })
        self.auth.exchange.assert_not_called()

    def test_pro_is_listed(self):
        self.assertIn(PRO, {item["id"] for item in read_json(self.service.models().body)["data"]})
