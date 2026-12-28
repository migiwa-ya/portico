def _chat_message(message):
    if not isinstance(message, dict) or set(message) != {"role", "content", "calls", "call_id"}:
        raise ValueError("invalid Chat Completions chat message")
    content = message["content"]
    if isinstance(content, list):
        content = [
            {"type": "text", "text": part["text"]} if set(part) == {"text"} else
            {"type": "image_url", "image_url": {"url": f"data:{part['mime']};base64,{part['data']}"}}
            for part in content
        ]
    wire = {"role": message["role"], "content": content}
    if message["calls"]:
        wire["tool_calls"] = [
            {"id": item["id"], "type": "function",
             "function": {"name": item["name"], "arguments": item["arguments"]}}
            for item in message["calls"]
        ]
    if message["call_id"] is not None:
        wire["tool_call_id"] = message["call_id"]
    return wire


def plan_chat_completions(payload):
    if (not isinstance(payload, dict) or set(payload) != {
            "model", "messages", "max_tokens", "effort", "budget", "stream", "tools", "choice", "output_field",
        } or not isinstance(payload["model"], str) or not isinstance(payload["messages"], list)
        or type(payload["max_tokens"]) is not int or payload["max_tokens"] < 1
        or payload["output_field"] not in ("max_tokens", "max_completion_tokens")
        or type(payload["stream"]) is not bool):
        raise ValueError("invalid Chat Completions planning input")
    body = {"model": payload["model"], "messages": [_chat_message(item) for item in payload["messages"]],
            payload["output_field"]: payload["max_tokens"]}
    if payload["effort"] is not None:
        body["reasoning_effort"] = payload["effort"]
    if payload["budget"] is not None:
        body["thinking_budget"] = payload["budget"]
    if payload["stream"]:
        body["stream"] = True
    if payload["tools"] is not None:
        body["tools"] = payload["tools"]
        if payload["choice"] is not None:
            body["tool_choice"] = payload["choice"]
    return body


def plan_responses(payload):
    if not isinstance(payload, dict) or set(payload) != {
        "model", "messages", "max_tokens", "effort", "tools", "choice", "output_field",
    }:
        raise ValueError("invalid Responses planning input")
    items = []
    dialogue = False
    for message in payload["messages"]:
        role, content = message["role"], message["content"]
        if role == "system":
            if dialogue:
                raise ValueError("system message after dialogue")
            role = "developer"
        else:
            dialogue = True
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": message["call_id"], "output": content})
            continue
        if content is not None:
            kind = "output_text" if role == "assistant" else "input_text"
            texts = [content] if isinstance(content, str) else [part["text"] for part in content]
            items.append({"type": "message", "role": role, "content": [
                {"type": kind, "text": text} for text in texts
            ]})
        for call in message["calls"]:
            items.append({"type": "function_call", "call_id": call["id"], "name": call["name"],
                          "arguments": call["arguments"]})
    if not dialogue:
        raise ValueError("missing Responses dialogue")
    body = {"model": payload["model"], "input": items, "max_output_tokens": payload["max_tokens"], "store": False}
    if payload["effort"] is not None:
        body["reasoning"] = {"effort": payload["effort"]}
    if payload["tools"]:
        body["tools"] = [
            {"type": "function", **{key: value for key, value in item["function"].items()
                                    if key in ("name", "description", "parameters")}}
            for item in payload["tools"]
        ]
    choice = payload["choice"]
    if isinstance(choice, dict):
        body["tool_choice"] = {"type": "function", "name": choice["function"]["name"]}
    elif choice in ("auto", "none"):
        body["tool_choice"] = choice
    elif choice is not None:
        raise ValueError("unsupported Responses tool choice")
    return body


def plan_request(payload):
    if isinstance(payload, dict) and payload.get("output_field") == "max_output_tokens":
        return plan_responses(payload)
    return plan_chat_completions(payload)
