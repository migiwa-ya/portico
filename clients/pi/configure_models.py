"""Print the Portico Pi configuration for all enabled seats on one loopback gateway."""

import argparse
import json
from pathlib import Path

from lanes.registration import source_snapshot
from portico.wire import TCP_HOST, TCP_PORT


THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _model_config(model, metadata):
    config = dict(metadata, id=model.id, reasoning=bool(model.efforts),
                  input=["text", "image"] if model.public_mime else ["text"],
                  maxTokens=model.public_max_tokens_limit or model.public_max_tokens)
    price = model.pricing_usd_per_million_tokens
    if price is not None:
        config.setdefault("cost", {"input": price.input, "output": price.output,
                                   "cacheRead": price.cache_read, "cacheWrite": price.cache_write})
    config.pop("thinkingLevelMap", None)
    if model.efforts:
        levels = {level: level if level in model.efforts else None for level in THINKING_LEVELS}
        if "none" in model.efforts:
            levels["off"] = "none"
        elif "off" in model.efforts:
            levels["off"] = "off"
        config["thinkingLevelMap"] = levels
        config["compat"] = dict(config.get("compat", {}), supportsReasoningEffort=True)
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int)
    args = parser.parse_args()

    port = TCP_PORT if args.port is None else args.port
    if not 1 <= port <= 65535:
        parser.error("invalid broker port")
    config = json.loads(Path(__file__).with_name("models.json").read_text())
    provider = config["providers"]["portico"]
    provider["baseUrl"] = f"http://{TCP_HOST}:{port}/v1"
    client_metadata = {model["id"]: model for model in provider["models"]}
    provider["models"] = [
        _model_config(model, client_metadata.get(model.id, {}))
        for model in source_snapshot().catalog.models if model.state == "enabled"
    ]
    print(json.dumps(config, indent=2))


if __name__ == "__main__":
    main()
