"""Synthetic, unprivileged Linux component checks."""

import sys
from unittest import SkipTest


def require_linux():
    if sys.platform != "linux":
        raise SkipTest("requires Linux")
