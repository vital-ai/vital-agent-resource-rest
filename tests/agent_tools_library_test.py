#!/usr/bin/env python3
"""Offline tests for the agents' tools in the library (search, weather, maps, rates, the shared HTTP helper).

No network: httpx.MockTransport answers with recorded-style responses, and the tests check what each client sends
(URLs, headers, field masks, parameters) as well as what it makes of the answers, including failures, retries and
the circuit breaker. planning_chat.ai 20 §2a.2, §5 in vital-collab.

Run:  <conda>/bin/python tests/agent_tools_library_test.py
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from vital_agent_resource_tools.http import Breaker
from vital_agent_resource_tools.maps import DirectionsInput, FindPlacesInput, GoogleMaps, Waypoint
from vital_agent_resource_tools.maps.google import DETAILS_FIELDS, TEXT_SEARCH_FIELDS, tier
from vital_agent_resource_tools.rates import EcbRates
from vital_agent_resource_tools.search import SearchInput, SerperSearch
from vital_agent_resource_tools.weather import OpenMeteo, WeatherInput, condition

PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else f"{name}: {detail}")
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f" -- {detail}"))


class Recorder:
    """A mock transport that answers from a list of (status, body) and records each request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(body, Exception):
            raise body
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


SERPER_WEB = {
    "answerBox": {"answer": "About 10 minutes", "link": "https://ttsl.pt/"},
    "organic": [
        {"title": "Ferry timetable", "link": "https://ttsl.pt/horarios", "snippet": "Boats every 20 minutes.", "position": 1},
        {"title": "No link here"},
        {"title": "Bad scheme", "link": "javascript:alert(1)"},
        {"title": "Visit Lisboa", "link": "https://visitlisboa.com/cacilhas", "snippet": "  The   ferry\n crossing ",
         "date": "3 days ago"},
    ],
}


async def test_search():
    print("\n1. Search (Serper)")
    rec = Recorder((200, SERPER_WEB))
    out = await SerperSearch({"api_key": "k"}, rec.client()).search(
        SearchInput(query="ferry Lisbon Cacilhas", recency="week", country="PT", language="en-GB", num=5))
    req = rec.requests[0]
    body = json.loads(req.content)
    check("posts to the web endpoint with the key header", str(req.url) == "https://google.serper.dev/search"
          and req.headers["X-API-KEY"] == "k", str(req.url))
    check("country, language and recency mapped", body == {"q": "ferry Lisbon Cacilhas", "num": 5, "gl": "pt",
                                                           "hl": "en", "tbs": "qdr:w"}, str(body))
    check("keeps only results with a title and an http(s) link", [r.url for r in out.results] ==
          ["https://ttsl.pt/horarios", "https://visitlisboa.com/cacilhas"], str(out.results))
    check("snippets have their whitespace collapsed", out.results[1].snippet == "The ferry crossing", out.results[1].snippet)
    check("the answer box comes through", out.answer == "About 10 minutes" and out.answer_url == "https://ttsl.pt/")
    check("one search credit", out.cost and (out.cost.provider, out.cost.sku, out.cost.units) == ("serper", "search", 1))

    rec = Recorder((200, {"news": [{"title": "Strike", "link": "https://news.example/a", "source": "Público"}]}))
    out = await SerperSearch({"api_key": "k"}, rec.client()).search(SearchInput(query="ferry strike", kind="news"))
    check("news goes to the news endpoint", str(rec.requests[0].url) == "https://google.serper.dev/news"
          and out.results[0].source == "Público")

    out = await SerperSearch({}, Recorder((200, {})).client()).search(SearchInput(query="x"))
    check("no key: an error, no call", out.error == "search is not configured")

    rec = Recorder((500, {}), (200, SERPER_WEB))
    out = await SerperSearch({"api_key": "k"}, rec.client()).search(SearchInput(query="x"))
    check("a 5xx is retried once, then succeeds", len(rec.requests) == 2 and not out.error, out.error)

    rec = Recorder((401, {"message": "bad key"}))
    out = await SerperSearch({"api_key": "k"}, rec.client()).search(SearchInput(query="x"))
    check("a 4xx isn't retried and comes back as an error", len(rec.requests) == 1 and "refused" in (out.error or ""),
          out.error)

    rec = Recorder((503, {}))
    breaker = Breaker(failures=3, window_s=60, open_s=300)
    s = SerperSearch({"api_key": "k"}, rec.client(), breaker=breaker)
    for _ in range(3):
        await s.search(SearchInput(query="x"))
    calls = len(rec.requests)
    out = await s.search(SearchInput(query="x"))
    check("three failures open the breaker; the next call isn't made", len(rec.requests) == calls == 6
          and "unavailable" in (out.error or ""), f"{len(rec.requests)} {out.error}")

    rec = Recorder((200, httpx.ConnectTimeout("slow")))
    out = await SerperSearch({"api_key": "k"}, rec.client()).search(SearchInput(query="x"))
    check("timeouts are retried once, then an error", len(rec.requests) == 2 and "timed out" in (out.error or ""),
          out.error)


