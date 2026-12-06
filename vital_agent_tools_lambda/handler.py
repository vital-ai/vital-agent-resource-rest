"""The tool functions' entry point: ``vital_agent_tools_lambda.handler.handler``.

One function per kind of work, from the same zip (planning_chat.ai 20 §2a.3):
- ``vital-agent-tools-fast-<env>``: ``TOOL_OPS=search,geocode,forecast,find_places,place_details,directions,convert``
- ``vital-agent-tools-slow-<env>``: images, when they come (§5.7)

**The event** (from vital_agent_common.tool_runner.LambdaRunner, a synchronous invoke):
    {"op": "search", "input": {...}, "call_id": "..."}
**The answer:** agent_tools' result: ``{"ok": true, "output": {...}}`` or ``{"ok": false, "error": "..."}``.

**Cold start** (planning_chat.ai 20 §2a.3: thin clients, no setup): the provider keys are read once, from the
environment or, on AWS, from Secrets Manager names in ``<KEY>_SECRET``, never kept in the function's configuration.
One event loop lives for the environment's lifetime, so a warm call reuses the HTTP connections. Each call logs one
line (op, call id, outcome, time, SKU), never its input or output.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import traceback
from typing import Any, Callable, Optional

from vital_agent_resource_tools.agent_tools import AgentTools

logger = logging.getLogger("vital_agent_tools_lambda")
logger.setLevel(logging.INFO)

#: setting -> (provider block, key in it)
KEYS = {"SERPER_API_KEY": ("serper", "api_key"), "OPEN_METEO_API_KEY": ("open_meteo", "api_key"),
        "GOOGLE_MAPS_API_KEY": ("google_maps", "api_key")}
MARGIN_S = 0.5               # answer before Lambda's own timeout ends the call


def load_secrets(environ: Optional[dict] = None, fetch: Optional[Callable[[str], str]] = None) -> list[str]:
    """Fill each key from the secret named by ``<KEY>_SECRET`` when the key itself isn't set. Returns those filled."""
    env = os.environ if environ is None else environ
    wanted = [(k, env[f"{k}_SECRET"]) for k in KEYS if not env.get(k) and env.get(f"{k}_SECRET")]
    if wanted and fetch is None:
        import boto3                                 # in the Lambda runtime
        sm = boto3.client("secretsmanager")

        def fetch(name: str) -> str:
            return sm.get_secret_value(SecretId=name)["SecretString"]
    for key, name in wanted:
        env[key] = fetch(name)
    return [k for k, _ in wanted]


def config_from(environ: dict) -> dict:
    config: dict[str, dict] = {"serper": {}, "open_meteo": {}, "google_maps": {}, "ecb": {}}
    for key, (block, field) in KEYS.items():
        if environ.get(key):
            config[block][field] = environ[key]
    return config


def ops_from(environ: dict) -> Optional[set[str]]:
    raw = environ.get("TOOL_OPS", "")
    return {o.strip() for o in raw.split(",") if o.strip()} or None


_tools: Optional[AgentTools] = None
_loop: Optional[asyncio.AbstractEventLoop] = None


def tools() -> AgentTools:
    global _tools
    if _tools is None:
        load_secrets()
        _tools = AgentTools(config_from(dict(os.environ)), ops=ops_from(dict(os.environ)))
    return _tools


def loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


async def run(t: AgentTools, event: dict, budget_s: Optional[float]) -> dict:
    op = event.get("op") if isinstance(event, dict) else None
    coro = t.run(str(op or ""), (event or {}).get("input"))
    if budget_s is None:
        return await coro
    try:
        return await asyncio.wait_for(coro, timeout=max(0.1, budget_s))
    except TimeoutError:
        return {"ok": True, "output": {"error": "the tool ran out of time"}}


def handler(event: dict, context: Any = None) -> dict:
    t0 = time.monotonic()
    budget = context.get_remaining_time_in_millis() / 1000 - MARGIN_S if context is not None else None
    try:
        result = loop().run_until_complete(run(tools(), event, budget))
    except Exception as e:                           # a bug: the agent gets an error, the log gets its type and place only
        where = traceback.extract_tb(e.__traceback__)[-1] if e.__traceback__ else None
        logger.error(f"tool_call failed: {type(e).__name__}" + (f" at {where.filename}:{where.lineno}" if where else ""))
        result = {"ok": False, "error": f"tool failure ({type(e).__name__})"}
    out = result.get("output") or {}
    cost = out.get("cost") or {}
    logger.info("tool_call " + json.dumps({
        "op": (event or {}).get("op"), "call_id": (event or {}).get("call_id"), "ok": result.get("ok"),
        "provider_error": bool(out.get("error")), "ms": int((time.monotonic() - t0) * 1000),
        "sku": cost.get("sku"), "units": cost.get("units")}, separators=(",", ":")))
    return result
