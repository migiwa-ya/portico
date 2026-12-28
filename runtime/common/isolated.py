"""Load approved packages from a fixed tree without changing sys.path."""

from importlib.util import module_from_spec, spec_from_file_location
from types import ModuleType
import sys


def load_packages(root, packages=("portico", "lanes", "runtime")):
    for name in packages:
        if name == "presets":
            continue
        spec = spec_from_file_location(name, root / name / "__init__.py")
        package = module_from_spec(spec)
        sys.modules[name] = package
        spec.loader.exec_module(package)
    if "lanes" in packages:
        from lanes.presets import current
        current()
    if "lanes" in packages or "presets" in packages:
        package = ModuleType("presets")
        package.__path__ = [str(root / "presets")]
        sys.modules["presets"] = package
