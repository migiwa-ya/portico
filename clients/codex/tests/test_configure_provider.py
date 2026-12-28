from unittest import TestCase, skipIf

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

from clients.codex.configure_provider import configuration


@skipIf(tomllib is None, "requires tomllib")
class ConfigureProviderTests(TestCase):
    def test_responses_loopback_provider_uses_only_local_token_reference(self):
        config = tomllib.loads(configuration())
        self.assertEqual(config["model"], "gpt-6.3-astra")
        self.assertEqual(config["model_provider"], "portico")
        self.assertEqual(config["model_providers"]["portico"], dict(
            name="Portico", base_url="http://127.0.0.1:18765/v1", env_key="PORTICO_LOCAL_TOKEN",
            wire_api="responses", requires_openai_auth=False, request_max_retries=0, stream_max_retries=0))

    def test_boundaries_and_injection_are_rejected(self):
        for port in (1, 65535):
            self.assertEqual(tomllib.loads(configuration(port, "glm-5.3-flash"))["model_providers"]["portico"]["base_url"],
                             f"http://127.0.0.1:{port}/v1")
        for port in (0, 65536, True, "18765"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                configuration(port)
        for model in ("", "a\"\nmodel_provider=\"openai", "a" * 129, None):
            with self.subTest(model=model), self.assertRaises(ValueError):
                configuration(model=model)
