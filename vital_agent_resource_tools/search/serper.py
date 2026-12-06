"""Search through Serper (Google results): web or news, with a recency filter, the member's country and language.

    search = SerperSearch({"api_key": key})
    out = await search.search(SearchInput(query="ferry times Lisbon to Cacilhas", country="pt", language="en"))
    if out.error: ...                       # expected failures come back as output, not exceptions

One query is one Serper credit for up to 10 results (``Cost(provider="serper", sku="search")``).
"""

from __future__ import annotations

from typing import Literal, Optional

import httpx
from pydantic import BaseModel, Field

from vital_agent_resource_tools.http import Breaker, Cost, ProviderError, make_client, request

URLS = {"web": "https://google.serper.dev/search", "news": "https://google.serper.dev/news"}
RECENCY = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
SNIPPET_CHARS = 400


class SearchInput(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    kind: Literal["web", "news"] = "web"
    recency: Literal["any", "day", "week", "month", "year"] = "any"
    num: int = Field(6, ge=1, le=10)
    country: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2}$")       # ISO 3166-1 alpha-2
    language: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str = ""
    date: Optional[str] = None
    source: Optional[str] = None


class SearchOutput(BaseModel):
    results: list[SearchResult] = []
    answer: Optional[str] = None            # Google's answer box or knowledge panel, if any
    answer_url: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[Cost] = None


def _http_url(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value.startswith(("https://", "http://")) else None


def _text(value: object, limit: int = SNIPPET_CHARS) -> str:
    return " ".join(str(value).split())[:limit] if value else ""


class SerperSearch:
    def __init__(self, config: dict, client: Optional[httpx.AsyncClient] = None, breaker: Optional[Breaker] = None):
        self.api_key = (config or {}).get("api_key") or ""
        self.timeout = float((config or {}).get("timeout_s", 8.0))
        self.client = make_client(client)
        self.breaker = breaker or Breaker()

    async def search(self, inp: SearchInput) -> SearchOutput:
        if not self.api_key:
            return SearchOutput(error="search is not configured")
        body: dict = {"q": inp.query, "num": inp.num}
        if inp.country:
            body["gl"] = inp.country.lower()
        if inp.language:
            body["hl"] = inp.language.split("-")[0].lower()
        if inp.recency != "any":
            body["tbs"] = RECENCY[inp.recency]
        try:
            resp = await request(self.client, "POST", URLS[inp.kind], provider="serper", timeout=self.timeout,
                                 breaker=self.breaker, json=body,
                                 headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"})
            data = resp.json()
        except ProviderError as e:
            return SearchOutput(error=str(e))
        except ValueError:
            return SearchOutput(error="search returned something unreadable", cost=Cost(provider="serper", sku="search"))
        rows = data.get("news" if inp.kind == "news" else "organic") or []
        results = []
        for r in rows:
            url = _http_url(r.get("link"))
            if not url or not r.get("title"):
                continue
            results.append(SearchResult(title=_text(r["title"], 200), url=url, snippet=_text(r.get("snippet")),
                                        date=r.get("date"), source=r.get("source")))
            if len(results) >= inp.num:
                break
        answer, answer_url = None, None
        box = data.get("answerBox") or {}
        if box.get("answer") or box.get("snippet"):
            answer, answer_url = _text(box.get("answer") or box.get("snippet")), _http_url(box.get("link"))
        elif (data.get("knowledgeGraph") or {}).get("description"):
            kg = data["knowledgeGraph"]
            answer, answer_url = _text(kg["description"]), _http_url(kg.get("descriptionLink") or kg.get("website"))
        return SearchOutput(results=results, answer=answer or None, answer_url=answer_url,
                            cost=Cost(provider="serper", sku="search"))
