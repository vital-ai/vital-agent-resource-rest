"""Google Maps Platform: Places API (New) Text Search and Place Details, and the Routes API.

    maps = GoogleMaps({"api_key": key})       # a key restricted to Places (New) and Routes
    out = await maps.find_places(FindPlacesInput(query="pharmacy", latitude=38.72, longitude=-9.14, open_now=True))
    card = await maps.place_details("ChIJ...")
    route = await maps.directions(DirectionsInput(origin=Waypoint(address="Rossio, Lisbon"),
                                                  destination=Waypoint(place_id="ChIJ..."), mode="transit"))

**The field mask sets the price tier** (Essentials, Pro, Enterprise), so the masks are constants here and each call
reports its SKU [verify the tiers against Google's current pricing]. **Terms:** Places content may not be stored
beyond the place ID, and shown content carries Google's attribution (planning_chat.ai 20 §5.4).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal, Optional
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, Field, model_validator

from vital_agent_resource_tools.http import Breaker, Cost, ProviderError, make_client, request

TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"

#: Text Search: rating, price level and opening hours are Enterprise fields
TEXT_SEARCH_FIELDS = ("places.id", "places.displayName", "places.shortFormattedAddress", "places.location",
                      "places.primaryType", "places.googleMapsUri", "places.rating", "places.userRatingCount",
                      "places.priceLevel", "places.currentOpeningHours.openNow")
#: Resolving a place a member named (directions' ends, planning_chat.ai 20 §5.5): its id and position only, so the
#: Essentials tier, about a seventh of the full search's price
RESOLVE_FIELDS = ("places.id", "places.location", "places.formattedAddress")
DETAILS_FIELDS = ("id", "displayName", "shortFormattedAddress", "location", "primaryType", "googleMapsUri", "rating",
                  "userRatingCount", "priceLevel", "currentOpeningHours.openNow",
                  "regularOpeningHours.weekdayDescriptions", "nationalPhoneNumber", "websiteUri")
ROUTE_FIELDS = ("routes.duration", "routes.distanceMeters", "routes.localizedValues",
                "routes.legs.steps.transitDetails.transitLine.name",
                "routes.legs.steps.transitDetails.transitLine.nameShort",
                "routes.legs.steps.transitDetails.transitLine.vehicle.type",
                "routes.legs.steps.transitDetails.stopDetails.departureStop.name",
                "routes.legs.steps.transitDetails.stopDetails.arrivalStop.name",
                "routes.legs.steps.transitDetails.stopCount")
ENTERPRISE = ("rating", "userRatingCount", "priceLevel", "currentOpeningHours", "regularOpeningHours",
              "nationalPhoneNumber", "websiteUri")
PRO = ("displayName", "primaryType", "googleMapsUri")

PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{10,300}$")
TRAVEL_MODE = {"drive": "DRIVE", "transit": "TRANSIT", "walk": "WALK", "bicycle": "BICYCLE"}
MAPS_MODE = {"drive": "driving", "transit": "transit", "walk": "walking", "bicycle": "bicycling"}
PRICE_LEVEL = {"PRICE_LEVEL_FREE": 0, "PRICE_LEVEL_INEXPENSIVE": 1, "PRICE_LEVEL_MODERATE": 2,
               "PRICE_LEVEL_EXPENSIVE": 3, "PRICE_LEVEL_VERY_EXPENSIVE": 4}


def tier(fields: tuple[str, ...]) -> str:
    """The price tier a field mask falls in: the highest tier of any field in it."""
    names = {f.removeprefix("places.").split(".")[0] for f in fields}
    if names & set(ENTERPRISE):
        return "enterprise"
    return "pro" if names & set(PRO) else "essentials"


class FindPlacesInput(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    near: Optional[str] = Field(None, max_length=200)        # a place name; ignored when coordinates are given
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    radius_m: int = Field(5000, ge=100, le=50000)
    open_now: bool = False
    max_results: int = Field(5, ge=1, le=10)
    language: Optional[str] = None
    region: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2}$")
    detail: Literal["full", "ids"] = "full"     # ids: id, position and address only (RESOLVE_FIELDS, Essentials)


class PlaceSummary(BaseModel):
    place_id: str
    name: str
    address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    primary_type: Optional[str] = None
    rating: Optional[float] = None
    rating_count: Optional[int] = None
    price_level: Optional[int] = None
    open_now: Optional[bool] = None
    maps_url: Optional[str] = None


class PlacesOutput(BaseModel):
    places: list[PlaceSummary] = []
    error: Optional[str] = None
    cost: Optional[Cost] = None


class PlaceDetails(PlaceSummary):
    weekday_hours: list[str] = []
    phone: Optional[str] = None
    website: Optional[str] = None


class PlaceDetailsOutput(BaseModel):
    place: Optional[PlaceDetails] = None
    error: Optional[str] = None
    cost: Optional[Cost] = None


class Waypoint(BaseModel):
    address: Optional[str] = Field(None, max_length=300)
    place_id: Optional[str] = None
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)

    @model_validator(mode="after")
    def _one(self) -> "Waypoint":
        given = [self.address is not None, self.place_id is not None,
                 self.latitude is not None and self.longitude is not None]
        if sum(given) != 1:
            raise ValueError("a waypoint is an address, a place_id, or latitude and longitude")
        if self.place_id is not None and not PLACE_ID.match(self.place_id):
            raise ValueError("not a place id")
        return self

    def body(self) -> dict:
        if self.place_id:
            return {"placeId": self.place_id}
        if self.address:
            return {"address": self.address}
        return {"location": {"latLng": {"latitude": self.latitude, "longitude": self.longitude}}}

    def query(self) -> str:
        return self.address or (f"{self.latitude},{self.longitude}" if self.latitude is not None else "")


class DirectionsInput(BaseModel):
    origin: Waypoint
    destination: Waypoint
    mode: Literal["drive", "transit", "walk", "bicycle"] = "drive"
    depart_at: Optional[datetime] = None
    units: Literal["metric", "imperial"] = "metric"
    language: Optional[str] = None


class TransitLeg(BaseModel):
    line: Optional[str] = None
    vehicle: Optional[str] = None
    board: Optional[str] = None
    alight: Optional[str] = None
    stops: Optional[int] = None


class DirectionsOutput(BaseModel):
    duration_s: Optional[int] = None
    distance_m: Optional[int] = None
    duration_text: Optional[str] = None
    distance_text: Optional[str] = None
    transit: list[TransitLeg] = []
    maps_url: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[Cost] = None


def _summary(p: dict, cls=PlaceSummary, **extra) -> PlaceSummary:
    loc = p.get("location") or {}
    return cls(place_id=p["id"], name=(p.get("displayName") or {}).get("text") or "",
               address=p.get("shortFormattedAddress") or p.get("formattedAddress"), latitude=loc.get("latitude"), longitude=loc.get("longitude"),
               primary_type=p.get("primaryType"), rating=p.get("rating"), rating_count=p.get("userRatingCount"),
               price_level=PRICE_LEVEL.get(p.get("priceLevel") or ""),
               open_now=(p.get("currentOpeningHours") or {}).get("openNow"), maps_url=p.get("googleMapsUri"), **extra)


def _seconds(value: object) -> Optional[int]:
    if isinstance(value, str) and value.endswith("s"):
        try:
            return int(float(value[:-1]))
        except ValueError:
            return None
    return None


class GoogleMaps:
    def __init__(self, config: dict, client: Optional[httpx.AsyncClient] = None, breaker: Optional[Breaker] = None):
        cfg = config or {}
        self.api_key = cfg.get("api_key") or ""
        self.timeout = float(cfg.get("timeout_s", 8.0))
        self.client = make_client(client)
        self.breaker = breaker or Breaker()

    def _headers(self, fields: tuple[str, ...]) -> dict:
        return {"X-Goog-Api-Key": self.api_key, "X-Goog-FieldMask": ",".join(fields),
                "Content-Type": "application/json"}

    async def find_places(self, inp: FindPlacesInput) -> PlacesOutput:
        if not self.api_key:
            return PlacesOutput(error="maps are not configured")
        near_coords = inp.latitude is not None and inp.longitude is not None
        text = inp.query if near_coords or not inp.near else f"{inp.query} near {inp.near}"
        body: dict = {"textQuery": text, "pageSize": inp.max_results}
        if near_coords:
            body["locationBias"] = {"circle": {"center": {"latitude": inp.latitude, "longitude": inp.longitude},
                                               "radius": float(inp.radius_m)}}
        if inp.open_now:
            body["openNow"] = True
        if inp.language:
            body["languageCode"] = inp.language
        if inp.region:
            body["regionCode"] = inp.region.upper()
        fields = RESOLVE_FIELDS if inp.detail == "ids" else TEXT_SEARCH_FIELDS
        cost = Cost(provider="google-maps", sku=f"text_search_{tier(fields)}")
        try:
            data = (await request(self.client, "POST", TEXT_SEARCH_URL, provider="google-places", timeout=self.timeout,
                                  breaker=self.breaker, json=body, headers=self._headers(fields))).json()
        except ProviderError as e:
            return PlacesOutput(error=str(e), cost=cost if e.status == 400 else None)
        except ValueError:
            return PlacesOutput(error="place search returned something unreadable", cost=cost)
        places = [_summary(p) for p in data.get("places") or [] if p.get("id")][: inp.max_results]
        return PlacesOutput(places=places, cost=cost)

    async def place_details(self, place_id: str, language: Optional[str] = None) -> PlaceDetailsOutput:
        if not self.api_key:
            return PlaceDetailsOutput(error="maps are not configured")
        if not PLACE_ID.match(place_id or ""):
            return PlaceDetailsOutput(error="not a place id")
        params = {"languageCode": language} if language else None
        cost = Cost(provider="google-maps", sku=f"place_details_{tier(DETAILS_FIELDS)}")
        try:
            p = (await request(self.client, "GET", DETAILS_URL.format(place_id=place_id), provider="google-places",
                               timeout=self.timeout, breaker=self.breaker, params=params,
                               headers=self._headers(DETAILS_FIELDS))).json()
        except ProviderError as e:
            return PlaceDetailsOutput(error="no such place" if e.status == 404 else str(e))
        except ValueError:
            return PlaceDetailsOutput(error="place details came back unreadable", cost=cost)
        if not p.get("id"):
            return PlaceDetailsOutput(error="no such place", cost=cost)
        place = _summary(p, PlaceDetails, weekday_hours=list((p.get("regularOpeningHours") or {}).get(
            "weekdayDescriptions") or []), phone=p.get("nationalPhoneNumber"), website=p.get("websiteUri"))
        return PlaceDetailsOutput(place=place, cost=cost)

    async def directions(self, inp: DirectionsInput) -> DirectionsOutput:
        if not self.api_key:
            return DirectionsOutput(error="maps are not configured")
        body: dict = {"origin": inp.origin.body(), "destination": inp.destination.body(),
                      "travelMode": TRAVEL_MODE[inp.mode], "units": inp.units.upper()}
        traffic = inp.mode == "drive"
        if traffic:
            body["routingPreference"] = "TRAFFIC_AWARE"
        if inp.depart_at is not None and inp.mode in ("drive", "transit"):
            body["departureTime"] = inp.depart_at.isoformat()
        if inp.language:
            body["languageCode"] = inp.language
        cost = Cost(provider="google-maps", sku="compute_routes_pro" if traffic else "compute_routes_essentials")
        try:
            data = (await request(self.client, "POST", ROUTES_URL, provider="google-routes", timeout=self.timeout,
                                  breaker=self.breaker, json=body, headers=self._headers(ROUTE_FIELDS))).json()
        except ProviderError as e:
            return DirectionsOutput(error=str(e))
        except ValueError:
            return DirectionsOutput(error="directions came back unreadable", cost=cost)
        routes = data.get("routes") or []
        if not routes:
            return DirectionsOutput(error="no route found", cost=cost)
        r = routes[0]
        loc = r.get("localizedValues") or {}
        transit = []
        for leg in r.get("legs") or []:
            for step in leg.get("steps") or []:
                td = step.get("transitDetails")
                if not td:
                    continue
                line = td.get("transitLine") or {}
                stops = td.get("stopDetails") or {}
                transit.append(TransitLeg(line=line.get("nameShort") or line.get("name"),
                                          vehicle=((line.get("vehicle") or {}).get("type") or "").lower() or None,
                                          board=(stops.get("departureStop") or {}).get("name"),
                                          alight=(stops.get("arrivalStop") or {}).get("name"),
                                          stops=td.get("stopCount")))
        params = {"api": "1", "origin": inp.origin.query(), "destination": inp.destination.query(),
                  "travelmode": MAPS_MODE[inp.mode]}
        if inp.origin.place_id:
            params["origin_place_id"] = inp.origin.place_id
        if inp.destination.place_id:
            params["destination_place_id"] = inp.destination.place_id
        return DirectionsOutput(duration_s=_seconds(r.get("duration")), distance_m=r.get("distanceMeters"),
                                duration_text=(loc.get("duration") or {}).get("text"),
                                distance_text=(loc.get("distance") or {}).get("text"), transit=transit,
                                maps_url="https://www.google.com/maps/dir/?" + urlencode(params), cost=cost)
