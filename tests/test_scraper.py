import unittest
from datetime import datetime
from unittest.mock import Mock

from metrolima_mcp.catalog import load_catalog, load_seed_data
from metrolima_mcp.planner import plan_trip
from metrolima_mcp.scraper import (
    DAY_GROUPS,
    DIRECTION_LABELS,
    NORTHBOUND,
    DIRECTORY_URL,
    SCHEDULE_HEADINGS,
    SCHEDULE_URL,
    SITE_URL,
    SOUTHBOUND,
    RouteDirectoryParser,
    scrape_catalog,
)


def sample_pages(*, include_special_services: bool = False) -> dict[str, str]:
    data = load_seed_data()
    stations = {row["id"]: row["name"] for row in data["stations"]}
    pages = {f"{SITE_URL}/robots.txt": "User-agent: *\nAllow: /"}
    schedule = []
    routes = {"regular-c": ("ruta-c", "C"), "expreso-1": ("expreso-1", "EX1"), "expreso-12": ("expreso-12", "EX12")}
    if include_special_services:
        routes.update({
            "expreso-5": ("expreso-5", "EX5"),
            "sx-super-expreso": ("super-expreso", "SX"),
            "sxn-super-expreso-norte": ("super-expreso-norte", "SXN"),
        })
    pages[DIRECTORY_URL] = "".join(f'<a href="/metropolitano/{slug}/">{code}</a>' for slug, code in routes.values())
    for key, (route, code) in routes.items():
        schedule.append(f'<h4 id="{key}">{code}</h4>')
        page = []
        map_attributes = []
        for direction, label in DIRECTION_LABELS.items():
            page.append(f'<button data-sentido-btn="{direction}">{label}</button>')
            page.append(f'<ol data-sentido-list="{direction}">')
            service = next(
                (s for s in data["services"] if (s["code"], s["direction"]) == (code, label)), None
            )
            stops = list(service["stops"]) if service else []
            if code == "EX1" and direction == NORTHBOUND:
                stops.insert(stops.index("angamos"), "28-de-julio")
            if code == "SXN" and direction == SOUTHBOUND:
                stops = [stops[0], stops[-1]]
            for number, stop in enumerate(stops, 1):
                page.append(f"<li><span>{number}</span><span>{stations[stop]}</span>↗</li>")
            page.append("</ol>")
            map_attributes.append(f"data-{direction}='{[0] * len(stops)}'")

            if service is not None and (code, direction) != ("SXN", SOUTHBOUND):
                table_direction = direction
                if code in {"EX1", "SX"}:
                    table_direction = NORTHBOUND if direction == SOUTHBOUND else SOUTHBOUND
                if code == "SX" and direction == NORTHBOUND:
                    continue
                schedule.append(f"<h5>{SCHEDULE_HEADINGS[table_direction]}</h5><table><tbody>")
                for day_group, days in DAY_GROUPS.items():
                    window = next((w for w in service["schedule"] if days[0] in w[0]), None)
                    if code == "SXN" and days[0] == 0:
                        window = [days, "16:00", "22:00"]
                    start, end, status = (*window[1:], "Operando") if window else ("--:--", "--:--", "No opera")
                    schedule.append(f"<tr><td>{day_group}</td><td>{start}</td><td>{end}</td><td>{status}</td></tr>")
                schedule.append("</tbody></table>")
        page.append(f'<div data-mapa-ruta data-mode="toggle" {" ".join(map_attributes)}></div>')
        pages[f"{SITE_URL}/metropolitano/{route}/"] = "".join(page)
    pages[SCHEDULE_URL] = "".join(schedule)
    return pages


