"""Mock OpenAI-compatible upstream for local runs and tests (no real router needed).

Endpoints:
  GET  /v1/models
  POST /v1/chat/completions      chat completions, stream and non-stream, tool calls supported
  GET  /mock/calls               what the harness sent (bodies truncated)
  POST /mock/behavior            {"model": "m", "status": 500|429, "times": 1}
                                 or {"model": "m", "hang": true}
  POST /mock/reset
  GET  /mock/last                the last request body in full

Default behaviour: a request with `tools` gets ONE tool call per conversation (keyed by the
first user message), so the sandbox really executes `echo mock-bash-ran ...`; the next
request gets a final text. Model-name suffixes force failures: `*-500`, `*-429`, `*-hang`
(sleeps; for TTFB-timeout tests).

Run:  uv run python scripts/mock_upstream.py [--port 18790]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock-upstream")


def _now() -> float:
    return time.time()


class State:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.behavior: dict[str, dict[str, Any]] = {}
        self.seq = 0
        self.last_body: dict[str, Any] = {}
        self.tool_issued: set[str] = (
            set()
        )  # first-user-message snippets that already got a tool call


STATE = State()


def _tool_command(request: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Return (tool_name, arguments) for the first tool in the request, asking it to run `echo`."""
    tools = request.get("tools") or []
    if not tools:
        return None
    tool = tools[0].get("function") or {}
    name = tool.get("name") or "bash"
    props = (tool.get("parameters") or {}).get("properties") or {}
    required = (tool.get("parameters") or {}).get("required") or []
    args: dict[str, Any] = {}
    # Pick the string property that looks like the command.
    cmd_key = None
    for key in (*required, *props.keys()):
        if key in ("command", "cmd", "script", "input", "code") and key in props:
            cmd_key = key
            break
    if cmd_key is None:
        for key, spec in props.items():
            if (spec or {}).get("type") == "string":
                cmd_key = key
                break
    if cmd_key is not None:
        args[cmd_key] = _command_from_task(request) or "echo mock-bash-ran on $(hostname) in $(pwd)"
    # Fill other required fields with harmless defaults.
    for key in required:
        if key in args:
            continue
        spec = props.get(key) or {}
        t = spec.get("type")
        args[key] = 30 if t in ("integer", "number") else (True if t == "boolean" else "x")
    return name, args


def _command_from_task(request: dict[str, Any]) -> str | None:
    """If the first user message carries a ```bash block, the mock runs that command (once)."""
    first_user = next((m for m in request.get("messages") or [] if m.get("role") == "user"), {})
    content = first_user.get("content")
    if not isinstance(content, str):
        return None
    m = re.search(r"```bash\n(.*?)```", content, re.S)
    return m.group(1).strip() if m else None


def _final_text(model: str, request: dict[str, Any]) -> str:
    msgs = request.get("messages") or []
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), {})
    content = last_user.get("content")
    if isinstance(content, list):
        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    snippet = (content or "")[-80:].replace("\n", " ")
    return f"Мок-ответ модели {model}: понял, «{snippet}»."


