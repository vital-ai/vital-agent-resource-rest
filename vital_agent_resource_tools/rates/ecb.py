"""Currency conversion on the European Central Bank's daily reference rates (free; about 30 currencies against the
euro, published on working days around 16:00 CET). Cached in memory for ``cache_s`` (default 6 hours), so a warm
Lambda fetches them a few times a day. A cross rate (USD -> JPY) goes through the euro.

    rates = EcbRates({})
    out = await rates.convert(25, "USD", "JPY")      # out.result, out.rate, out.rate_date
"""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Callable, Optional

import httpx
from pydantic import BaseModel

from vital_agent_resource_tools.http import Breaker, Cost, ProviderError, make_client, request

URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


class ConvertOutput(BaseModel):
    amount: Optional[float] = None
    from_currency: Optional[str] = None
    to_currency: Optional[str] = None
    result: Optional[float] = None
    rate: Optional[float] = None
    rate_date: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[Cost] = None


def parse(xml: str) -> tuple[str, dict[str, Decimal]]:
    """(date, {currency: units per euro}), the euro included."""
    root = ET.fromstring(xml)
    date, rates = "", {"EUR": Decimal(1)}
    for el in root.iter():
        if el.tag.endswith("Cube"):
            if "time" in el.attrib:
                date = el.attrib["time"]
            if "currency" in el.attrib and "rate" in el.attrib:
                rates[el.attrib["currency"].upper()] = Decimal(el.attrib["rate"])
    if len(rates) < 2 or not date:
        raise ValueError("no rates in the feed")
    return date, rates


class EcbRates:
    def __init__(self, config: dict, client: Optional[httpx.AsyncClient] = None, breaker: Optional[Breaker] = None,
                 clock: Callable[[], float] = time.monotonic):
        cfg = config or {}
        self.url = cfg.get("url", URL)
        self.cache_s = float(cfg.get("cache_s", 6 * 3600))
        self.timeout = float(cfg.get("timeout_s", 8.0))
        self.client = make_client(client)
        self.breaker = breaker or Breaker()
        self.clock = clock
        self._cached: Optional[tuple[float, str, dict[str, Decimal]]] = None

    async def rates(self) -> tuple[str, dict[str, Decimal]]:
        if self._cached and self.clock() - self._cached[0] < self.cache_s:
            return self._cached[1], self._cached[2]
        resp = await request(self.client, "GET", self.url, provider="ecb", timeout=self.timeout, breaker=self.breaker)
        date, rates = parse(resp.text)
        self._cached = (self.clock(), date, rates)
        return date, rates

    async def convert(self, amount: float, from_currency: str, to_currency: str) -> ConvertOutput:
        src, dst = (from_currency or "").strip().upper(), (to_currency or "").strip().upper()
        base = ConvertOutput(amount=amount, from_currency=src, to_currency=dst)
        try:
            date, rates = await self.rates()
        except ProviderError as e:
            return base.model_copy(update={"error": str(e)})
        except (ValueError, ET.ParseError):
            return base.model_copy(update={"error": "the exchange rates came back unreadable"})
        missing = [c for c in (src, dst) if c not in rates]
        if missing:
            return base.model_copy(update={"error": f"no reference rate for {', '.join(missing)}", "rate_date": date})
        rate = rates[dst] / rates[src]
        result = (Decimal(str(amount)) * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        return base.model_copy(update={"result": float(result), "rate": float(rate.quantize(Decimal("0.000001"))),
                                       "rate_date": date, "cost": Cost(provider="ecb", sku="daily_rates", units=0)})
