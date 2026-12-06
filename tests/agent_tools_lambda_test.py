#!/usr/bin/env python3
"""Offline tests for agent_tools (the operations' one entry point) and the tool Lambda's handler.

Run:  <conda>/bin/python tests/agent_tools_lambda_test.py
"""

import asyncio
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from vital_agent_resource_tools.agent_tools import OPS, AgentTools
from vital_agent_tools_lambda import handler as h

PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else f"{name}: {detail}")
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f" -- {detail}"))


def client(answer, delay=0.0):
    async def respond(request):
        if delay:
            await asyncio.sleep(delay)
        return httpx.Response(200, json=answer)
    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


SERPER = {"organic": [{"title": "T", "link": "https://example.com/", "snippet": "S"}]}


async def test_agent_tools():
    print("\n1. agent_tools")
    t = AgentTools({"serper": {"api_key": "k"}}, client(SERPER))
    r = await t.run("search", {"query": "q", "country": "us"})
    check("a search runs and returns plain JSON", r["ok"] and r["output"]["results"][0]["url"] == "https://example.com/"
          and r["output"]["cost"]["sku"] == "search", str(r))
    json.dumps(r)
    r = await t.run("nope", {})
    check("an unknown operation", r == {"ok": False, "error": "unknown operation 'nope'"}, str(r))
    r = await t.run("search", {"query": "", "num": 99, "secret": "x"})
    check("invalid input names the fields, never the values", not r["ok"] and r["error"] == "invalid input: num, query"
          and "x" not in r["error"], str(r))
    r = await AgentTools({}, client(SERPER), ops={"convert"}).run("search", {"query": "q"})
    check("an operation outside the function's set is refused", r == {"ok": False,
                                                                      "error": "operation 'search' doesn't run here"}, str(r))
    r = await t.run("search", {"query": "q"})
    check("providers are built once and reused", len(t._providers) == 1)
    r = await AgentTools({}, client(SERPER)).run("search", {"query": "q"})
    check("a provider without its key answers with an error output", r["ok"] and
          r["output"]["error"] == "search is not configured", str(r))
    check("every op has an input model", all(isinstance(m, type) for m, _ in OPS.values()))


class Ctx:
    def __init__(self, ms):
        self.ms = ms

    def get_remaining_time_in_millis(self):
        return self.ms


def test_handler():
    print("\n2. The Lambda handler")
    env = {"SERPER_API_KEY_SECRET": "vital-tools/test/serper", "GOOGLE_MAPS_API_KEY": "already-set",
           "GOOGLE_MAPS_API_KEY_SECRET": "unused"}
    asked = []
    filled = h.load_secrets(env, fetch=lambda name: asked.append(name) or "from-secret")
    check("keys come from their secrets when not set; a set key wins", filled == ["SERPER_API_KEY"]
          and env["SERPER_API_KEY"] == "from-secret" and asked == ["vital-tools/test/serper"]
          and env["GOOGLE_MAPS_API_KEY"] == "already-set", f"{filled} {asked}")
    cfg = h.config_from(env)
    check("config blocks from the keys", cfg["serper"] == {"api_key": "from-secret"}
          and cfg["google_maps"] == {"api_key": "already-set"} and cfg["open_meteo"] == {})
    check("TOOL_OPS limits the operations", h.ops_from({"TOOL_OPS": "search, convert"}) == {"search", "convert"}
          and h.ops_from({}) is None)

    records = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())
    h.logger.addHandler(Grab())
    h._tools = AgentTools({"serper": {"api_key": "k"}}, client(SERPER))
    r = h.handler({"op": "search", "input": {"query": "my private question"}, "call_id": "c1"}, Ctx(10_000))
    line = next((m for m in records if m.startswith("tool_call ")), "")
    check("the handler answers through the kept loop", r["ok"] and r["output"]["results"], str(r))
    check("one log line with op, call id and SKU, and nothing of the input or output",
          '"op":"search"' in line and '"call_id":"c1"' in line and '"sku":"search"' in line
          and "private" not in line and "example.com" not in line, line)
    r2 = h.handler({"op": "search", "input": {"query": "again"}, "call_id": "c2"}, Ctx(10_000))
    check("a second (warm) call reuses the loop", r2["ok"] and not h._loop.is_closed())

    h._tools = AgentTools({"serper": {"api_key": "k"}}, client(SERPER, delay=2.0))
    r = h.handler({"op": "search", "input": {"query": "slow"}}, Ctx(800))
    check("a call that would outlive the function answers 'ran out of time' first",
          r == {"ok": True, "output": {"error": "the tool ran out of time"}}, str(r))

    class Broken(AgentTools):
        async def run(self, op, payload):
            raise RuntimeError("secret detail")
    h._tools = Broken({}, client(SERPER))
    r = h.handler({"op": "search", "input": {}}, Ctx(5000))
    check("a bug becomes an error naming only its type", r == {"ok": False, "error": "tool failure (RuntimeError)"}, str(r))
    h._tools = None


def main():
    asyncio.run(test_agent_tools())
    test_handler()
    print(f"\n{'=' * 60}\nPassed: {len(PASSED)}   Failed: {len(FAILED)}")
    for f in FAILED:
        print("  FAIL", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