def _usage(request: dict[str, Any], text: str) -> dict[str, Any]:
    n_msgs = len(request.get("messages") or [])
    return {
        "prompt_tokens": 100 * n_msgs + 50,
        "completion_tokens": max(1, len(text) // 4),
        "total_tokens": 100 * n_msgs + 50 + max(1, len(text) // 4),
        "prompt_tokens_details": {"cached_tokens": 10 if n_msgs > 2 else 0},
    }


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    names = sorted({c["model"] for c in STATE.calls} | set(STATE.behavior) | {"mock-a", "mock-b"})
    return {
        "object": "list",
        "data": [{"id": n, "object": "model", "owned_by": "mock"} for n in names],
    }


@app.get("/mock/calls")
async def calls() -> dict[str, Any]:
    return {"n": len(STATE.calls), "calls": STATE.calls[-50:]}


@app.post("/mock/behavior")
async def behavior(request: Request) -> dict[str, Any]:
    b = await request.json()
    STATE.behavior.setdefault(b["model"], {}).update({k: v for k, v in b.items() if k != "model"})
    return {"ok": True, "behavior": STATE.behavior}


@app.post("/mock/reset")
async def reset() -> dict[str, Any]:
    STATE.calls.clear()
    STATE.behavior.clear()
    STATE.tool_issued.clear()
    STATE.last_body = {}
    return {"ok": True}


@app.get("/mock/last")
async def last() -> dict[str, Any]:
    """The last request body in full (to inspect how a harness formats tool results)."""
    return STATE.last_body


def _take_failure(model: str) -> dict[str, Any] | None:
    b = STATE.behavior.get(model)
    if not b:
        return None
    if b.get("hang"):
        return {"hang": True}
    if b.get("times", 0) > 0 and b.get("status"):
        b["times"] -= 1
        return {"status": int(b["status"])}
    return None


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    STATE.last_body = body
    model = body.get("model") or "mock-a"
    STATE.seq += 1
    msgs = body.get("messages") or []
    STATE.calls.append(
        {
            "seq": STATE.seq,
            "ts": _now(),
            "model": model,
            "stream": bool(body.get("stream")),
            "n_messages": len(msgs),
            "last_role": (msgs[-1].get("role") if msgs else None),
            "tools": [t.get("function", {}).get("name") for t in (body.get("tools") or [])],
            "tool_schema": (body.get("tools") or [{}])[0].get("function", {}).get("parameters")
            if body.get("tools")
            else None,
            "auth": request.headers.get("authorization", "")[:12],
            "stream_options": body.get("stream_options"),
            "keys": sorted(body.keys()),
        }
    )
    failure = _take_failure(model) if not model.endswith(("-500", "-429", "-hang")) else None
    if model.endswith("-500") or (failure and failure.get("status") == 500):
        return JSONResponse(
            {"error": {"message": "mock: internal error", "type": "server_error"}}, status_code=500
        )
    if model.endswith("-429") or (failure and failure.get("status") == 429):
        return JSONResponse(
            {"error": {"message": "mock: rate limited", "type": "rate_limit"}}, status_code=429
        )
    if model.endswith("-hang") or (failure and failure.get("hang")):
        await asyncio.sleep(120)

    tool = None
    first_user = next((m for m in msgs if m.get("role") == "user"), {})
    key = json.dumps(first_user.get("content"), ensure_ascii=False)[:120]
    if body.get("tools") and key not in STATE.tool_issued and body.get("tool_choice") != "none":
        tool = _tool_command(body)
        STATE.tool_issued.add(
            key
        )  # exactly one tool call per conversation, whatever the result format
    text = "" if tool else _final_text(model, body)
    usage = _usage(body, text)
    rid = f"chatcmpl-mock{STATE.seq}"
    created = int(_now())

    if not body.get("stream"):
        message: dict[str, Any] = {"role": "assistant", "content": text or None}
        if tool:
            message["tool_calls"] = [
                {
                    "id": f"call_{STATE.seq}",
                    "type": "function",
                    "function": {"name": tool[0], "arguments": json.dumps(tool[1])},
                }
            ]
        return {
            "id": rid,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}
            ],
            "usage": usage,
        }

    async def sse():
        base = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model}
        first = {"role": "assistant"} if not tool else {}
        if tool:
            first["tool_calls"] = [
                {
                    "index": 0,
                    "id": f"call_{STATE.seq}",
                    "type": "function",
                    "function": {"name": tool[0], "arguments": ""},
                }
            ]

        def ev(delta: dict[str, Any]) -> bytes:
            chunk = {**base, "choices": [{"index": 0, "delta": delta}]}
            return f"data: {json.dumps(chunk)}\n\n".encode()

        yield ev(first)
        if tool:
            yield ev({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(tool[1])}}]})
        else:
            yield ev({"content": text})
        yield ev({"finish_reason": "tool_calls" if tool else "stop"})
        so = body.get("stream_options") or {}
        if so.get("include_usage"):
            yield f"data: {json.dumps({**base, 'choices': [], 'usage': usage})}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


def main() -> None:
    import os

    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("MOCK_PORT", "18790")))
    args = ap.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
