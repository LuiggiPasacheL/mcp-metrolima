from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .catalog import LIMA, Catalog, CatalogStatus, Service, ServiceWindow

RANKING_CRITERIA = "Menos transbordos y luego menos paradas."
SCHEDULE_NOTE = (
    "Red troncal y horarios semanales por servicio. La franja se evalúa a la hora "
    "consultada para todos los tramos. Confirma el paso por tu estación y la conexión, "
    "especialmente cerca del cierre o en feriados."
)


@dataclass(frozen=True)
class Leg:
    service_code: str
    service_name: str
    direction: str
    terminus: str
    board_at: str
    alight_at: str
    stop_count: int
    service_start: str | None
    service_end: str | None
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Itinerary:
    legs: tuple[Leg, ...]
    transfer_count: int
    stop_count: int

    @property
    def sort_key(self) -> tuple[int, int, tuple[tuple[str, str, str], ...]]:
        return (
            self.transfer_count,
            self.stop_count,
            tuple((leg.service_code, leg.direction, leg.alight_at) for leg in self.legs),
        )


@dataclass(frozen=True)
class TripPlan:
    status: Literal["ok", "no_options", "same_station", "unknown_station"]
    origin: str
    destination: str
    departure: str
    message: str
    options: list[Itinerary] = field(default_factory=list)
    ranking_criteria: str = RANKING_CRITERIA
    schedule_note: str = SCHEDULE_NOTE
    catalog_version: int | None = None
    catalog_captured_at: str | None = None
    catalog_status: CatalogStatus | None = None
    excluded_by_schedule: list[Itinerary] | None = None


def _build_leg(
    catalog: Catalog, service: Service, window: ServiceWindow | None, start: int, end: int
) -> Leg:
    return Leg(
        service_code=service.code,
        service_name=service.name,
        direction=service.direction,
        terminus=catalog.stations[service.stops[-1]],
        board_at=catalog.stations[service.stops[start]],
        alight_at=catalog.stations[service.stops[end]],
        stop_count=end - start,
        service_start=window.start.strftime("%H:%M") if window else None,
        service_end=window.end.strftime("%H:%M") if window else None,
        sources=service.sources,
    )


def _itineraries(
    catalog: Catalog, origin: str, destination: str,
    services: list[tuple[Service, ServiceWindow | None]],
) -> Iterator[Itinerary]:
    boardings = defaultdict(list)
    for service, window in services:
        for index, station in enumerate(service.stops):
            boardings[station].append((service, window, index))

    # Each edge is one bus ride to any later stop on the same service.
    # Search backwards to find how many rides a station needs to reach the destination.
    rides_left = {destination: 0}
    queue = deque([destination])
    while queue:
        station = queue.popleft()
        for service, _, index in boardings[station]:
            for previous in service.stops[:index]:
                if previous not in rides_left:
                    rides_left[previous] = rides_left[station] + 1
                    queue.append(previous)
    if origin not in rides_left:
        return

    def visit(station: str, budget: int, legs: tuple[Leg, ...], visited: set[str]) -> Iterator[Itinerary]:
        for service, window, start in boardings[station]:
            if legs and (legs[-1].service_code, legs[-1].direction) == (service.code, service.direction):
                continue
            seen = visited.copy()
            for end in range(start + 1, len(service.stops)):
                stop = service.stops[end]
                if stop in seen:
                    break
                seen.add(stop)
                if rides_left.get(stop, budget) >= budget:
                    continue
                path = (*legs, _build_leg(catalog, service, window, start, end))
                if stop == destination:
                    yield Itinerary(path, len(path) - 1, sum(leg.stop_count for leg in path))
                    break
                yield from visit(stop, budget - 1, path, seen)

    # A one-transfer express can still save stops over a direct bus.
    yield from visit(origin, max(2, rides_left[origin]), (), {origin})


def plan_trip(
    catalog: Catalog, origin: str, destination: str, departure: datetime,
    include_schedule_exclusions: bool = False,
) -> TripPlan:
    if departure.tzinfo is None:
        departure = departure.replace(tzinfo=LIMA)
    departure = departure.astimezone(LIMA)
    departure_time = departure.isoformat(timespec="minutes")
    exclusions = [] if include_schedule_exclusions else None
    origin_id = catalog.resolve_station(origin)
    destination_id = catalog.resolve_station(destination)
    if origin_id is None or destination_id is None:
        missing_stations = [
            name for name, station_id in ((origin, origin_id), (destination, destination_id))
            if station_id is None
        ]
        return TripPlan(
            "unknown_station", origin, destination, departure_time,
            f"Estaciones fuera del catálogo: {', '.join(missing_stations)}. Busca por nombre de estación.",
            excluded_by_schedule=exclusions,
        )

    origin = catalog.stations[origin_id]
    destination = catalog.stations[destination_id]
    if origin_id == destination_id:
        return TripPlan(
            "same_station", origin, destination, departure_time, "Ya estás en la estación de destino.",
            excluded_by_schedule=exclusions,
        )

    services = [
        (service, next((w for w in service.schedule if w.includes(departure)), None))
        for service in catalog.services
    ]
    active = [(service, window) for service, window in services if window is not None]
    options = sorted(_itineraries(catalog, origin_id, destination_id, active), key=lambda item: item.sort_key)
    if exclusions is not None and len(active) < len(services):
        excluded_by_services = {}
        for option in _itineraries(catalog, origin_id, destination_id, services):
            if any(leg.service_start is None for leg in option.legs):
                key = tuple((leg.service_code, leg.direction) for leg in option.legs)
                previous = excluded_by_services.get(key)
                if previous is None or option.sort_key < previous.sort_key:
                    excluded_by_services[key] = option
        exclusions.extend(sorted(excluded_by_services.values(), key=lambda item: item.sort_key))

    if not options:
        return TripPlan(
            "no_options", origin, destination, departure_time,
            "El catálogo no ofrece itinerarios para esas estaciones a la hora consultada.",
            excluded_by_schedule=exclusions,
        )

    best_direct_stop_count = options[0].stop_count if options[0].transfer_count == 0 else float("inf")
    recommendations = []
    service_combinations = set()
    for option in options:
        if option.transfer_count and option.stop_count >= best_direct_stop_count:
            continue
        services = tuple(leg.service_code for leg in option.legs)
        if services in service_combinations:
            continue
        service_combinations.add(services)
        recommendations.append(option)
        if len(recommendations) == 3:
            break

    return TripPlan(
        "ok", origin, destination, departure_time, "Itinerarios según los horarios publicados.",
        recommendations, excluded_by_schedule=exclusions,
    )
