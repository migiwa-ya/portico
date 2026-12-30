"""Render system units for Linux lanes and the key bridge."""

from pathlib import Path
import re

from lanes.hooks import section_hooks, shared_directory
from runtime.common.paths import valid_script
from runtime.linux.identity import ACCOUNT, absolute_path
from runtime.linux.sockets import lane_service_name, sweep_socket_path
from .session_deployment import SESSIONS, has_ledger

KNOWN_FLUSH_UNITS = ("soft-reboot-cleanup.service", "nftables.service")


def flush_units(units):
    if (type(units) is not list or any(
            type(unit) is not str or len(unit) > 253 or unit.startswith("portico-")
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*(?:\.[a-zA-Z0-9_-]+)*\.service", unit)
            for unit in units) or len(set(units)) != len(units)):
        raise ValueError("invalid nftables_flush_units")
    return units


def systemd_paths(files):
    """Return registration paths relative to the system unit directory."""
    return sorted(Path(name).relative_to("systemd") for name in files if name.startswith("systemd/"))


def unit_names(paths):
    """Select top-level units, excluding files in drop-in directories."""
    return [path.name for path in paths if len(path.parts) == 1]


def sweep_unit_name(label, lane):
    return label + "-sweep-" + lane


def nftables_check_units(label):
    base = label + "-nftables-check"
    return base + ".service", base + ".timer"


def _unit(section, rows):
    return "[" + section + "]\n" + "\n".join(key + "=" + str(value) for key, value in rows) + "\n"


def _socket(path, group, service, name, *, mode="0660", options=()):
    if len(str(path).encode()) >= 108:
        raise ValueError("Unix socket path too long")
    return (_unit("Unit", [("Description", "Portico " + name + " socket")]) + "\n" +
            _unit("Socket", [("ListenStream", path), ("SocketUser", "root"), ("SocketGroup", group),
                             ("SocketMode", mode), ("DirectoryMode", "0711"),
                             ("RemoveOnStop", "yes"), ("FileDescriptorName", name), ("Service", service),
                             *options]) +
            "\n" + _unit("Install", [("WantedBy", "sockets.target")]))


def connect_socket(listener, descriptor, service):
    host, port = listener
    return (_unit("Unit", [("Description", "Portico " + descriptor + " socket")]) + "\n" +
            _unit("Socket", [("ListenStream", f"{host}:{port}"), ("Accept", "no"),
                             ("Backlog", 32), ("FileDescriptorName", descriptor),
                             ("Service", service)]) + "\n" +
            _unit("Install", [("WantedBy", "sockets.target")]))


def relay_service(root, user, interpreter, sockets, hook):
    required = " ".join(sockets)
    return (_service(root, user, interpreter, "runtime/linux/egress_proxy_entry.py", (hook,),
                     sockets=sockets, kind="notify") + "\n" +
            _unit("Unit", [("Requires", required), ("After", required)]) + "\n" +
            _unit("Service", [("NotifyAccess", "main"), ("TimeoutStartSec", "10s"),
                              ("ProtectProc", "invisible"),
                              ("InaccessiblePaths", " ".join(f"-{root}/{part}" for part in
                                                             ("state", "jobs", "secrets", "run/keys")))]))


def _service(root, user, interpreter, entry, args, *, scratch=None, socket_group=None,
             sockets=(), credentials=(), ledger=None, kind="simple", unix_only=False):
    if not valid_script(entry):
        raise ValueError("invalid service entry")
    rows = [("Type", kind), ("User", user), ("Group", user),
            ("ExecStart", f"{interpreter} -I -B {root}/python/{entry}" +
             (" " + " ".join(args) if args else "")),
            ("WorkingDirectory", root), ("UMask", "0077"),
            ("NoNewPrivileges", "yes"), ("ProtectSystem", "strict"), ("ProtectHome", "yes"),
            ("InaccessiblePaths", "-/run/WSL"),
            ("PrivateTmp", "yes"), ("PrivateDevices", "yes"), ("ProtectKernelTunables", "yes"),
            ("ProtectKernelModules", "yes"), ("ProtectKernelLogs", "yes"), ("ProtectControlGroups", "yes"),
            ("RestrictSUIDSGID", "yes"), ("RestrictRealtime", "yes"), ("RestrictNamespaces", "yes"),
            ("LockPersonality", "yes"), ("SystemCallArchitectures", "native"),
            ("RestrictAddressFamilies", "AF_UNIX" if unix_only or kind == "oneshot" else "AF_UNIX AF_INET AF_INET6"),
            ("CapabilityBoundingSet", ""), ("AmbientCapabilities", ""),
            ("KillMode", "control-group"), ("TimeoutStopSec", "5s"),
            ("LimitCORE", "0"), ("StandardOutput", "null"), ("StandardError", "journal")]
    if scratch:
        rows += [("ReadWritePaths", scratch), ("ProtectProc", "invisible"),
                 ("SupplementaryGroups", socket_group)]
    else:
        rows += [("ReadWritePaths", "")]
    if ledger is not None:
        rows += [("ReadOnlyPaths" if kind == "oneshot" else "ReadWritePaths", ledger)]
    if kind == "oneshot":
        rows += [("TimeoutStartSec", "610s")]  # daemon operation limits can allow up to 600s
    rows += [("Sockets", " ".join(sockets))] if sockets else []
    rows += [("LoadCredential", name + ":" + str(source)) for name, source in credentials]
    return (_unit("Unit", [("Description", "Portico " + Path(entry).stem), ("After", "network-online.target"),
                           ("Wants", "network-online.target")]) + "\n" + _unit("Service", rows))


