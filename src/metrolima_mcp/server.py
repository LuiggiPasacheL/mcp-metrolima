import os
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from .catalog import LIMA, CatalogStatus, normalize
from .planner import Itinerary, Leg, TripPlan, plan_trip as build_trip_plan
from .scraper import ROUTE_PAGE_PATH, SITE_URL, SPECIAL_ROUTES
from .storage import CatalogVersion, get_catalog, get_database_path

SPANISH_WEEKDAYS = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
SPECIAL_ROUTE_LINKS = {
    code: f"{SITE_URL}/metropolitano/{slug}/" for slug, (_, code, _) in SPECIAL_ROUTES.items()
}

mcp = MCPServer(
    "Metropolitano de Lima",
    instructions=(
        "Plan trips between stations in the catalog and present the options in the returned order. "
        "Respond to travelers in Spanish and preserve published station and service names. "
        "If a traveler provides an address or landmark, ask for the corresponding station. "
        "Explain that operating windows are published for the service and that passage at a "
        "particular station needs confirmation. Mention when the catalog status is stale or archived."
        " For each leg, give the boarding station, service, direction, terminus and alighting station."
        " Use only the route links provided in the leg's sources. Present legs without a route link as plain text."
        " If requested, present excluded_by_schedule separately and identify the legs with no active operating window."
        " Use refresh_catalog when the user explicitly asks to refresh the data. "
        " Report whether the download succeeded before using the returned catalog version."
    ),
)


def _parse_local_date(value: str, today: date) -> date:
    text = normalize(value)
    if text == "hoy":
        return today
    if text == "manana":
        return today + timedelta(days=1)
    if text in SPANISH_WEEKDAYS:
        return today + timedelta(days=(SPANISH_WEEKDAYS.index(text) - today.weekday()) % 7)

    try:
        parsed_date = date.fromisoformat(text)
    except ValueError:
        parsed_date = None
    if parsed_date is None or parsed_date.isoformat() != text:
        raise ToolError("Usa AAAA-MM-DD, hoy, mañana o un día de la semana.")
    return parsed_date


def _catalog_version(now: datetime, use_archived_data: bool) -> CatalogVersion:
    version = get_catalog(
        get_database_path(), now, use_archived_data,
        refresh=os.environ.get("METROLIMA_OFFLINE") != "1",
    )
    if version is None:
        raise ToolError("Todavía no hay una versión anterior archivada del catálogo.")
    return version


@mcp.tool()
def search_stations(query: str = "", use_archived_data: bool = False) -> list[str]:
    """Find stations by name. Set use_archived_data to search the most recent archived catalog."""
    return _catalog_version(datetime.now(LIMA), use_archived_data).catalog.search_stations(query)


@dataclass(frozen=True)
class RefreshResult:
    status: str
    message: str
    catalog_version: int
    catalog_captured_at: str | None
    catalog_status: CatalogStatus


@mcp.tool()
def refresh_catalog() -> RefreshResult:
    """Download and validate the transit catalog now. Use when the user asks to refresh the data."""
    online = os.environ.get("METROLIMA_OFFLINE") != "1"
    version = get_catalog(get_database_path(), datetime.now(LIMA), refresh=online, force_refresh=online)
    assert version is not None
    status = (version.refresh_status or "deferred") if online else "offline"
    messages = {
        "updated": "Se descargó y guardó una nueva versión del catálogo.",
        "failed": "Falló la actualización. Se conserva el último catálogo disponible.",
        "deferred": "Ya hubo un intento reciente de actualización. Se conserva el catálogo disponible.",
        "offline": "El servidor está en modo sin conexión. Se conserva el catálogo local.",
    }
    return RefreshResult(status, messages[status], version.id, version.captured_at, version.status)


def _route_links(leg: Leg) -> tuple[str, ...]:
    links = tuple(dict.fromkeys(
        url for url in leg.sources
        if url.startswith(SITE_URL) and ROUTE_PAGE_PATH.fullmatch(url.removeprefix(SITE_URL))
    ))
    if not links and leg.service_code in SPECIAL_ROUTE_LINKS:
        return (SPECIAL_ROUTE_LINKS[leg.service_code],)
    return links


def _with_route_links(options: list[Itinerary]) -> list[Itinerary]:
    return [
        replace(option, legs=tuple(replace(leg, sources=_route_links(leg)) for leg in option.legs))
        for option in options
    ]


@mcp.tool()
def plan_trip(
    origin: str, destination: str, date: str | None = None, time: str | None = None,
    use_archived_data: bool = False,
    include_schedule_exclusions: bool = False,
) -> TripPlan:
    """Recommend up to three itineraries based on published service windows.

    Args:
        origin: Boarding station name, recognized alias, or catalog ID, for example Naranjal.
        destination: Destination station name, recognized alias, or catalog ID, for example Estación Central.
        date: YYYY-MM-DD, hoy, mañana, or a Spanish weekday including today. Defaults to today in Lima.
        time: Local time in Lima in 24-hour HH:MM format. Defaults to the current time in Lima.
        use_archived_data: Use the latest archived catalog without requesting web pages.
        include_schedule_exclusions: Include itineraries excluded because a leg is outside its operating window.
    """
    now = datetime.now(LIMA)
    departure_date = now.date() if date is None else _parse_local_date(date, now.date())
    departure_time = now.time() if time is None else _parse_local_time(time)
    version = _catalog_version(now, use_archived_data)
    plan = build_trip_plan(
        version.catalog, origin, destination, datetime.combine(departure_date, departure_time, tzinfo=LIMA),
        include_schedule_exclusions=include_schedule_exclusions,
    )
    return replace(
        plan,
        options=_with_route_links(plan.options),
        excluded_by_schedule=(
            _with_route_links(plan.excluded_by_schedule) if plan.excluded_by_schedule is not None else None
        ),
        catalog_version=version.id,
        catalog_captured_at=version.captured_at,
        catalog_status=version.status,
    )


def _parse_local_time(value: str) -> time:
    text = value.strip()
    try:
        parsed_time = time.fromisoformat(text)
    except ValueError:
        parsed_time = None
    if (
        parsed_time is None
        or parsed_time.tzinfo is not None
        or parsed_time.isoformat(timespec="minutes") != text
    ):
        raise ToolError("Usa una hora de Lima en formato HH:MM, por ejemplo 07:30.")
    return parsed_time


def main() -> None:
    transport = os.environ.get("TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run(transport="stdio")
        return
    if transport not in {"http", "streamable-http"}:
        raise SystemExit("TRANSPORT must be stdio, http, or streamable-http.")

    try:
        port = int(os.environ.get("PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("PORT must be an integer between 1 and 65535.") from None

    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    for value in os.environ.get("METROLIMA_ALLOWED_HOSTS", "").split(","):
        if host := value.strip():
            allowed_hosts.append(host)
    mcp.run(
        transport="streamable-http",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=port,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"http://{host}" for host in allowed_hosts],
        ),
    )


if __name__ == "__main__":
    main()
