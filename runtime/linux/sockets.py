import re
import stat


def lane_service_name(label, lane):
    if (not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", label)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane)):
        raise ValueError("invalid lane unit name")
    return label + "-lane-" + lane + ".service"


def reviewed_request_gid(root, lane):
    # The root-only review is unavailable to callers and lanes. Use the
    # reviewed, read-only unit copy, including for legacy single callers.
    unit = lane_service_name(root.name, lane).removesuffix(".service") + ".socket"
    lines = (root / "systemd" / unit).read_text(encoding="ascii").splitlines()
    groups = [line.removeprefix("SocketGroup=") for line in lines if line.startswith("SocketGroup=")]
    if len(groups) != 1 or not groups[0].isdigit() or not 0 < int(groups[0]) < 2**32 - 1:
        raise ValueError("invalid request socket group")
    return int(groups[0])


def sweep_socket_path(root, lane):
    return root / "run" / (lane + ".sweep.sock")


def socket_metadata(path, gid, mode=0o660):
    info = path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_gid != gid
            or stat.S_IMODE(info.st_mode) != mode):
        raise ValueError("unexpected activated socket metadata")
