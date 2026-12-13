import json
import unicodedata
from dataclasses import dataclass
from datetime import datetime, time
from importlib.resources import files
from typing import Literal
from zoneinfo import ZoneInfo

LIMA = ZoneInfo("America/Lima")
CatalogStatus = Literal["current", "stale", "archived"]


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    unaccented = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(unaccented.split())


@dataclass(frozen=True)
class ServiceWindow:
    days: tuple[int, ...]
    start: time
    end: time

    def includes(self, departure: datetime) -> bool:
        day, local_time = departure.weekday(), departure.time()
        if self.end < self.start:
            return (day in self.days and local_time >= self.start) or (
                (day - 1) % 7 in self.days and local_time < self.end
            )
        return day in self.days and self.start <= local_time < self.end


@dataclass(frozen=True)
class Service:
    code: str
    name: str
    direction: str
    stops: tuple[str, ...]
    schedule: tuple[ServiceWindow, ...]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Catalog:
    stations: dict[str, str]
    aliases: dict[str, str]
    services: tuple[Service, ...]

    def resolve_station(self, query: str) -> str | None:
        return self.aliases.get(normalize(query).removeprefix("estacion "))

    def search_stations(self, query: str) -> list[str]:
        search_term = normalize(query).removeprefix("estacion ")
        matches = {
            self.stations[station_id]
            for alias, station_id in self.aliases.items()
            if search_term in alias
        }
        return sorted(matches, key=normalize)


def load_seed_data() -> dict:
    path = files("metrolima_mcp").joinpath("data", "trunk_network.json")
    return json.loads(path.read_text(encoding="utf-8"))


def load_catalog(data: dict | None = None) -> Catalog:
    if data is None:
        data = load_seed_data()
    stations = {item["id"]: item["name"] for item in data["stations"]}
    if not stations or len(stations) != len(data["stations"]):
        raise ValueError("The catalog requires stations with unique IDs.")
    aliases = {
        normalize(name).removeprefix("estacion "): item["id"]
        for item in data["stations"]
        for name in (item["id"], item["name"], *item.get("aliases", ()))
    }
    services = tuple(
        Service(
            code=item["code"],
            name=item["name"],
            direction=item["direction"],
            stops=tuple(item["stops"]),
            schedule=tuple(
                ServiceWindow(tuple(days), time.fromisoformat(start), time.fromisoformat(end))
                for days, start, end in item["schedule"]
            ),
            sources=tuple(item["sources"]),
        )
        for item in data["services"]
    )
    if not services or len({(s.code, s.direction) for s in services}) != len(services):
        raise ValueError("The catalog requires unique service and direction pairs.")
    for service in services:
        if len(service.stops) < 2 or len(set(service.stops)) != len(service.stops):
            raise ValueError(f"{service.code} has an incomplete stop list or duplicate stops.")
        if set(service.stops).difference(stations):
            raise ValueError(f"{service.code} references stations outside the catalog.")
        if not service.schedule or any(
            not window.days or set(window.days).difference(range(7)) or window.start == window.end
            for window in service.schedule
        ):
            raise ValueError(f"{service.code} has invalid service windows.")
    return Catalog(stations, aliases, services)
