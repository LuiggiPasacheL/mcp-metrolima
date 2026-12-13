import shutil
import sysconfig
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from metrolima_mcp.catalog import load_catalog
from metrolima_mcp.server import plan_trip
from metrolima_mcp.storage import CatalogVersion


class RouteLinksTest(unittest.TestCase):
    def test_strips_external_and_non_route_sources_from_recommended_and_excluded_legs(self):
        catalog = load_catalog()
        route = "https://metrolima.info/metropolitano/expreso-5/"
        ex5 = next(s for s in catalog.services if (s.code, s.direction) == ("EX5", "Norte → Sur"))
        ex5 = replace(ex5, sources=(
            route, route,
            "https://metrolima.info/metropolitano/horario/",
            "https://metrolima.info.example/metropolitano/expreso-5/",
            "https://metrolima.info@outside.example/metropolitano/expreso-5/",
            "https://metrolima.info/metropolitano/expreso-5/?redirect=https://outside.example/",
            "https://www.gob.pe/institucion/atu/",
        ))
        sxn = next(s for s in catalog.services if (s.code, s.direction) == ("SXN", "Norte → Sur"))
        version = CatalogVersion(1, None, "stale", replace(catalog, services=(ex5, sxn)))
        with patch("metrolima_mcp.server._catalog_version", return_value=version):
            plan = plan_trip("Naranjal", "Central", "2026-12-18", "15:00", include_schedule_exclusions=True)
        self.assertEqual(plan.options[0].legs[0].sources, (route,))
        self.assertEqual(plan.excluded_by_schedule[0].legs[0].sources, (
            "https://metrolima.info/metropolitano/super-expreso-norte/",
        ))


class StdioServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_installed_server_plans_a_trip_from_an_agent(self):
        directory = self.enterContext(TemporaryDirectory())
        command = shutil.which("metrolima-mcp", path=sysconfig.get_path("scripts")) or shutil.which("metrolima-mcp")
        self.assertIsNotNone(command, "Install the project before running the stdio test.")
        params = StdioServerParameters(
            command=command, cwd=directory,
            env={"METROLIMA_DB": str(Path(directory) / "catalog.sqlite3"), "METROLIMA_OFFLINE": "1"},
        )
        async with stdio_client(params) as (reader, writer), ClientSession(
            reader, writer, read_timeout_seconds=10
        ) as client:
            await client.initialize()
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools.tools}, {"plan_trip", "search_stations", "refresh_catalog"})
            refresh = await client.call_tool("refresh_catalog", {})
            self.assertFalse(refresh.is_error)
            self.assertEqual(refresh.structured_content["status"], "offline")
            stations = await client.call_tool("search_stations", {"query": "naranjal"})
            self.assertEqual(stations.structured_content["result"], ["Terminal Naranjal"])

            trip = {"origin": "chimpu-ocllo", "destination": "Matellini", "date": "2026-12-14", "time": "07:30"}
            response = await client.call_tool("plan_trip", trip)
            self.assertFalse(response.is_error)
            plan = response.structured_content
            self.assertEqual((plan["status"], plan["catalog_status"]), ("ok", "stale"))
            option = plan["options"][0]
            self.assertEqual([leg["service_code"] for leg in option["legs"]], ["EX13", "EX1"])
            self.assertEqual(
                [leg["sources"] for leg in option["legs"]],
                [["https://metrolima.info/metropolitano/expreso-13/"], ["https://metrolima.info/metropolitano/expreso-1/"]],
            )
            self.assertEqual(option["legs"][0]["alight_at"], option["legs"][1]["board_at"])
            self.assertEqual((option["transfer_count"], option["stop_count"]), (1, 12))

            for changes in ({"time": "25:00"}, {"date": "ayer"}, {"use_archived_data": True}):
                error = await client.call_tool("plan_trip", {**trip, **changes})
                self.assertTrue(error.is_error)
