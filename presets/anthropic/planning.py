"""Pure Messages request planning, also loaded into the isolated planner."""


def plan_claude(payload):
    system = []
    messages = []
    tool_results = None
    for item in payload["messages"]:
        role, parts = item["role"], item["content"]
        if not parts:
            raise ValueError("empty Messages content")
        if role == "system":
            if messages:
                raise ValueError("system message after dialogue")
            system.append("".join(part["text"] for part in parts))
        elif role == "tool":
            if tool_results is None:
                tool_results = []
                messages.append({"role": "user", "content": tool_results})
            tool_results.extend(parts)
        else:
            tool_results = None
            messages.append({"role": role, "content": parts})
    if not messages:
        raise ValueError("missing Messages dialogue")
    body = {"model": payload["model"], "max_tokens": payload["max_tokens"], "messages": messages,
            "cache_control": {"type": "ephemeral"}}
    if system:
        body["system"] = [{"type": "text", "text": "\n".join(system), "cache_control": {"type": "ephemeral"}}]
    if payload["tools"]:
        body["tools"] = payload["tools"]
    choice = payload["tool_choice"]
    if choice is not None:
        if choice not in ("auto", "none"):
            raise ValueError("unsupported Messages tool choice")
        body["tool_choice"] = {"type": choice}
    if payload["effort"] is not None:
        body["output_config"] = {"effort": payload["effort"]}
    if payload["thinking"]:
        body["thinking"] = {"type": "adaptive"}
    if payload["fallbacks"] is not None:
        body["fallbacks"] = payload["fallbacks"]
    return body
