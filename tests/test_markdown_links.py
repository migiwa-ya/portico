"""Check local Markdown links and the public documentation boundary."""

import os
from pathlib import Path
import re
import subprocess
from unittest import TestCase
from urllib.parse import unquote, urlsplit

from tests import require_presets


ROOT = Path(__file__).resolve().parents[1]


def files(root):
    try:
        if not (root / ".git").exists():
            raise OSError
        names = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        for directory, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d not in {".tmp", ".git", "__pycache__"}]
            for name in names:
                yield Path(directory, name).relative_to(root)
    else:
        for name in names.split(b"\0"):
            if name:
                yield Path(os.fsdecode(name))


class MarkdownLinks(TestCase):
    def test_relative_links(self):
        self.check_links(ROOT, preset_links=False)

    def test_preset_links(self):
        require_presets("anthropic", "colab", "gemini", "github", "jev",
                        "openai_compatible", "openai_image")
        self.check_links(ROOT, preset_links=True)

    def check_links(self, root, preset_links=None):
        documents = {}
        headings = {}
        for name in files(root):
            path = root / name
            if path.suffix != ".md" or not path.is_file():
                continue
            body = re.sub(r"^ {0,3}```.*?^ {0,3}```[ \t]*$", "", path.read_text(), flags=re.M | re.S)
            documents[path] = body
            ids = headings[path] = set()
            for title in re.findall(r"^#{1,6} +(.+)$", body, re.M):
                slug = re.sub(r"[^\w -]", "", title.strip().lower()).replace(" ", "-")
                anchor = slug
                i = 0
                while anchor in ids:
                    i += 1
                    anchor = f"{slug}-{i}"
                ids.add(anchor)

        for path, body in documents.items():
            for link in re.findall(r"\]\(([^)\s]+)\)", body):
                url = urlsplit(link)
                if url.scheme or url.netloc or url.path.startswith("/"):
                    continue
                target = (path.parent / unquote(url.path)).resolve() if url.path else path
                if preset_links is not None and target.is_relative_to(root / "presets") != preset_links:
                    continue
                with self.subTest(document=str(path.relative_to(root)), link=link):
                    self.assertTrue(target.exists())
                    if url.fragment:
                        self.assertIn(unquote(url.fragment), headings.get(target, set()))
