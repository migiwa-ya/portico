"""Build and verify the exact Linux payload approved by review.json SHA-256."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

import adapters
from lanes.registration import configured_snapshot, source_snapshot
from setup.common.lane_deployment import validate_seat_ids
from setup.common.settings import CALLER_FIELDS
from lanes.presets import current, command, deployment, using
from setup.common import presets
from lanes.hooks import activation_order, required_files, section_accounts, section_hooks, section_names
from setup.common import verification_failure
from setup.common.verify_review import MANIFEST, describe, digest, inspect, package_files as _packages, read_review, verify_sources
from . import admin, sections
from runtime.linux.identity import validate_python
from .lane_deployment import CALLER_GROUP_FIELDS, caller_settings, render, validate_sources
from .session_deployment import retained_directories, verify_directories
from runtime.linux.sockets import socket_metadata, sweep_socket_path
from .systemd import (ACCOUNT, flush_units, nftables_check_units, sweep_unit_name,
                      systemd_paths, unit_names)

SOURCE = Path(__file__).resolve().parents[2]
LINUX_FILES = {
    "__init__.py", "admin.py", "build.py", "install.py", "lane_deployment.py", "nftables.py",
    "postinstall_check.py", "sections.py", "session_deployment.py", "systemd.py", "uninstall.py",
    "verify_review.py",
}
RUNTIME_LINUX_FILES = {
    "__init__.py", "activation.py", "artifacts.py", "bridge.py", "bridge_entry.py", "cli_entry.py",
    "diagnostics.py", "egress_dns.py", "gateway.py", "gateway_agent.py", "identity.py",
    "lane_daemon.py", "lane_entry.py", "lane_gateway.py", "session_sweep.py", "sockets.py",
    "worker_process.py", "worker_sandbox.py",
}
COMMON_FILES = {
    "__init__.py", "admin.py", "entries.py", "lane_deployment.py",
    "postinstall_check.py", "presets.py", "settings.py", "shapes.py", "uninstall.py",
    "verification_failure.py", "verify_review.py",
}
RUNTIME_COMMON_FILES = {
    "__init__.py", "bridge_control.py", "cli_entry.py", "deployment_shapes.py",
    "inference_worker.py", "isolated.py",
    "lane_daemon.py", "lane_gateway.py", "limits.py", "paths.py", "sessions/__init__.py",
    "sessions/service.py", "sessions/store.py", "sessions/sweep.py", "worker_auth.py",
    "worker_process.py", "worker_supervisor.py",
}


def package_files(source=SOURCE, *, settings=None):
    options = current().options if settings is None else settings.get("presets")
    with using(options):
        yield from _selected_packages(source, settings)


def _selected_packages(source, settings):
    extra = {"adapters/__init__.py", "adapters/credentials.py", "adapters/enabled.py"}
    if settings is not None:
        for adapter in adapters.selected(settings):
            extra.update(f"adapters/{adapters.ENABLED[adapter.kind]}/{name}" for name in adapter.modules)
    for name in sorted(extra):
        path = source / name
        if not path.is_file() or any(part.is_symlink() for part in (path, path.parent, source / "adapters", source)):
            raise ValueError("missing or unsafe adapter payload")
        yield Path(name), path
    allowed = {f"setup/linux/{name}" for name in LINUX_FILES} | {f"setup/common/{name}" for name in COMMON_FILES}
    allowed.update(f"runtime/linux/{name}" for name in RUNTIME_LINUX_FILES)
    allowed.update(f"runtime/common/{name}" for name in RUNTIME_COMMON_FILES)
    allowed.add("runtime/__init__.py")
    for _, hooks in sections.registered():
        if hooks.payload:
            allowed.update(hooks.payload())
    required = presets.payload("linux") | allowed | set(required_files())
    yield from _packages(source, packages=("portico", "lanes", "setup", "runtime", "presets"),
                         setup_files=required, required_files=required)


def table_name(settings):
    return settings["label"].replace("-", "_")


def reviewed_directories(manifest):
    with using(manifest["settings"].get("presets")):
        directories = retained_directories(manifest["settings"])
    if manifest.get("directories", {}) != directories:
        raise ValueError("unexpected session directory list")
    return directories


@deployment
def validate(settings):
    presets.validate(settings, "linux")
    keys = {"presets", "root", "label", "accounts", "bridge_user", "bridge_uid",
            "bridge_group", "bridge_gid", "python", "limits", "resolvers"}
    if not keys <= settings.keys():
        raise ValueError("invalid Linux settings fields or label")
    callers, socket_gid = caller_settings(settings)
    for adapter in adapters.selected(settings):
        keys.update(adapter.fields)
    if (settings.keys() - CALLER_FIELDS - CALLER_GROUP_FIELDS - {"lane_addresses", "nftables_flush_units"}
            - section_names() != keys
            or not re.fullmatch(r"portico-[a-z0-9][a-z0-9-]{0,22}", settings["label"])):
        raise ValueError("invalid Linux settings fields or label")
    flush_units(settings.get("nftables_flush_units", []))
    admin.validate_destination(settings)
    validate_python(settings["python"])
    validate_sources(settings)
    projected = sections.finalize(settings, callers, socket_gid)
    admin.check_group_names(settings)
    dedicated = [settings["bridge_uid"], *(row["uid"] for row in settings["accounts"].values())]
    ids = [*dedicated, *(row[key] for row in callers.values() for key in ("uid", "gid"))]
    names = [settings["bridge_user"], *(row["user"] for row in settings["accounts"].values())]
    ids.extend(row["uid"] for row in section_accounts(projected))
    if (not re.fullmatch(ACCOUNT, settings["bridge_group"]) or settings["bridge_group"] in names
            or type(settings["bridge_gid"]) is not int or not 0 < settings["bridge_gid"] < 2**32 - 1
            or settings["bridge_gid"] in ids
            or any(row["gid"] in dedicated for row in callers.values())):
        raise ValueError("connection group must have a distinct identity")


@deployment
def approved_files(settings):
    validate(settings)
    snapshot = source_snapshot()
    presets.check_accounts(settings, snapshot)
    validate_seat_ids(settings["accounts"], snapshot)
    configured = configured_snapshot(snapshot, settings["accounts"])
    enabled_lanes = sorted({seat.preset.id for seat in configured.enabled.values()})
    table = table_name(settings)
    files, _ = render(**settings, snapshot=snapshot, nft_table=table)
    files["enabled-lanes.json"] = 0o444, (json.dumps(enabled_lanes) + "\n").encode()
    nft_unit = settings["label"] + "-nftables.service"
    # The label and its derived table name are restricted by validate().
    table_query = f"{admin.NFT} -t list table inet {table} >/dev/null 2>&1"
    dependency = f"\n[Unit]\nRequires={nft_unit}\nAfter={nft_unit}\nBindsTo={nft_unit}\n"
    for unit in unit_names(systemd_paths(files)):
        name = "systemd/" + unit
        mode, data = files[name]
        data += dependency.encode()
        if unit.endswith(".service"):
            # nft needs CAP_NET_ADMIN and AF_NETLINK. Only this command
            # runs outside the service's UID and sandbox restrictions.
            data += (f"\n[Service]\nExecStartPre=+/bin/sh -c '{table_query} || "
                     "{ echo portico_nft_table_missing; exit 1; }'\n").encode()
        files[name] = mode, data
    data = ("[Unit]\nDescription=Portico private nftables table\nDefaultDependencies=no\n"
            "After=local-fs.target\nBefore=sockets.target shutdown.target\nConflicts=shutdown.target\n\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            f"ExecStart={admin.NFT} -f {settings['root']}/portico.nft\n"
            f"ExecStop=-{admin.NFT} delete table inet {table}\n"
            "\n[Install]\nWantedBy=multi-user.target\n")
    files["systemd/" + nft_unit] = 0o644, data.encode()
    # Bring cleanup before the nft unit without its implicit After=basic.target.
    data = f"[Unit]\nDefaultDependencies=no\nAfter=local-fs.target\nBefore={nft_unit}\n"
    for unit in settings.get("nftables_flush_units", []):
        order = f"systemd/{unit}.d/{settings['label']}-nftables-order.conf"
        files[order] = 0o644, data.encode("ascii")
    check_service, check_timer = nftables_check_units(settings["label"])
    data = ("[Unit]\nDescription=Portico nftables table check\n\n"
            "[Service]\nType=oneshot\nStandardOutput=journal\n"
            f"ExecStart=/bin/sh -c 'if {table_query}; then exit 0; fi; "
            f"echo portico_nft_table_missing; exec {admin.SYSTEMCTL} stop {nft_unit}'\n")
    files["systemd/" + check_service] = 0o644, data.encode()
    data = ("[Unit]\nDescription=Check the Portico nftables table periodically\n"
            f"After={nft_unit}\nPartOf={nft_unit}\n\n"
            "[Timer]\nOnBootSec=20s\nOnUnitActiveSec=30s\nAccuracySec=1s\n"
            f"Unit={check_service}\n\n[Install]\nWantedBy=timers.target\n")
    files["systemd/" + check_timer] = 0o644, data.encode()
    files.update(presets.generated("python/"))
    selected = {adapter.kind: adapters.ENABLED[adapter.kind] for adapter in adapters.selected(settings)}
    files["python/adapters/selected.json"] = 0o444, (json.dumps(selected, sort_keys=True) + "\n").encode()
    return files


@deployment
def build(settings, archive, approved_archive, output):
    settings = json.loads(json.dumps(settings))
    validate(settings)
    if output.exists():
        raise ValueError("stage already exists")
    native = adapters.deployment(settings).native
    if not native and (archive is not None or approved_archive is not None):
        raise ValueError("unexpected native archive")
    artifacts = native.build(settings, archive, approved_archive) if native else {}
    files = approved_files(settings)
    files.update(artifacts)
    for relative, path in package_files(settings=settings):
        files["python/" + relative.as_posix()] = 0o444, path.read_bytes()
    manifest = dict(settings=settings, files=describe(files))
    directories = retained_directories(settings)
    if directories:
        manifest["directories"] = directories
    raw = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    output.mkdir(mode=0o700)
    for name, (mode, data) in {**files, MANIFEST: (0o400, raw)}.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    presets.report_omissions(settings)
    return digest(raw)


def bundle(stage, expected):
    raw = (stage / MANIFEST).read_bytes()
    manifest = read_review(raw, expected)
    with using(manifest["settings"].get("presets")):
        return _stage(stage, manifest)


def _stage(stage, manifest):
    settings = manifest["settings"]
    generated = approved_files(settings)
    reviewed_directories(manifest)
    plan = adapters.deployment(settings)
    sources = {"python/" + relative.as_posix(): path for relative, path in package_files(settings=settings)}
    required = set(generated) | (plan.native.FILES if plan.native else set()) | sources.keys()
    if set(manifest["files"]) != required:
        raise ValueError("unexpected deployment file list")
    # Check ancestors too; common.inspect deliberately only checks the leaf.
    for name in required:
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
            raise ValueError("invalid manifest path")
        for parent in (stage / name).parents:
            if parent == stage.parent:
                break
            if parent.is_symlink() or not parent.is_dir():
                raise ValueError("symlink or non-directory in bundle")
    files = {name: inspect(stage / name, row) for name, row in manifest["files"].items()}
    actual = {path.relative_to(stage).as_posix() for path in stage.rglob("*")
              if path.is_symlink() or not path.is_dir()}
    if actual != required | {MANIFEST}:
        raise ValueError("unreviewed stage files")
    verify_sources(files, sources)
    if any(files[name] != pair for name, pair in generated.items()):
        raise ValueError("generated configuration differs from reviewed settings")
    if plan.native:
        plan.native.inspect_stage(stage, settings, files)
    return manifest, files


def installed(root, expected, *, live=True):
    admin.protected(root / MANIFEST)
    manifest = read_review((root / MANIFEST).read_bytes(), expected)
    with using(manifest["settings"].get("presets")):
        return _installed(root, manifest, live)


def _installed(root, manifest, live):
    settings = manifest["settings"]
    validate(settings)
    if root != Path(settings["root"]):
        raise ValueError("manifest belongs to another deployment")
    verify_directories(root, reviewed_directories(manifest))
    for path, mode in ((root, 0o755), (root / MANIFEST, 0o400)):
        info = path.stat()
        if info.st_gid != 0 or stat.S_IMODE(info.st_mode) != mode:
            raise ValueError("deployment root or review metadata mismatch")
    # Re-render to reject incomplete/forged file lists even after installation.
    generated = approved_files(settings)
    plan = adapters.deployment(settings)
    required = set(generated) | (plan.native.FILES if plan.native else set()) | {
        "python/" + relative.as_posix() for relative, _ in package_files(settings=settings)}
    if set(manifest["files"]) != required:
        raise ValueError("unexpected installed manifest file list")
    checks = [hooks.check_file for _, hooks in sections.registered(settings) if hooks.check_file]
    for name, row in manifest["files"].items():
        target = root / name
        admin.protected(target)
        pair = inspect(target, row)
        gid = admin.file_gid(settings, name, plan.configs)
        for check in checks:
            check(target, name)
        if target.stat().st_gid != gid or (name in generated and pair != generated[name]):
            raise ValueError("installed file group or content mismatch")
        if name.startswith("systemd/"):
            registered = admin.UNITS / name.removeprefix("systemd/")
            admin.protected(registered)
            if inspect(registered, row) != pair or registered.stat().st_gid != 0:
                raise ValueError("unit registration mismatch")
    admin.verify_runtime(settings)
    admin.verify_tools(settings)
    if plan.native:
        plan.native.installed(settings)
    admin.verify_accounts(settings)
    admin.prepare_shared_directories(settings)
    for lane, account in admin.scratch_accounts(settings).items():
        info = (root / "jobs" / lane).lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != account["uid"]
                or info.st_gid != account["uid"] or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("scratch identity mismatch")
    for relative, mode, gid in (("run", 0o755, 0), ("jobs", 0o711, 0), ("secrets", 0o700, 0),
                                ("run/keys", 0o710, settings["bridge_gid"])):
        path = root / relative
        admin.protected(path, directory=True)
        if stat.S_IMODE(path.stat().st_mode) != mode or path.stat().st_gid != gid:
            raise ValueError("protected directory mode or group mismatch")
    for relative in plan.inputs:
        path = root / relative
        admin.protected(path)
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_gid != 0):
            raise ValueError("bootstrap metadata mismatch")
    if live:
        verify_live(root, manifest)
    return manifest


class UnitStateError(ValueError):
    """One line per unit with failed systemctl checks."""


def _unit_failures(unit, checks):
    failures = []
    for check in checks:
        try:
            # Preserve systemctl's exit-status semantics, including is-enabled.
            admin.run(admin.SYSTEMCTL, "is-" + check, unit)
        except subprocess.CalledProcessError as error:
            # Only report known states, never arbitrary command diagnostics.
            state = (error.stdout or "").strip()
            if state not in ("inactive", "failed", "activating", "deactivating", "maintenance", "refreshing",
                             "reloading", "disabled", "masked", "masked-runtime", "linked", "linked-runtime",
                             "static", "indirect", "generated", "transient", "alias", "not-found", "bad"):
                state = "unknown"
            failures.append(f"{check}={state}")
    return failures


def verify_live(root, manifest):
    settings = manifest["settings"]
    enabled = json.loads((root / "enabled-lanes.json").read_bytes())
    active_services = {settings["label"] + "-bridge.service"} | {
        settings["label"] + "-lane-" + lane + ".service" for lane in enabled}
    active_services.update(service for _, service in activation_order(settings))

    boot = sections.boot_services(settings)
    firewall = {settings["label"] + "-nftables.service", nftables_check_units(settings["label"])[0]}

    def query(unit, property):
        return admin.run(admin.SYSTEMCTL, "show", f"--property={property}", "--value", unit).strip()

    mismatches = []
    for unit in unit_names(systemd_paths(manifest["files"])):
        fragment = query(unit, "FragmentPath")
        if fragment != str(admin.UNITS / unit):
            raise ValueError("unexpected loaded systemd unit")
        dropins = query(unit, "DropInPaths")
        if dropins:
            raise ValueError("unreviewed systemd drop-in")
        if unit.endswith(".service") and unit not in firewall:
            hidden = query(unit, "InaccessiblePaths").split()
            if not {"/run/WSL", "-/run/WSL"}.intersection(hidden):
                mismatches.append(f"unit mismatch: {unit} InaccessiblePaths")
        if unit in boot or unit.endswith((".socket", ".timer", "-nftables.service")):
            checks = ("active", "enabled")
        elif unit in active_services:
            checks = ("active",)
        else:
            continue
        failures = _unit_failures(unit, checks)
        if failures:
            mismatches.append(f"unit mismatch: {unit} {' '.join(failures)}")
    if mismatches:
        raise UnitStateError("\n".join(mismatches))
    # Also require a real table response; no global ruleset is modified.
    current = json.loads(admin.run(admin.NFT, "-j", "list", "table", "inet", table_name(settings)))
    expected_rules = root / "portico.nft"
    # Numeric output keeps UID names and well-known port names out of comparison.
    text = admin.run(admin.NFT, "--numeric", "--numeric-priority", "list", "table", "inet", table_name(settings))
    if not current.get("nftables") or canonical_nft(text) != canonical_nft(expected_rules.read_text()):
        raise ValueError("installed nft table mismatch")
    for _, hooks in sections.registered(settings):
        if hooks.verify_workers:
            hooks.verify_workers(root, settings, query)
    _, socket_gid = caller_settings(settings)
    for lane, account in settings["accounts"].items():
        socket_metadata(root / "run" / (lane + ".sock"), socket_gid)
        if "sessions" in account:
            path = sweep_socket_path(root, lane)
            socket_metadata(path, account["uid"])
            if query(sweep_unit_name(settings["label"], lane) + ".socket", "Listen") != f"{path} (Stream)":
                raise ValueError("sweep listener mismatch")
    for relative in ("run/worker-control.sock", "run/keys/worker-key.sock"):
        socket_metadata(root / relative, settings["bridge_gid"])
    for name, hooks in section_hooks(settings):
        if hooks.verify:
            hooks.verify(settings[name], root, settings["label"], settings["accounts"], query)


def canonical_nft(text):
    # nft reprints singleton sets without braces and whitespace differently.
    text = re.sub(r"\{\s*([0-9a-fA-F:.]+)\s*\}", r"\1", text)
    # --numeric prints kernel enum values and conntrack flags.
    text = re.sub(r"\bfib daddr type local\b", "fib daddr type 2", text)
    text = re.sub(r"\bct direction reply\b", "ct direction 1", text)
    text = re.sub(r"\bct state (?:established|0x0*2)\b", "ct state 2", text)
    return re.sub(r"\s+", "", text)


def _verification_reason(error, action):
    if action == "installed" and isinstance(error, UnitStateError):
        return str(error)
    commands = {admin.NFT: "nft table query failed", admin.SYSTEMCTL: "systemd unit query failed"}
    return verification_failure.reason(error, commands, lambda reason: _allowed_reason(reason, action))


def _allowed_reason(reason, action):
    if any(reason in hooks.reasons for _, hooks in section_hooks()):
        return reason
    if action == "bundle" and reason in {
        "unexpected deployment file list", "invalid manifest path", "symlink or non-directory in bundle",
        "packaged source differs from trusted copy", "unreviewed stage files", "generated configuration differs from reviewed settings",
        "native build inspection mismatch", "native library must be inside reviewed deployment",
        "expected native x86_64 ELF", "unapproved ELF library search path", "native library must be a shared object",
    }:
        return reason
    if reason in {
        "invalid protected filesystem path", "unprotected installation path", "expected protected directory",
        "manifest SHA-256 mismatch", "manifest belongs to another deployment", "unexpected session directory list",
        "invalid Linux settings fields or label", "connection group must have a distinct identity",
        "caller_group and caller_group_gid required", "caller group must have a distinct identity",
        "caller group identity mismatch", "unexpected caller group members", "caller primary GID mismatch",
        "caller account missing", "unmarked caller belongs to privileged group", "invalid caller privileged flag",
        "retained state has no matching session settings", "invalid session directory metadata",
        "unexpected session directory ACL", "unexpected retained state directory contents",
        "retained state has an unconfigured session lane",
        "session state must be on the local deployment filesystem without submounts",
        "deployment root or review metadata mismatch", "symlink in protected source payload",
        "missing required source payload", "unexpected installed manifest file list",
        "unexpected file type or mode", "SHA-256 mismatch", "installed file group or content mismatch",
        "unit registration mismatch", "scratch identity mismatch", "protected directory mode or group mismatch",
        "bootstrap metadata mismatch", "Python approval mismatch", "Python runtime identity mismatch",
        "Python prefix mismatch", "Python imports outside dedicated prefix", "native library SHA-256 mismatch",
        "unresolved native dependency", "unprotected library path", "missing shared library exports",
        "connection group identity mismatch", "unexpected bridge group members", "dedicated account mismatch",
        "unexpected supplementary groups", "caller belongs to bridge connection group",
        "unexpected loaded systemd unit", "unreviewed systemd drop-in", "installed nft table mismatch",
        "unexpected activated socket metadata", "sweep listener mismatch", "proxy listener mismatch",
        "invalid proxy account name", "proxy service identity mismatch",
    }:
        return reason
    return verification_failure.INVALID_DATA


@command
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("bundle", "installed"):
        child = sub.add_parser(action)
        child.add_argument("path", type=Path)
        child.add_argument("sha256")
    args = parser.parse_args()
    if args.action == "bundle":
        verify = bundle
    else:
        admin.root_required()
        verify = installed
    try:
        verify(args.path, args.sha256)
    except verification_failure.VERIFICATION_ERRORS as error:
        parser.exit(1, _verification_reason(error, args.action) + "\n")
    print("approved deployment verified")


if __name__ == "__main__":
    main()
