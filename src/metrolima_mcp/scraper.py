"""Extract ordered stops and weekly operating windows from MetroLima.info."""

import json
import re
from collections.abc import Callable
from datetime import time
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from .catalog import load_catalog, load_seed_data, normalize

SITE_URL = "https://metrolima.info"
USER_AGENT = "MetrolimaMCP"
SCHEDULE_URL = f"{SITE_URL}/metropolitano/horario/"
DIRECTORY_URL = f"{SITE_URL}/metropolitano/rutas/"
ROUTE_PAGE_PATH = re.compile(r"/metropolitano/(ruta-[a-z]|expreso-[0-9]+|super-expreso(?:-norte)?|lechucero)/")
SPECIAL_ROUTES = {
    "super-expreso": ("sx-super-expreso", "SX", "Súper Expreso"),
    "super-expreso-norte": ("sxn-super-expreso-norte", "SXN", "Súper Expreso Norte"),
    "lechucero": ("lechucero", "L", "Lechucero"),
}
LECHUCERO_SOURCE = "https://www.gob.pe/institucion/atu/noticias/1270249-servicio-lechucero-del-metropolitano-supera-los-123-000-viajes-este-2025"
SXN_NORTH_SOURCE = "https://www.gob.pe/institucion/atu/noticias/1080993-desde-este-28-de-diciembre-el-superexpreso-norte-tendra-nuevas-paradas-en-estaciones-del-centro-de-lima"
SX_SOURCE = "https://www.gob.pe/institucion/atu/noticias/945845-fusion-de-superexpreso-se-incrementaron-los-viajes-de-17-a-29-en-hora-punta-y-se-redujo-el-tiempo-en-estaciones-por-las-mananas"
STATION_ALIASES = {"2 de mayo": "dos-de-mayo", "dos de mayo": "dos-de-mayo"}
SOUTHBOUND = "ida"
NORTHBOUND = "vuelta"
DIRECTION_LABELS = {SOUTHBOUND: "Norte → Sur", NORTHBOUND: "Sur → Norte"}
SCHEDULE_HEADINGS = {SOUTHBOUND: "sentido sur", NORTHBOUND: "sentido norte"}
DAY_GROUPS = {"lunes a viernes": [0, 1, 2, 3, 4], "sabados": [5], "domingos": [6]}


def fetch_text(url: str) -> str:
    request = Request(url, headers={"User-Agent": f"{USER_AGENT}/0.1"})
    with urlopen(request, timeout=8) as response:
        if response.geturl() != url:
            raise ValueError(f"Unexpected redirect while fetching {url}.")
        limit = 2_000_000
        content = response.read(limit + 1)
        if len(content) > limit:
            raise ValueError(f"Response exceeds the size limit at {url}.")
        return content.decode("utf-8")


class RouteDirectoryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.routes: dict[str, tuple[str, str, str]] = {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        match = ROUTE_PAGE_PATH.fullmatch(href)
        if not match:
            return
        slug = match[1]
        if slug.startswith("ruta-"):
            code = slug[-1].upper()
            key, name = f"regular-{slug[-1]}", f"Ruta {code}"
        elif slug.startswith("expreso-"):
            number = slug.split("-")[1]
            key, code, name = slug, f"EX{number}", f"Expreso {number}"
        else:
            key, code, name = SPECIAL_ROUTES[slug]
        self.routes[key] = (slug, code, name)


class StopListParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stops: dict[str, list[str]] = {}
        self.map_counts: dict[str, int] = {}
        self.labels: dict[str, str] = {}
        self.direction: str | None = None
        self.stop_text: list[str] | None = None
        self.button: str | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        direction = attributes.get("data-sentido-list")
        button = attributes.get("data-sentido-btn")
        if tag == "button" and button in DIRECTION_LABELS:
            self.button = button
            self.labels[button] = ""
        elif tag == "ol" and direction in DIRECTION_LABELS:
            if direction in self.stops:
                raise ValueError("Duplicate stop list.")
            self.direction = direction
            self.stops[direction] = []
        elif tag == "li" and self.direction:
            self.stop_text = []
        elif "data-mapa-ruta" in attributes and attributes.get("data-mode") == "toggle":
            if self.map_counts:
                raise ValueError("Duplicate route map.")
            for direction in DIRECTION_LABELS:
                coordinates = json.loads(attributes.get(f"data-{direction}") or "null")
                if not isinstance(coordinates, list):
                    raise ValueError("The route map is missing stops.")
                self.map_counts[direction] = len(coordinates)

