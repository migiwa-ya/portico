def plan_gemini(payload):
    if (not isinstance(payload, dict) or set(payload) != {"messages", "max_tokens"}
            or not isinstance(payload["messages"], list)
            or type(payload["max_tokens"]) is not int or payload["max_tokens"] < 1):
        raise ValueError("invalid Gemini fixture body")
    messages = []
    instructions = []
    for item in payload["messages"]:
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            raise ValueError("invalid Gemini message")
        content = item["content"]
        parts = [{"text": content}] if isinstance(content, str) else content
        if not isinstance(parts, list) or not parts:
            raise ValueError("invalid Gemini parts")
        for part in parts:
            if isinstance(part, dict) and set(part) == {"text"} and isinstance(part["text"], str):
                continue
            inline = part.get("inline_data") if isinstance(part, dict) and set(part) == {"inline_data"} else None
            if (item["role"] != "user" or not isinstance(inline, dict) or set(inline) != {"mime_type", "data"}
                    or inline["mime_type"] not in ("image/jpeg", "image/png", "video/mp4", "audio/wav", "audio/mpeg") or not isinstance(inline["data"], str)):
                raise ValueError("invalid Gemini inline data")
        role = item["role"]
        if role == "system" and not messages:
            instructions.extend(parts)
        elif role in ("user", "assistant"):
            messages.append({"role": "model" if role == "assistant" else "user", "parts": parts})
        else:
            raise ValueError("unsupported Gemini role")
    if not messages:
        raise ValueError("missing Gemini dialogue")
    body = {"contents": messages, "generationConfig": {"maxOutputTokens": payload["max_tokens"]}}
    if instructions:
        body["systemInstruction"] = {"parts": instructions}
    return body
