"""Print an opencode provider configuration for the Portico loopback gateway."""

import argparse
import json

from lanes.registration import source_snapshot
from portico.wire import TCP_HOST, TCP_PORT


# The seat's context window is recorded in the Pi client configuration.
CONTEXT_WINDOWS = {"gemini-3.8-flash": 1048576}


def configuration(catalog, port):
    models = {}
    for seat in catalog.models:
        # Offer regular seats only.
        if seat.state != "enabled" or seat.selection != "regular":
            continue
        entry = {"name": seat.id, "attachment": bool(seat.public_mime), "tool_call": seat.public_tools}
        # opencode's limit needs both context and output; omit it when the context window is unknown.
        if seat.id in CONTEXT_WINDOWS:
            entry["limit"] = {"context": CONTEXT_WINDOWS[seat.id],
                              "output": seat.public_max_tokens_limit or seat.public_max_tokens}
        models[seat.id] = entry

    return {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "portico": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Portico",
                "options": {
                    "baseURL": f"http://{TCP_HOST}:{port}/v1",
                    "apiKey": "{env:PORTICO_LOCAL_TOKEN}",
                },
                "models": models,
            },
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=TCP_PORT)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid broker port")
    print(json.dumps(configuration(source_snapshot().catalog, args.port), indent=2))


if __name__ == "__main__":
    main()
