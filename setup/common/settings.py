"""Platform-neutral account and binding settings templates."""

from copy import deepcopy
import re

from lanes.hooks import deploy_hooks
from portico.callers import valid_caller_sessions
from runtime.common.limits import DEFAULT_SUBSCRIPTION_CONCURRENCY
from lanes.passthrough import FORMATS


def linux_user(lane):
    return "portico_" + lane.replace("-", "_")


CALLER_FIELDS = {"caller_uid", "caller_gid", "callers"}
_UNSET = object()


def credential_item(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value.lower()):
        raise ValueError("invalid caller credential item")
    return value.lower()


def deployment_callers(extra_fields=frozenset(), name_pattern=r"[a-z][a-z0-9-]{0,31}", /, *,
                       check_item=credential_item, callers=_UNSET, caller_uid=_UNSET, caller_gid=_UNSET):
    """Normalize the caller fields before rendering either platform."""
    if callers is _UNSET:
        callers = {"default": {"uid": caller_uid, "gid": caller_gid}}
    elif caller_uid is not _UNSET or caller_gid is not _UNSET:
        raise ValueError("cannot combine callers with legacy caller fields")
    if type(callers) is not dict or not callers:
        raise ValueError("expected nonempty callers")
    for name, row in callers.items():
        if (type(name) is not str or not re.fullmatch(name_pattern, name)
                or type(row) is not dict
                or row.keys() - extra_fields - {"seats", "parameters", "sessions", "privileged", "credentials"} != {"uid", "gid"}
                or any(type(row[key]) is not int or not 0 < row[key] < 2**32 - 1 for key in ("uid", "gid"))):
            raise ValueError("invalid caller identity")
        if type(row.get("privileged", False)) is not bool:
            raise ValueError("invalid caller privileged flag")
        if type(row.get("parameters", {})) is not dict:
            raise ValueError("invalid caller parameters")
        if "credentials" in row:
            credentials = row["credentials"]
            if type(credentials) is not dict or not credentials:
                raise ValueError("invalid caller credentials")
            for lane, entry in credentials.items():
                if type(lane) is not str or type(entry) is not dict or entry.keys() != {"item"}:
                    raise ValueError("invalid caller credential")
                check_item(entry["item"])
        if "sessions" in row and not valid_caller_sessions(row["sessions"]):
            raise ValueError("invalid caller sessions")
    if len({row["uid"] for row in callers.values()}) != len(callers):
        raise ValueError("duplicate caller UID")
    return {name: {"privileged": False, **row} for name, row in callers.items()}


def settings_callers(settings, *, check_item=credential_item):
    return deployment_callers(check_item=check_item, **{key: settings[key] for key in CALLER_FIELDS & settings.keys()})


def primary_caller(callers):
    # Keep a single socket group and gateway until per-user deployment is available.
    # JSON object order can change when review manifests are serialized.
    return min(callers.values(), key=lambda row: row["uid"])


def bootstrap_paths(accounts):
    return sorted({row["binding"]["bootstrap"] for row in accounts.values()})


def template_accounts(snapshot, *, identity, template_ref, enabled_only=False, pending_shapes=("chat", "op")):
    presets = {seat.preset.id: seat.preset for seat in snapshot.enabled.values()}
    presets = dict(sorted(presets.items()))
    if not enabled_only:
        opt_in = {lane for lane, hooks in deploy_hooks() if hooks.linux_template or hooks.mac_template or hooks.account_template}
        for seat in snapshot.seats.values():
            # Session lanes need explicit deployment and per-seat scope IDs.
            if (seat.state == "pending-verification" and seat.preset.id not in opt_in
                    and getattr(seat.preset, "sessions", None) is None
                    and seat.shape in pending_shapes):
                presets.setdefault(seat.preset.id, seat.preset)
    accounts = {}
    for index, (lane, preset) in enumerate(presets.items()):
        uid, user = identity(lane, index)
        account = {
            "uid": uid, "user": user,
            "binding": template_ref(lane, index),
        }
        if preset.shape == "passthrough":
            account["concurrency"] = DEFAULT_SUBSCRIPTION_CONCURRENCY
        binding = snapshot.bindings[preset.binding]
        auth_kind = getattr(binding, "auth_kind", None)
        if getattr(binding, "token_auth", False) or auth_kind in FORMATS:
            account["credential_format"] = auth_kind
        else:
            account["prefix"] = "REPLACE"
        if getattr(binding, "additional_header", None):
            account["credential_headers"] = {binding.additional_header: "REPLACE"}
        if getattr(preset, "parameters_template", None) is not None:
            account["seats"] = {
                seat.id: {"state": seat.state, "parameters": deepcopy(preset.parameters_template)}
                for seat in snapshot.seats.values() if seat.preset is preset
                and (seat.state != "disabled" or getattr(preset, "sessions", None) is not None)
            }
        accounts[lane] = account
    return accounts


def extra_accounts(accounts, snapshot, extra_lanes, *, identity, template_ref, platform):
    pending = set(extra_lanes)
    for lane, hooks in deploy_hooks():
        if lane in pending and hooks.account_template and (platform == "linux" or not hooks.linux_only):
            uid, user = identity(lane, len(accounts))
            accounts[lane] = hooks.account_template(snapshot, lane, uid, user, template_ref(lane, None))
            pending.remove(lane)
    if pending:
        raise ValueError("unknown template lane")