GEOCODE = {"results": [
    {"name": "Lisbon", "admin1": "Lisbon", "country": "Portugal", "country_code": "PT", "latitude": 38.71667,
     "longitude": -9.13333, "timezone": "Europe/Lisbon"},
    {"name": "broken"}]}
FORECAST = {
    "timezone": "Europe/Lisbon",
    "current": {"temperature_2m": 61.2, "apparent_temperature": 59.0, "weather_code": 61, "wind_speed_10m": 9.1,
                "precipitation": 0.02},
    "daily": {"time": ["2026-12-06", "2026-12-07"], "weather_code": [61, 2], "temperature_2m_max": [62.1, 64.0],
              "temperature_2m_min": [52.3, 50.0], "precipitation_probability_max": [80, 10],
              "precipitation_sum": [0.3, 0.0], "wind_speed_10m_max": [14.0, 8.0]},
}


async def test_weather():
    print("\n2. Weather (Open-Meteo)")
    rec = Recorder((200, GEOCODE))
    out = await OpenMeteo({"api_key": "om"}, rec.client()).geocode("  Lisbon ", country="pt", language="pt-PT")
    url = rec.requests[0].url
    check("with a key: the customer geocoding host and apikey", url.host == "customer-geocoding-api.open-meteo.com"
          and url.params["apikey"] == "om", str(url))
    check("country and language passed", url.params["countryCode"] == "PT" and url.params["language"] == "pt"
          and url.params["name"] == "Lisbon", str(url))
    check("places parsed, incomplete ones dropped", len(out.places) == 1 and out.places[0].time_zone == "Europe/Lisbon")

    rec = Recorder((200, FORECAST))
    out = await OpenMeteo({}, rec.client()).forecast(WeatherInput(latitude=38.716671, longitude=-9.133331, days=2,
                                                                 units="imperial"))
    url = rec.requests[0].url
    check("without a key: the free host, no apikey", url.host == "api.open-meteo.com" and "apikey" not in url.params)
    check("imperial units asked for", url.params["temperature_unit"] == "fahrenheit"
          and url.params["wind_speed_unit"] == "mph" and url.params["precipitation_unit"] == "inch")
    check("coordinates rounded to 3 places", url.params["latitude"] == "38.717", url.params["latitude"])
    check("current conditions", out.current and out.current.condition == "light rain" and out.current.temperature == 61.2)
    check("days", [(d.date, d.condition, d.high, d.precipitation_chance) for d in out.days] ==
          [("2026-12-06", "light rain", 62.1, 80), ("2026-12-07", "partly cloudy", 64.0, 10)], str(out.days))
    check("units labelled", out.units == {"temperature": "°F", "wind": "mph", "precipitation": "in"})
    check("an unknown code reads 'unknown'", condition(42) == "unknown" and condition(None) == "unknown")
    out = await OpenMeteo({}, Recorder((200, {})).client()).geocode("   ")
    check("an empty name is an error, no call", out.error == "no place name")


