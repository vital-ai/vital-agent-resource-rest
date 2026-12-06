"""Open-Meteo: forecasts and geocoding (place name -> coordinates and time zone).

With an ``api_key`` (the commercial plan, which chat.ai needs: the free API is for non-commercial use only) calls go
to the customer hosts with ``apikey``; without one, to the free hosts (local development only).

    om = OpenMeteo({"api_key": key})
    places = await om.geocode("Lisbon", country="PT")
    out = await om.forecast(WeatherInput(latitude=38.72, longitude=-9.14, days=3, units="metric"))

Weather data is CC BY 4.0: a card that shows it credits Open-Meteo.
"""

from __future__ import annotations

from typing import Literal, Optional

import httpx
from pydantic import BaseModel, Field

from vital_agent_resource_tools.http import Breaker, Cost, ProviderError, make_client, request

FREE = {"forecast": "https://api.open-meteo.com/v1/forecast",
        "geocode": "https://geocoding-api.open-meteo.com/v1/search"}
CUSTOMER = {"forecast": "https://customer-api.open-meteo.com/v1/forecast",
            "geocode": "https://customer-geocoding-api.open-meteo.com/v1/search"}       # [verify with the plan]

CURRENT = "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,precipitation"
DAILY = ("weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,"
         "wind_speed_10m_max")

#: WMO weather interpretation codes, as Open-Meteo documents them
CONDITIONS = {
    0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "heavy freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "heavy freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with heavy hail",
}


def condition(code: Optional[int]) -> str:
    return CONDITIONS.get(code, "unknown") if code is not None else "unknown"


class Place(BaseModel):
    name: str
    region: Optional[str] = None
    country: Optional[str] = None
    country_code: Optional[str] = None
    latitude: float
    longitude: float
    time_zone: Optional[str] = None


class GeocodeOutput(BaseModel):
    places: list[Place] = []
    error: Optional[str] = None
    cost: Optional[Cost] = None


class WeatherInput(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    days: int = Field(1, ge=1, le=7)
    units: Literal["metric", "imperial"] = "metric"


class Current(BaseModel):
    temperature: Optional[float] = None
    feels_like: Optional[float] = None
    condition: str
    code: Optional[int] = None
    wind: Optional[float] = None
    precipitation: Optional[float] = None


class Day(BaseModel):
    date: str
    condition: str
    code: Optional[int] = None
    high: Optional[float] = None
    low: Optional[float] = None
    precipitation_chance: Optional[int] = None
    precipitation: Optional[float] = None
    wind_max: Optional[float] = None


class WeatherOutput(BaseModel):
    current: Optional[Current] = None
    days: list[Day] = []
    units: dict[str, str] = {}               # temperature, wind, precipitation
    time_zone: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[Cost] = None


def _at(values: list, i: int):
    return values[i] if isinstance(values, list) and i < len(values) else None


class OpenMeteo:
    def __init__(self, config: dict, client: Optional[httpx.AsyncClient] = None, breaker: Optional[Breaker] = None):
        cfg = config or {}
        self.api_key = cfg.get("api_key") or ""
        self.urls = CUSTOMER if self.api_key else FREE
        self.timeout = float(cfg.get("timeout_s", 8.0))
        self.client = make_client(client)
        self.breaker = breaker or Breaker()

    def _params(self, params: dict) -> dict:
        return {**params, "apikey": self.api_key} if self.api_key else params

    async def geocode(self, name: str, country: Optional[str] = None, language: str = "en", count: int = 5) -> GeocodeOutput:
        name = " ".join((name or "").split())[:200]
        if not name:
            return GeocodeOutput(error="no place name")
        params = {"name": name, "count": max(1, min(count, 10)), "language": (language or "en").split("-")[0],
                  "format": "json"}
        if country and len(country) == 2:
            params["countryCode"] = country.upper()
        try:
            data = (await request(self.client, "GET", self.urls["geocode"], provider="open-meteo",
                                  timeout=self.timeout, breaker=self.breaker, params=self._params(params))).json()
        except ProviderError as e:
            return GeocodeOutput(error=str(e))
        except ValueError:
            return GeocodeOutput(error="geocoding returned something unreadable")
        places = [Place(name=r["name"], region=r.get("admin1"), country=r.get("country"),
                        country_code=r.get("country_code"), latitude=r["latitude"], longitude=r["longitude"],
                        time_zone=r.get("timezone"))
                  for r in data.get("results") or [] if r.get("name") and "latitude" in r and "longitude" in r]
        return GeocodeOutput(places=places, cost=Cost(provider="open-meteo", sku="geocode"))

    async def forecast(self, inp: WeatherInput) -> WeatherOutput:
        imperial = inp.units == "imperial"
        params = {"latitude": round(inp.latitude, 3), "longitude": round(inp.longitude, 3), "current": CURRENT,
                  "daily": DAILY, "forecast_days": inp.days, "timezone": "auto"}
        if imperial:
            params.update(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch")
        try:
            data = (await request(self.client, "GET", self.urls["forecast"], provider="open-meteo",
                                  timeout=self.timeout, breaker=self.breaker, params=self._params(params))).json()
        except ProviderError as e:
            return WeatherOutput(error=str(e))
        except ValueError:
            return WeatherOutput(error="the forecast came back unreadable")
        cur = data.get("current") or {}
        current = Current(temperature=cur.get("temperature_2m"), feels_like=cur.get("apparent_temperature"),
                          condition=condition(cur.get("weather_code")), code=cur.get("weather_code"),
                          wind=cur.get("wind_speed_10m"), precipitation=cur.get("precipitation")) if cur else None
        d = data.get("daily") or {}
        days = [Day(date=t, condition=condition(_at(d.get("weather_code"), i)), code=_at(d.get("weather_code"), i),
                    high=_at(d.get("temperature_2m_max"), i), low=_at(d.get("temperature_2m_min"), i),
                    precipitation_chance=_at(d.get("precipitation_probability_max"), i),
                    precipitation=_at(d.get("precipitation_sum"), i), wind_max=_at(d.get("wind_speed_10m_max"), i))
                for i, t in enumerate(d.get("time") or [])]
        units = ({"temperature": "°F", "wind": "mph", "precipitation": "in"} if imperial
                 else {"temperature": "°C", "wind": "km/h", "precipitation": "mm"})
        return WeatherOutput(current=current, days=days, units=units, time_zone=data.get("timezone"),
                             cost=Cost(provider="open-meteo", sku="forecast"))