    def handle_data(self, data):
        if self.button is not None:
            self.labels[self.button] += data
        if self.stop_text is not None and data.strip():
            self.stop_text.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "button":
            self.button = None
        elif tag == "li" and self.direction and self.stop_text is not None:
            stops = self.stops[self.direction]
            text = " ".join(self.stop_text).removesuffix("↗").strip()
            number, _, name = text.partition(" ")
            if number != str(len(stops) + 1) or not name:
                raise ValueError("Incomplete numbering in a stop list.")
            stops.append(name)
            self.stop_text = None
        elif tag == "ol":
            self.direction = None


class ScheduleTableParser(HTMLParser):
    def __init__(self, route_keys: set[str]) -> None:
        super().__init__()
        self.route_keys = route_keys
        self.listed_routes: set[str] = set()
        self.tables: dict[tuple[str, str], list[list[str]]] = {}
        self.route: str | None = None
        self.direction: str | None = None
        self.text: list[str] | None = None
        self.rows: list[list[str]] | None = None
        self.row: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "h4":
            self.route = dict(attrs).get("id")
            if self.route and (
                re.fullmatch(r"regular-[a-z]|expreso-[0-9]+", self.route)
                or self.route in {key for key, _, _ in SPECIAL_ROUTES.values()}
            ):
                self.listed_routes.add(self.route)
            self.direction = None
        elif tag == "h5" and self.route in self.route_keys:
            self.text = []
        elif tag == "table" and self.route in self.route_keys and self.direction:
            key = (self.route, self.direction)
            if key in self.tables:
                raise ValueError("Duplicate schedule table.")
            self.rows = self.tables[key] = []
        elif tag == "tr" and self.rows is not None:
            self.row = []
        elif tag == "td" and self.rows is not None:
            self.text = []

    def handle_data(self, data):
        if self.text is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "h5" and self.text is not None:
            self.direction = normalize("".join(self.text))
            self.text = None
        elif tag == "td" and self.text is not None:
            self.row.append(normalize("".join(self.text)))
            self.text = None
        elif tag == "tr" and self.rows is not None and self.row:
            self.rows.append(self.row)
        elif tag == "table":
            self.rows = None
            self.direction = None


def _parse_windows(rows: list[list[str]]) -> list:
    seen_days: set[int] = set()
    closed_days: set[int] = set()
    operating_days: set[int] = set()
    windows = []
    for row in rows:
        if len(row) != 4 or row[0] not in DAY_GROUPS:
            raise ValueError("Unrecognized schedule row.")
        day_group, start, end, status = row
        days = DAY_GROUPS[day_group]
        seen_days.update(days)
        if status == "no opera" and (start, end) == ("--:--", "--:--"):
            if (closed_days | operating_days).intersection(days):
                raise ValueError("The schedule contains conflicting closed days.")
            closed_days.update(days)
            continue
        if (
            status != "operando"
            or not re.fullmatch(r"[0-9]{2}:[0-9]{2} [0-9]{2}:[0-9]{2}", f"{start} {end}")
            or time.fromisoformat(start) == time.fromisoformat(end)
        ):
            raise ValueError("Invalid operating window.")
        if closed_days.intersection(days):
            raise ValueError("The schedule contains conflicting closed days.")
        operating_days.update(days)
        windows.append([days, start, end])

