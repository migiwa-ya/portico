"""Linux job log transport selection."""

from lanes.hooks import RuntimeHooks


def transport_options(config):
    return {"github_log_proxy": config.get("github_log_proxy", False)}


HOOKS = RuntimeHooks(transport_options=transport_options)
