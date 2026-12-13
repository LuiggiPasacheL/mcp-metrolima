import unittest
from unittest.mock import Mock

from metrolima_mcp.catalog import load_seed_data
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


def sample_pages() -> dict[str, str]:
    data = load_seed_data()
    stations = {row["id"]: row["name"] for row in data["stations"]}
    pages = {f"{SITE_URL}/robots.txt": "User-agent: *\nAllow: /"}
    schedule = []
    routes = {"regular-c": ("ruta-c", "C"), "expreso-1": ("expreso-1", "EX1"), "expreso-12": ("expreso-12", "EX12")}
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
            for number, stop in enumerate(stops, 1):
                page.append(f"<li><span>{number}</span><span>{stations[stop]}</span>↗</li>")
            page.append("</ol>")
            map_attributes.append(f"data-{direction}='{[0] * len(stops)}'")

            if service is not None:
                table_direction = direction
                if code == "EX1":
                    table_direction = NORTHBOUND if direction == SOUTHBOUND else SOUTHBOUND
                schedule.append(f"<h5>{SCHEDULE_HEADINGS[table_direction]}</h5><table><tbody>")
                for day_group, days in DAY_GROUPS.items():
                    window = next((w for w in service["schedule"] if days[0] in w[0]), None)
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
