from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .catalog import LIMA, Catalog, CatalogStatus, Service, ServiceWindow

RANKING_CRITERIA = "Menos transbordos y luego menos paradas."
SCHEDULE_NOTE = (
    "Cobertura parcial y horarios semanales por servicio. La franja se evalúa a la hora "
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

    candidate_services = []
    for service in catalog.services:
        window = next((window for window in service.schedule if window.includes(departure)), None)
        if window is not None or include_schedule_exclusions:
            positions = {station: index for index, station in enumerate(service.stops)}
            candidate_services.append((service, window, positions))

    options = []
    for first, first_window, first_positions in candidate_services:
        start = first_positions.get(origin_id)
        if start is None:
            continue
        end = first_positions.get(destination_id)
        if end is not None and start < end:
            direct_leg = _build_leg(catalog, first, first_window, start, end)
            options.append(Itinerary((direct_leg,), 0, direct_leg.stop_count))

        for second, second_window, second_positions in candidate_services:
            second_end = second_positions.get(destination_id)
            if first.code == second.code or second_end is None:
                continue

            for first_transfer in range(start + 1, len(first.stops)):
                transfer_station = first.stops[first_transfer]
                if transfer_station == destination_id:
                    break
                second_transfer = second_positions.get(transfer_station)
                if second_transfer is None or second_transfer >= second_end:
                    continue
                visited = first.stops[start:first_transfer]
                remaining = second.stops[second_transfer + 1 : second_end + 1]
                if set(visited).intersection(remaining):
                    continue
                first_leg = _build_leg(catalog, first, first_window, start, first_transfer)
                second_leg = _build_leg(catalog, second, second_window, second_transfer, second_end)
                options.append(
                    Itinerary((first_leg, second_leg), 1, first_leg.stop_count + second_leg.stop_count)
                )

    options.sort(key=lambda option: option.sort_key)
    if exclusions is not None:
        excluded_by_services = {}
        available = []
        for option in options:
            if all(leg.service_start is not None for leg in option.legs):
                available.append(option)
            else:
                key = tuple((leg.service_code, leg.direction) for leg in option.legs)
                excluded_by_services.setdefault(key, option)
        exclusions.extend(excluded_by_services.values())
        options = available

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