def render_units(root, label, accounts, *, socket_gid, bridge_user, python,
                 sources, bridge_group=None, sections=None):
    root = absolute_path(str(root))
    interpreter = absolute_path(python["executable"])
    if (not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", label)
            or not re.fullmatch(ACCOUNT, bridge_user)
            or type(socket_gid) is not int or not 0 < socket_gid < 2**32 - 1):
        raise ValueError("invalid unit configuration")
    units = {}
    bridge_group = bridge_group or bridge_user
    if not re.fullmatch(ACCOUNT, bridge_group):
        raise ValueError("invalid bridge socket group")
    bridge_service = label + "-bridge.service"
    bridge_sockets = (label + "-control.socket", label + "-key.socket")
    for filename, relative, name in zip(bridge_sockets, ("run/worker-control.sock", "run/keys/worker-key.sock"),
                                        ("WorkerControl", "WorkerKey")):
        units[filename] = _socket(root / relative, bridge_group, bridge_service, name, options=(("Backlog", 4096),))
    credentials = [(Path(relative).name, root / relative) for relative in sorted(sources.inputs)]
    units[bridge_service] = _service(root, bridge_user, interpreter, "runtime/linux/bridge_entry.py", (),
                                     sockets=bridge_sockets, credentials=credentials,
                                     unix_only=not sources.destinations)
    if bridge_group != bridge_user:
        units[bridge_service] += "\n" + _unit("Service", [("SupplementaryGroups", bridge_group)])
    dependencies = {}
    for name, hooks in section_hooks(sections or {}):
        if hooks.units:
            extra, wants = hooks.units(sections[name], root, label, accounts, interpreter)
            if units.keys() & extra.keys() or wants.keys() - accounts.keys():
                raise ValueError("invalid section units")
            units.update(extra)
            for lane, targets in wants.items():
                dependencies.setdefault(lane, []).extend(targets)
    for lane, account in sorted(accounts.items()):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane) or not re.fullmatch(ACCOUNT, account["user"]):
            raise ValueError("invalid lane unit")
        service = lane_service_name(label, lane)
        name = service.removesuffix(".service")
        public_socket = name + ".socket"
        units[public_socket] = _socket(root / "run" / (lane + ".sock"), socket_gid, service, "Requests")
        sockets = (public_socket,)
        ledger = root / SESSIONS / lane if has_ledger(lane, account) else None
        if "sessions" in account:
            sweep = sweep_unit_name(label, lane)
            sweep_socket = sweep + ".socket"
            sweep_service = sweep + ".service"
            sockets += (sweep_socket,)
            units[sweep_socket] = _socket(sweep_socket_path(root, lane), account["uid"], service, "Sweep")
            dependency = [("Requires", sweep_socket), ("After", sweep_socket)]
            units[sweep_service] = (_service(root, account["user"], interpreter, "runtime/linux/session_sweep.py",
                                             (str(root), lane), ledger=ledger, kind="oneshot")
                                    + "\n" + _unit("Unit", dependency))
            units[sweep + ".timer"] = (_unit("Unit", [("Description", "Portico session sweep"), *dependency])
                                       + "\n" + _unit("Timer", [("OnActiveSec", "60"), ("OnUnitActiveSec", "60"),
                                                                ("AccuracySec", "1s"), ("Unit", sweep_service)])
                                       + "\n" + _unit("Install", [("WantedBy", "timers.target")]))
        # Group= must remain the lane's private primary group; only the socket
        # access group is supplementary.
        data = _service(root, account["user"], interpreter, "runtime/linux/lane_entry.py", (lane,),
                        scratch=root / "jobs" / lane, socket_group=bridge_group, sockets=sockets, ledger=ledger)
        data += "\n" + _unit("Service", [("Slice", "system.slice"), ("Delegate", "no")])
        if path := shared_directory(lane):
            data += "\n" + _unit("Service", [("ReadOnlyPaths", path)])
        required = " ".join(bridge_sockets + (sockets if ledger is not None else ()))
        data += "\n" + _unit("Unit", [("Requires", required), ("After", required)])
        if lane in dependencies:
            targets = " ".join(dependencies[lane])
            data += "\n" + _unit("Unit", [("Wants", targets), ("After", targets)])
        units[service] = data
    return units