PLACES = {"places": [
    {"id": "ChIJ0000000000abc", "displayName": {"text": "Farmácia Estácio"}, "shortFormattedAddress": "Rossio 62, Lisboa",
     "location": {"latitude": 38.714, "longitude": -9.139}, "primaryType": "pharmacy",
     "googleMapsUri": "https://maps.google.com/?cid=1", "rating": 4.4, "userRatingCount": 210,
     "priceLevel": "PRICE_LEVEL_MODERATE", "currentOpeningHours": {"openNow": True}},
    {"displayName": {"text": "no id"}}]}
ROUTE = {"routes": [{
    "duration": "1520s", "distanceMeters": 9100,
    "localizedValues": {"duration": {"text": "25 mins"}, "distance": {"text": "9.1 km"}},
    "legs": [{"steps": [{}, {"transitDetails": {"transitLine": {"nameShort": "15E", "vehicle": {"type": "TRAM"}},
                                                "stopDetails": {"departureStop": {"name": "Praça da Figueira"},
                                                                "arrivalStop": {"name": "Belém"}},
                                                "stopCount": 12}}]}]}]}


async def test_maps():
    print("\n3. Maps (Google)")
    check("field masks fall in the expected tiers", tier(TEXT_SEARCH_FIELDS) == "enterprise"
          and tier(DETAILS_FIELDS) == "enterprise" and tier(("places.id", "places.location")) == "essentials"
          and tier(("places.id", "places.displayName")) == "pro")
    rec = Recorder((200, PLACES))
    out = await GoogleMaps({"api_key": "g"}, rec.client()).find_places(
        FindPlacesInput(query="pharmacy", latitude=38.71, longitude=-9.14, open_now=True, region="pt"))
    req = rec.requests[0]
    body = json.loads(req.content)
    check("text search with the key and the fixed field mask", req.headers["X-Goog-Api-Key"] == "g"
          and req.headers["X-Goog-FieldMask"] == ",".join(TEXT_SEARCH_FIELDS))
    check("coordinates become a location bias; open now and region passed",
          body["locationBias"]["circle"]["center"] == {"latitude": 38.71, "longitude": -9.14}
          and body["openNow"] is True and body["regionCode"] == "PT" and body["textQuery"] == "pharmacy", str(body))
    p = out.places[0] if out.places else None
    check("places parsed, ones without an id dropped", len(out.places) == 1 and p.name == "Farmácia Estácio"
          and p.price_level == 2 and p.open_now is True and p.rating_count == 210, str(out.places))
    check("the SKU reported", out.cost and out.cost.sku == "text_search_enterprise")

    rec = Recorder((200, {"places": [{"id": "ChIJ0000000000abc", "location": {"latitude": 1, "longitude": 2},
                                      "formattedAddress": "Rossio, Lisboa"}]}))
    out = await GoogleMaps({"api_key": "g"}, rec.client()).find_places(FindPlacesInput(query="Rossio", detail="ids"))
    check("ids only: the Essentials mask and SKU", rec.requests[0].headers["X-Goog-FieldMask"] ==
          "places.id,places.location,places.formattedAddress" and out.cost.sku == "text_search_essentials"
          and out.places[0].address == "Rossio, Lisboa", str(out))
    rec = Recorder((200, PLACES))
    await GoogleMaps({"api_key": "g"}, rec.client()).find_places(FindPlacesInput(query="ramen", near="Shibuya"))
    check("a place name goes into the text query", json.loads(rec.requests[0].content)["textQuery"] == "ramen near Shibuya")

    maps = GoogleMaps({"api_key": "g"}, Recorder((200, {})).client())
    out = await maps.place_details("../../etc")
    check("a malformed place id is refused before any call", out.error == "not a place id")
    rec = Recorder((200, {**PLACES["places"][0], "regularOpeningHours": {"weekdayDescriptions": ["Monday: 9-20"]},
                          "nationalPhoneNumber": "21 342 1234"}))
    out = await GoogleMaps({"api_key": "g"}, rec.client()).place_details("ChIJ0000000000abc", language="pt")
    check("details: URL, mask and fields", str(rec.requests[0].url).startswith(
        "https://places.googleapis.com/v1/places/ChIJ0000000000abc") and out.place.weekday_hours == ["Monday: 9-20"]
          and out.place.phone == "21 342 1234" and rec.requests[0].url.params["languageCode"] == "pt")
    out = await GoogleMaps({"api_key": "g"}, Recorder((404, {})).client()).place_details("ChIJ0000000000abc")
    check("a missing place reads 'no such place'", out.error == "no such place", out.error)

    rec = Recorder((200, ROUTE))
    out = await GoogleMaps({"api_key": "g"}, rec.client()).directions(DirectionsInput(
        origin=Waypoint(address="Praça da Figueira, Lisboa"), destination=Waypoint(place_id="ChIJ0000000000xyz"),
        mode="transit"))
    body = json.loads(rec.requests[0].content)
    check("routes body: address and place id waypoints, transit, no traffic preference",
          body["origin"] == {"address": "Praça da Figueira, Lisboa"} and body["destination"] == {"placeId": "ChIJ0000000000xyz"}
          and body["travelMode"] == "TRANSIT" and "routingPreference" not in body, str(body))
    check("duration, distance and transit legs", out.duration_s == 1520 and out.distance_m == 9100
          and out.duration_text == "25 mins" and len(out.transit) == 1 and out.transit[0].line == "15E"
          and out.transit[0].vehicle == "tram" and out.transit[0].stops == 12, str(out))
    check("a Google Maps link with the place id", out.maps_url and "destination_place_id=ChIJ0000000000xyz" in out.maps_url
          and "travelmode=transit" in out.maps_url, out.maps_url)
    check("transit is the Essentials SKU", out.cost.sku == "compute_routes_essentials")
    rec = Recorder((200, ROUTE))
    out = await GoogleMaps({"api_key": "g"}, rec.client()).directions(DirectionsInput(
        origin=Waypoint(latitude=38.7, longitude=-9.1), destination=Waypoint(address="Sintra"), mode="drive"))
    check("driving is traffic-aware (the Pro SKU)", json.loads(rec.requests[0].content)["routingPreference"] == "TRAFFIC_AWARE"
          and out.cost.sku == "compute_routes_pro")
    out = await GoogleMaps({"api_key": "g"}, Recorder((200, {"routes": []})).client()).directions(DirectionsInput(
        origin=Waypoint(address="A"), destination=Waypoint(address="B")))
    check("no route is an error", out.error == "no route found")
    try:
        Waypoint(address="x", place_id="ChIJ0000000000xyz")
        ok = False
    except ValueError:
        ok = True
    check("a waypoint is exactly one of address, place id or coordinates", ok)