class ScraperTest(unittest.TestCase):
    def test_discovers_trunk_services_and_ignores_directory_and_duplicate_links(self):
        parser = RouteDirectoryParser()
        paths = ("ruta-b", "expreso-13", "lechucero", "alimentadores", "ruta-b")
        parser.feed("".join(f'<a href="/metropolitano/{path}/">Route</a>' for path in paths))
        self.assertEqual({route[1] for route in parser.routes.values()}, {"B", "EX13", "L"})

    def test_extracts_stop_order_and_schedules_and_reconciles_ex1(self):
        data = scrape_catalog(load_seed_data(), sample_pages().__getitem__)
        services = {(s["code"], s["direction"]): s for s in data["services"]}
        self.assertEqual(len(services), 5)
        northbound_ex1 = services[("EX1", "Sur → Norte")]
        self.assertEqual(northbound_ex1["stops"][0], "matellini")
        self.assertNotIn("28-de-julio", northbound_ex1["stops"])
        self.assertEqual(northbound_ex1["schedule"][0][1], "05:00")

    def test_rejects_incomplete_stop_lists(self):
        pages = sample_pages()
        url = f"{SITE_URL}/metropolitano/expreso-12/"
        pages[url] = pages[url].replace("<li><span>6</span><span>Benavides</span>↗</li>", "")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            scrape_catalog(load_seed_data(), pages.__getitem__)

    def test_rejects_a_directory_missing_a_scheduled_service(self):
        pages = sample_pages()
        pages[DIRECTORY_URL] = pages[DIRECTORY_URL].replace("/expreso-12/", "/")
        with self.assertRaisesRegex(ValueError, "different trunk services"):
            scrape_catalog(load_seed_data(), pages.__getitem__)

    def test_accepts_published_windows_that_end_the_next_day(self):
        pages = sample_pages()
        pages[SCHEDULE_URL] = pages[SCHEDULE_URL].replace("<td>05:45</td><td>10:00</td>", "<td>23:00</td><td>02:00</td>")
        data = scrape_catalog(load_seed_data(), pages.__getitem__)
        express = next(service for service in data["services"] if service["code"] == "EX12")
        self.assertEqual(express["schedule"], [[[0, 1, 2, 3, 4], "23:00", "02:00"]])

    def test_skips_route_pages_when_robots_restricts_access(self):
        fetch = Mock(return_value="User-agent: *\nDisallow: /metropolitano/")
        with self.assertRaisesRegex(ValueError, "robots.txt restricts"):
            scrape_catalog(load_seed_data(), fetch)
        fetch.assert_called_once_with(f"{SITE_URL}/robots.txt")

    def test_sxn_uses_separate_turns_in_the_seed_and_after_refresh(self):
        seed = load_seed_data()
        refreshed = scrape_catalog(seed, sample_pages(include_special_services=True).__getitem__)
        for label, data in (("seed", seed), ("refresh", refreshed)):
            catalog = load_catalog(data)
            for clock, winner, sxn_operates in (
                ((9, 0), None, True),
                ((15, 0), "EX5", False),
                ((16, 29), "EX5", False),
                ((16, 30), "SXN", True),
                ((17, 0), "SXN", True),
                ((20, 30), None, False),
            ):
                with self.subTest(catalog=label, time=clock):
                    result = plan_trip(
                        catalog, "Naranjal", "Central", datetime(2026, 12, 18, *clock),
                        include_schedule_exclusions=True,
                    )
                    direct_legs = [trip.legs[0] for trip in result.options if not trip.transfer_count]
                    self.assertEqual(any(leg.service_code == "SXN" for leg in direct_legs), sxn_operates)
                    if winner:
                        self.assertEqual(direct_legs[0].service_code, winner)
                    if clock == (17, 0):
                        leg = direct_legs[0]
                        self.assertEqual((leg.service_start, leg.service_end, leg.stop_count), ("16:30", "20:30", 4))

    def test_keeps_afternoon_super_express_when_the_table_only_lists_mornings(self):
        data = scrape_catalog(load_seed_data(), sample_pages(include_special_services=True).__getitem__)
        catalog = load_catalog(data)
        plan = plan_trip(catalog, "Aramburu", "terminal-naranjal", datetime(2026, 12, 18, 18))
        leg = plan.options[0].legs[0]
        self.assertEqual((leg.service_code, leg.service_start, leg.service_end, leg.stop_count), ("SX", "17:00", "21:00", 2))

    def test_preserves_two_turns_for_the_same_weekdays(self):
        pages = sample_pages()
        row = "<tr><td>lunes a viernes</td><td>05:45</td><td>10:00</td><td>Operando</td></tr>"
        evening = row.replace("05:45", "16:30").replace("10:00", "20:30")
        pages[SCHEDULE_URL] = pages[SCHEDULE_URL].replace(row, row + evening)
        data = scrape_catalog(load_seed_data(), pages.__getitem__)
        express = next(service for service in data["services"] if service["code"] == "EX12")
        self.assertEqual([window[1:] for window in express["schedule"]], [["05:45", "10:00"], ["16:30", "20:30"]])

        pages[SCHEDULE_URL] = pages[SCHEDULE_URL].replace(evening, evening.replace("16:30", "09:00"))
        with self.assertRaisesRegex(ValueError, "overlapping"):
            scrape_catalog(load_seed_data(), pages.__getitem__)
