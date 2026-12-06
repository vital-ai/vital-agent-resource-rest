"""One entry point for the agents' tools: an operation name and its input, as plain JSON, in and out.

The tool Lambda functions (vital_agent_tools_lambda) and an agent's local InlineRunner (vital_agent_common.tool_runner)
both run this, so a local run behaves as the functions do (planning_chat.ai 20 §2a.3-2a.4 in vital-collab).

    tools = AgentTools({"serper": {"api_key": ...}, "open_meteo": {"api_key": ...}, "google_maps": {"api_key": ...}})
    result = await tools.run("search", {"query": "...", "country": "pt"})
    # {"ok": True, "output": {...}}           the call was made; output.error is set if the provider failed
    # {"ok": False, "error": "..."}           the request itself was wrong (unknown op, invalid input, not allowed here)

Providers are built on first use, and the config is passed in (no environment reads, the library's rule).
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

import httpx
from pydantic import BaseModel, Field, ValidationError

from vital_agent_resource_tools.maps import DirectionsInput, FindPlacesInput, GoogleMaps
from vital_agent_resource_tools.rates import EcbRates
from vital_agent_resource_tools.search import SearchInput, SerperSearch
from vital_agent_resource_tools.weather import OpenMeteo, WeatherInput


class GeocodeInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    country: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2}$")
    language: str = "en"
    count: int = Field(5, ge=1, le=10)


class PlaceDetailsInput(BaseModel):
    place_id: str = Field(min_length=10, max_length=300)
    language: Optional[str] = None


class ConvertInput(BaseModel):
    amount: float = Field(ge=0, le=1e15)
    from_currency: str = Field(min_length=3, max_length=3)
    to_currency: str = Field(min_length=3, max_length=3)


#: op -> (input model, how to run it)
OPS: dict[str, tuple[type[BaseModel], Callable[["AgentTools", Any], Awaitable[BaseModel]]]] = {
    "search": (SearchInput, lambda t, i: t.serper.search(i)),
    "geocode": (GeocodeInput, lambda t, i: t.open_meteo.geocode(i.name, i.country, i.language, i.count)),
    "forecast": (WeatherInput, lambda t, i: t.open_meteo.forecast(i)),
    "find_places": (FindPlacesInput, lambda t, i: t.google_maps.find_places(i)),
    "place_details": (PlaceDetailsInput, lambda t, i: t.google_maps.place_details(i.place_id, i.language)),
    "directions": (DirectionsInput, lambda t, i: t.google_maps.directions(i)),
    "convert": (ConvertInput, lambda t, i: t.ecb.convert(i.amount, i.from_currency, i.to_currency)),
}


class AgentTools:
    def __init__(self, config: dict, client: Optional[httpx.AsyncClient] = None, ops: Optional[set[str]] = None):
        """``config``: a block per provider (``serper``, ``open_meteo``, ``google_maps``, ``ecb``). ``ops``: the
        operations this instance may run (a fast or slow function's own set); None means all."""
        self.config = config or {}
        self.client = client if client is not None else httpx.AsyncClient(follow_redirects=False)
        self.ops = set(OPS) if ops is None else set(ops) & set(OPS)
        self._providers: dict[str, Any] = {}

    def _provider(self, name: str, cls):
        if name not in self._providers:
            self._providers[name] = cls(self.config.get(name) or {}, self.client)
        return self._providers[name]

    @property
    def serper(self) -> SerperSearch:
        return self._provider("serper", SerperSearch)

    @property
    def open_meteo(self) -> OpenMeteo:
        return self._provider("open_meteo", OpenMeteo)

    @property
    def google_maps(self) -> GoogleMaps:
        return self._provider("google_maps", GoogleMaps)

    @property
    def ecb(self) -> EcbRates:
        return self._provider("ecb", EcbRates)

    async def run(self, op: str, payload: Any) -> dict:
        if op not in OPS:
            return {"ok": False, "error": f"unknown operation {op!r}"}
        if op not in self.ops:
            return {"ok": False, "error": f"operation {op!r} doesn't run here"}
        model, fn = OPS[op]
        try:
            inp = model.model_validate(payload if isinstance(payload, dict) else {})
        except ValidationError as e:
            fields = sorted({".".join(str(p) for p in err["loc"]) or "input" for err in e.errors()})
            return {"ok": False, "error": f"invalid input: {', '.join(fields)}"}    # names fields, never values
        out = await fn(self, inp)
        return {"ok": True, "output": out.model_dump(mode="json")}
