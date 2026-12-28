"""Build a Linux review stage with an optional approved native archive (no root needed)."""

import argparse
from portico.public import read_json
from pathlib import Path

from .verify_review import build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("settings", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("archive", type=Path, nargs="?")
    parser.add_argument("archive_sha256", nargs="?")
    args = parser.parse_args()
    print(build(read_json(args.settings.read_bytes()), args.archive, args.archive_sha256, args.output))


if __name__ == "__main__":
    main()