    if seen_days != set(range(7)):
        raise ValueError("The schedule does not cover the full week.")
    intervals: list[list[tuple[str, str]]] = [[] for _ in range(7)]
    for days, start, end in windows:
        for day in days:
            if end < start:
                intervals[day].append((start, "24:00"))
                if end != "00:00":
                    intervals[(day + 1) % 7].append(("00:00", end))
            else:
                intervals[day].append((start, end))
    for day_intervals in intervals:
        day_intervals.sort()
        if any(first[1] > second[0] for first, second in zip(day_intervals, day_intervals[1:])):
            raise ValueError("The schedule contains overlapping operating windows.")
    return sorted(windows)


def _windows_by_day(windows: list) -> dict:
    return {
        day: sorted((start, end) for days, start, end in windows if day in days)
        for day in range(7)
    }


def _reconcile_ex1(stop_sequences: dict, windows: dict, reference: dict) -> None:
    # MetroLima swaps EX1's schedule labels and lists 28 de Julio in both directions.
    # The seed catalog records the ATU's published schedule and direction for that stop.
    expected = {key: _windows_by_day(service["schedule"]) for key, service in reference.items()}
    published = {key: _windows_by_day(schedule) for key, schedule in windows.items()}
    swapped = {SOUTHBOUND: expected[NORTHBOUND], NORTHBOUND: expected[SOUTHBOUND]}
    if published == swapped:
        windows[SOUTHBOUND], windows[NORTHBOUND] = windows[NORTHBOUND], windows[SOUTHBOUND]
    elif published != expected:
        raise ValueError("The EX1 schedule changed. Verify the direction with the ATU.")

    northbound_stops = stop_sequences[NORTHBOUND]
    if "28-de-julio" in northbound_stops:
        corrected = [stop for stop in northbound_stops if stop != "28-de-julio"]
        if corrected != reference[NORTHBOUND]["stops"] or northbound_stops.count("28-de-julio") != 1:
            raise ValueError("The northbound EX1 stop list changed. Verify it with the ATU.")
        stop_sequences[NORTHBOUND] = corrected


def scrape_catalog(previous_data: dict, fetch: Callable[[str], str] = fetch_text) -> dict:
    robots = RobotFileParser()
    robots_text = fetch(f"{SITE_URL}/robots.txt")
    if not re.search(r"(?im)^\s*user-agent\s*:", robots_text):
        raise ValueError("Could not parse robots.txt.")
    robots.parse(robots_text.splitlines())
    if not robots.can_fetch(USER_AGENT, DIRECTORY_URL):
        raise ValueError("robots.txt restricts access to the route directory.")
    directory = RouteDirectoryParser()
    directory.feed(fetch(DIRECTORY_URL))
    directory.close()
    routes = directory.routes
    if not routes:
        raise ValueError("No trunk services were found in the route directory.")
    urls = {key: f"{SITE_URL}/metropolitano/{slug}/" for key, (slug, _, _) in routes.items()}
    if any(not robots.can_fetch(USER_AGENT, url) for url in (SCHEDULE_URL, *urls.values())):
        raise ValueError("robots.txt restricts access to the required pages.")

    schedule_parser = ScheduleTableParser(set(routes))
    schedule_parser.feed(fetch(SCHEDULE_URL))
    schedule_parser.close()
    if (set(routes) - {"lechucero"}) != (schedule_parser.listed_routes - {"lechucero"}):
        raise ValueError("The route directory and the schedule list different trunk services.")
    catalog = load_catalog(previous_data)
    station_records = {row["id"]: row for row in previous_data["stations"]}
    seed = load_seed_data()
    ex1_reference = {
        key: service
        for key, direction in DIRECTION_LABELS.items()
        for service in seed["services"]
        if service["code"] == "EX1" and service["direction"] == direction
    }
    sxn_southbound = next(
        service for service in seed["services"]
        if service["code"] == "SXN" and service["direction"] == DIRECTION_LABELS[SOUTHBOUND]
    )
    sx_reference = {
        direction: service for direction, label in DIRECTION_LABELS.items()
        for service in seed["services"] if (service["code"], service["direction"]) == ("SX", label)
    }
    services = []
    used_stations = set()
    for key, (_, code, name) in routes.items():
        stop_parser = StopListParser()
        stop_parser.feed(fetch(urls[key]))
        stop_parser.close()
        if {direction: text.strip() for direction, text in stop_parser.labels.items()} != DIRECTION_LABELS:
            raise ValueError(f"The direction labels changed for {code}.")
        if set(stop_parser.stops) != set(DIRECTION_LABELS) or {
            direction: len(stops) for direction, stops in stop_parser.stops.items()
        } != stop_parser.map_counts:
            raise ValueError(f"The stop lists and route map for {code} are incomplete or disagree.")

