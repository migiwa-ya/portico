"""Print Codex TOML for Portico's loopback Responses endpoint, without keys."""

import argparse
import json
import re

from portico.wire import TCP_HOST, TCP_PORT


DEFAULT_MODEL = "gpt-6.3-astra"


def configuration(port=TCP_PORT, model=DEFAULT_MODEL):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid gateway port")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
        raise ValueError("invalid public seat ID")
    return (f"model = {json.dumps(model)}\nmodel_provider = \"portico\"\n\n"
            "[model_providers.portico]\nname = \"Portico\"\n"
            f"base_url = \"http://{TCP_HOST}:{port}/v1\"\n"
            "env_key = \"PORTICO_LOCAL_TOKEN\"\nwire_api = \"responses\"\n"
            "requires_openai_auth = false\nrequest_max_retries = 0\nstream_max_retries = 0\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=TCP_PORT)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()
    try:
        print(configuration(args.port, args.model), end="")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
