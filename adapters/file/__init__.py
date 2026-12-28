"""Direct credentials from the service's protected systemd copies."""

from time import monotonic

from adapters import Deployment, Input
from adapters.credentials import read_copy, valid_name

kind = "file"
fixed_item = True
mac_type = "FileSource"
mac_swift = "FileSource.swift"
fields = set()
modules = ("__init__.py",)
INPUT = Input(64 * 1024, bytes.decode)


def template_ref(lane, index, bootstrap=""):
    return {"kind": kind, "name": lane}


def validate_ref(ref):
    if ref.keys() != {"kind", "name"} or ref["kind"] != kind or not valid_name(ref["name"]):
        raise ValueError("invalid file binding")


def caller_ref(ref, item):
    result = dict(ref, name=item)
    validate_ref(result)
    return result, item


def identity(ref):
    return ref["name"]


def relative(ref):
    return "secrets/" + ref["name"]


def deployment(settings, refs):
    return Deployment({relative(ref): INPUT for ref in refs})


class FileSource:
    def resolve(self, row, expires):
        if monotonic() >= expires:
            raise TimeoutError()
        _, value = read_copy(row["binding"]["name"], INPUT.maximum, INPUT.decode)
        if monotonic() >= expires:
            raise TimeoutError()
        return value, None


def open(base):
    return FileSource()
