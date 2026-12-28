from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lanes.presets import using
from setup.linux import settings as linux
from setup.mac import verify_review
from setup.mac.tests.test_lane_deployment import image_settings
from tests import require_presets
from tests.test_preset_selection import stage_bundle
from presets.openai_image.deploy import validate_sources


class ImageSource(TestCase):
    def test_image_only_file_build(self):
        from setup.mac.settings import template as mac_template
        from setup.mac.tests.test_lane_deployment import PYTHON
        from .test_openai_image import settings

        with using({"openai_image": {}}):
            for platform in ("mac", "linux"):
                extra = ("openai-image",)
                data = (dict(mac_template({}, extra_lanes=extra), python=PYTHON) if platform == "mac"
                        else linux.template(extra_lanes=extra))
                image = data["accounts"]["openai-image"]
                self.assertEqual(image["image_budget"]["timezone"], "UTC")
                self.assertEqual(image["binding"], {"kind": "file", "name": "openai-image"})
                image["prefix"] = "example-"
                image["image_budget"]["pricing"] = settings()["image_budget"]["pricing"]
                with self.subTest(platform=platform), TemporaryDirectory() as directory:
                    stage_bundle(Path(directory), platform, data)

    def test_mac_independent_credential(self):
        require_presets("openai_compatible")
        data = image_settings()
        image = data["accounts"]["openai-image"]
        image.update(binding={"kind": "file", "name": "openai-image"}, prefix="image-")
        verify_review.approved_files(data)
        del data["accounts"]["openai-api"]
        verify_review.approved_files(data)

    def test_non_fixed_source_rejected_even_without_api_lane(self):
        image = {"binding": {"kind": "file", "name": "openai-api"}}
        with patch("adapters.file.fixed_item", False), self.assertRaisesRegex(ValueError, "requires its fixed source"):
            validate_sources("linux", {"openai-image": image})
