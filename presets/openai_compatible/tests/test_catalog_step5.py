"""Exercise the step-5 model in the managed broker."""

from base64 import b64encode
import json
import unittest


from tests import http_support as runtime
from presets.openai_compatible.codec import GO_METHOD, GO_URL
from tests.registration_support import fixture_snapshot

from tests.public_http import FIXTURES, Harness


EFFORTS = ("low", "medium", "high", "xhigh", "max")
REQUEST = {
    "model": "step-5",
    "messages": [{"role": "user", "content": "Say hello"}],
    "max_tokens": 256,
}


class ManagedModelTests(unittest.TestCase):

    def test_managed_broker_wire(self):
        snapshot = fixture_snapshot()
        h = Harness(self)
        rejected = {
            "none": dict(REQUEST, reasoning_effort="none"),
            "unknown_effort": dict(REQUEST, reasoning_effort="minimal"),
            "medium_other_go_seat": dict(REQUEST, model="qwen4-max", reasoning_effort="medium"),
        }
        for mime, filename in (("image/jpeg", "pixel.jpg"), ("image/png", "pixel.png")):
            image = b64encode((FIXTURES / filename).read_bytes()).decode("ascii")
            rejected[mime] = dict(REQUEST, messages=[{"role": "user", "content": [
                {"type": "text", "text": "Say hello"},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image}"}},
            ]}])

        proxy = runtime.Proxy("egress.invalid:3128")
        h.server.service = runtime.build_service(h.config, snapshot=snapshot,
                                                 resolver=h.resolver, transport=h.transport, proxy=proxy)
        for effort in (None, *EFFORTS):
            with self.subTest(effort=effort):
                request = dict(REQUEST)
                body = {
                    "model": "step-5",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "Say hello"}]}],
                    "max_tokens": 256,
                }
                if effort is not None:
                    request["reasoning_effort"] = effort
                    body["reasoning_effort"] = effort
                http_status, _, reply = h.http(request)
                self.assertEqual(http_status, 200)
                self.assertEqual(json.loads(reply)["choices"][0]["message"]["content"], "hello")
                h.resolver.assert_called_once()
                h.transport.send.assert_called_once()
                sealed = h.transport.send.call_args.args[0]
                self.assertEqual((sealed.method, sealed.url, json.loads(sealed.body)),
                                 (GO_METHOD, GO_URL, body))
                h.resolver.reset_mock()
                h.transport.send.reset_mock()
        for case, request in rejected.items():
            with self.subTest(case=case):
                status, _, error = h.http(request)
                self.assertEqual((status, json.loads(error)["error"]["code"]),
                                 (400, "invalid_request"))
                h.resolver.assert_not_called()
                h.transport.send.assert_not_called()