ECB = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <Cube><Cube time="2026-12-04"><Cube currency="USD" rate="1.0800"/><Cube currency="JPY" rate="162.00"/>
  <Cube currency="GBP" rate="0.8500"/></Cube></Cube></gesmes:Envelope>"""


async def test_rates():
    print("\n4. Currency (ECB)")
    now = [0.0]
    rec = Recorder((200, ECB))
    rates = EcbRates({}, rec.client(), clock=lambda: now[0])
    out = await rates.convert(25, "usd", "JPY")
    check("a cross rate through the euro", out.result == 3750.0 and out.rate == 150.0 and out.rate_date == "2026-12-04",
          str(out))
    out = await rates.convert(10, "EUR", "GBP")
    check("from the euro; the feed is cached", out.result == 8.5 and len(rec.requests) == 1, f"{out} {len(rec.requests)}")
    now[0] = 7 * 3600
    await rates.convert(1, "EUR", "USD")
    check("refetched after the cache time", len(rec.requests) == 2)
    out = await rates.convert(1, "USD", "XYZ")
    check("an unknown currency is an error with the rate date", out.error == "no reference rate for XYZ"
          and out.rate_date == "2026-12-04", str(out))
    out = await EcbRates({}, Recorder((200, "<oops")).client()).convert(1, "USD", "GBP")
    check("an unreadable feed is an error", out.error == "the exchange rates came back unreadable", out.error)


async def main():
    await test_search()
    await test_weather()
    await test_maps()
    await test_rates()
    print(f"\n{'=' * 60}\nPassed: {len(PASSED)}   Failed: {len(FAILED)}")
    for f in FAILED:
        print("  FAIL", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
