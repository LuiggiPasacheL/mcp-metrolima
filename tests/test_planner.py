import unittest
from datetime import datetime, time, timezone

from metrolima_mcp.catalog import Catalog, Service, ServiceWindow, load_catalog, load_seed_data
from metrolima_mcp.planner import plan_trip


class PlannerTest(unittest.TestCase):
    def test_overnight_window_uses_the_day_when_service_starts(self):
        window = ServiceWindow((4, 5), time(23, 30), time(4))
        self.assertFalse(window.includes(datetime(2026, 12, 11, 3)))
        self.assertTrue(window.includes(datetime(2026, 12, 11, 23, 30)))
        self.assertTrue(window.includes(datetime(2026, 12, 13, 3, 59)))
        self.assertFalse(window.includes(datetime(2026, 12, 13, 4)))

    @classmethod
    def setUpClass(cls):
        data = load_seed_data()
        data["services"] = [s for s in data["services"] if s["code"] in {"C", "EX1", "EX12"}]
        cls.catalog = load_catalog(data)

    def test_sorts_direct_trips_by_stops_and_resolves_aliases(self):
        plan = plan_trip(self.catalog, " estación CENTRAL ", "MATELLINI", datetime(2026, 12, 14, 7, 30))
        self.assertEqual(plan.status, "ok")
        self.assertEqual(plan.destination, "Terminal Matellini")
        self.assertEqual([item.legs[0].service_code for item in plan.options], ["EX1", "C"])
        self.assertEqual([item.stop_count for item in plan.options], [9, 19])
        self.assertTrue(all(item.transfer_count == 0 for item in plan.options))

    def test_only_recommends_distinct_transfers_that_save_stops(self):
        plan = plan_trip(self.catalog, "Canadá", "Matellini", datetime(2026, 12, 14, 7, 30))
        self.assertEqual([(item.transfer_count, item.stop_count) for item in plan.options], [(0, 16), (1, 8)])

    def test_filters_the_morning_express_by_day_and_time(self):
        for departure, expected in (
            (datetime(2026, 12, 14, 5, 44), "C"),
            (datetime(2026, 12, 14, 5, 45), "EX12"),
            (datetime(2026, 12, 14, 10), "C"),
            (datetime(2026, 12, 13, 7, 30), "C"),
        ):
            with self.subTest(departure=departure):
                plan = plan_trip(self.catalog, "Central", "Benavides", departure)
                self.assertEqual(plan.options[0].legs[0].service_code, expected)

    def test_checks_service_in_lima_time(self):
        departure = datetime(2026, 12, 14, 12, 30, tzinfo=timezone.utc)
        plan = plan_trip(self.catalog, "Central", "Benavides", departure)
        self.assertEqual(plan.departure, "2026-12-14T07:30-05:00")
        self.assertEqual(plan.options[0].legs[0].service_code, "EX12")

    def test_schedule_exclusions_are_opt_in_and_keep_direction_and_terminus(self):
        departure = datetime(2026, 12, 14, 15, 30)
        default = plan_trip(self.catalog, "Central", "Angamos", departure)
        detailed = plan_trip(self.catalog, "Central", "Angamos", departure, include_schedule_exclusions=True)
        self.assertIsNone(default.excluded_by_schedule)
        self.assertEqual(detailed.options, default.options)
        express = next(
            option.legs[0] for option in detailed.excluded_by_schedule
            if option.transfer_count == 0 and option.legs[0].service_code == "EX12"
        )
        self.assertEqual((express.direction, express.terminus, express.alight_at), ("Norte → Sur", "Benavides", "Angamos"))
        self.assertIsNone(express.service_start)

    def test_schedule_exclusions_are_returned_when_all_services_are_closed(self):
        plan = plan_trip(
            self.catalog, "Central", "Angamos", datetime(2026, 12, 14, 3), include_schedule_exclusions=True
        )
        self.assertEqual(plan.status, "no_options")
        self.assertEqual(plan.options, [])
        self.assertTrue(plan.excluded_by_schedule)

    def test_northbound_express_skips_28_de_julio(self):
        departure = datetime(2026, 12, 14, 7, 30)
        northbound = plan_trip(self.catalog, "Matellini", "28 de Julio", departure)
        southbound = plan_trip(self.catalog, "28 de Julio", "Matellini", departure)
        self.assertEqual(northbound.options[0].legs[0].service_code, "C")
        self.assertEqual(southbound.options[0].legs[0].service_code, "EX1")

    def test_transfer_requires_both_services_to_be_operating(self):
        stations = {name: name for name in ("origin", "transfer", "destination")}
        services = (
            Service("R1", "Regular", "Sur", ("origin", "transfer"), (ServiceWindow((0,), time(6), time(11)),), ()),
            Service("E1", "Expreso", "Sur", ("transfer", "destination"), (ServiceWindow((0,), time(7), time(9)),), ()),
        )
        catalog = Catalog(stations, stations, services)
        plan = plan_trip(catalog, "origin", "destination", datetime(2026, 12, 14, 8))
        option = plan.options[0]
        self.assertEqual((option.transfer_count, option.stop_count), (1, 2))
        self.assertEqual(option.legs[0].alight_at, "transfer")
        self.assertEqual(option.legs[1].board_at, "transfer")
        outside_window = plan_trip(catalog, "origin", "destination", datetime(2026, 12, 14, 9))
        self.assertEqual(outside_window.status, "no_options")

    def test_distinguishes_unknown_stations_from_the_same_station(self):
        departure = datetime(2026, 12, 14, 8)
        unknown = plan_trip(self.catalog, "Plaza Mayor", "Central", departure)
        same = plan_trip(self.catalog, "Central", "Estación Central", departure)
        self.assertEqual(unknown.status, "unknown_station")
        self.assertEqual(same.status, "same_station")

    def test_finds_the_best_operating_chain_with_multiple_transfers(self):
        stations = {name: name for name in "abcdef"}
        weekday = (ServiceWindow((0,), time(6), time(10)),)
        late = (ServiceWindow((0,), time(12), time(14)),)
        catalog = Catalog(stations, stations, (
            Service("R1", "Ruta 1", "Sur", ("a", "b"), weekday, ()),
            Service("R2", "Ruta 2", "Sur", ("b", "c", "d"), weekday, ()),
            Service("E2", "Expreso 2", "Sur", ("b", "d"), weekday, ()),
            Service("R3", "Ruta 3", "Sur", ("d", "e"), weekday, ()),
            Service("E1", "Expreso 1", "Sur", ("a", "e"), late, ()),
            Service("R4", "Ruta 4", "Norte", ("d", "b"), weekday, ()),
        ))
        departure = datetime(2026, 12, 14, 8)
        plan = plan_trip(catalog, "a", "e", departure, include_schedule_exclusions=True)
        self.assertEqual(plan.options, plan_trip(catalog, "a", "e", departure).options)
        self.assertEqual([(p.transfer_count, p.stop_count) for p in plan.options], [(2, 3), (2, 4)])
        self.assertEqual([leg.service_code for leg in plan.options[0].legs], ["R1", "E2", "R3"])
        self.assertEqual(plan.excluded_by_schedule[0].legs[0].service_code, "E1")
        for origin, destination in (("e", "a"), ("a", "f")):
            self.assertEqual(plan_trip(catalog, origin, destination, departure).status, "no_options")