        stop_sequences = {}
        windows = {}
        for direction, stops in stop_parser.stops.items():
            rows = schedule_parser.tables.get((key, SCHEDULE_HEADINGS[direction]))
            windows[direction] = _parse_windows(rows) if rows is not None else []
            # Some fiches show an inverse stop list without a directional timetable.
            # Use the published directional hours, with documented exceptions below.
            if code == "L":
                windows[direction] = [[[4, 5], "23:30", "04:00"]]
            elif code == "SXN":
                if direction == SOUTHBOUND:
                    # The route page summarizes the hours and omits the ATU's intermediate stops.
                    windows[direction] = sxn_southbound["schedule"]
                else:
                    windows[direction] = [[[0, 1, 2, 3, 4], "05:30", "10:00"], *windows[direction]]
            elif code == "SX":
                # The timetable can label the morning service northbound.
                morning = sx_reference[SOUTHBOUND]["schedule"]
                if rows is None or (direction == NORTHBOUND and _windows_by_day(windows[direction]) == _windows_by_day(morning)):
                    windows[direction] = sx_reference[direction]["schedule"]
            elif code == "EX3" and not windows[direction]:
                continue
            if bool(stops) != bool(windows[direction]):
                raise ValueError(f"The stops and schedule for {code} disagree.")

            stop_sequences[direction] = []
            for stop in stops:
                station_id = catalog.resolve_station(stop)
                station_id = STATION_ALIASES.get(normalize(stop), station_id)
                if station_id and station_id not in station_records:
                    station_records[station_id] = {"id": station_id, "name": "2 de Mayo", "aliases": ["Dos de Mayo"]}
                if station_id is None:
                    station_id = re.sub(r"[^a-z0-9]+", "-", normalize(stop)).strip("-")
                    if not station_id or (
                        station_id in station_records and station_records[station_id]["name"] != stop
                    ):
                        raise ValueError(f"Ambiguous station ID for {stop}.")
                    station_records[station_id] = {"id": station_id, "name": stop}
                stop_sequences[direction].append(station_id)

        if not any(stop_sequences.values()):
            raise ValueError(f"Could not extract any stop lists for {code}.")
        if code == "EX1":
            _reconcile_ex1(stop_sequences, windows, ex1_reference)
        if code == "SX":
            northbound = sx_reference[NORTHBOUND]["stops"]
            if stop_sequences[NORTHBOUND][-len(northbound):] != northbound:
                raise ValueError("The northbound SX stop list changed. Verify it with the ATU.")
            stop_sequences[NORTHBOUND] = northbound
        if code == "SXN":
            stops = sxn_southbound["stops"]
            if stop_sequences[SOUTHBOUND] not in ([stops[0], stops[-1]], stops):
                raise ValueError("The southbound SXN stop list changed. Verify it with the ATU.")
            for row in seed["stations"]:
                if row["id"] in stops:
                    station_records.setdefault(row["id"], row)
            stop_sequences[SOUTHBOUND] = stops
        for direction, stops in stop_sequences.items():
            if not stops:
                continue
            sources = [urls[key], SCHEDULE_URL]
            if code == "L":
                sources = [urls[key], LECHUCERO_SOURCE]
            elif code == "SXN":
                if direction == SOUTHBOUND:
                    sources = sxn_southbound["sources"]
                else:
                    sources.append(SXN_NORTH_SOURCE)
            elif code == "SX":
                if direction == NORTHBOUND:
                    sources = sx_reference[NORTHBOUND]["sources"]
                else:
                    sources.append(SX_SOURCE)
            if code == "EX1":
                sources.extend(url for url in ex1_reference[direction]["sources"] if url not in sources)
            services.append({
                "code": code, "name": name, "direction": DIRECTION_LABELS[direction],
                "stops": stops, "schedule": windows[direction], "sources": sources,
            })
            used_stations.update(stops)

    # Older databases may predate a station alias included with the server.
    seed_aliases = {row["id"]: row["aliases"] for row in seed["stations"] if row.get("aliases")}
    stations = []
    for station_id, row in station_records.items():
        if station_id not in used_stations:
            continue
        if station_id in seed_aliases:
            aliases = dict.fromkeys([*row.get("aliases", []), *seed_aliases[station_id]])
            row = {**row, "aliases": list(aliases)}
        stations.append(row)
    data = {
        "stations": stations,
        "services": services,
    }
    load_catalog(data)
    return data
