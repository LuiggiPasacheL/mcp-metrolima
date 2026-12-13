import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from metrolima_mcp.catalog import LIMA, load_seed_data
from metrolima_mcp.planner import plan_trip
from metrolima_mcp.storage import get_catalog, get_database_path


class StorageTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "catalog.sqlite3"
        self.monday = datetime(2026, 12, 14, tzinfo=LIMA)

    def test_refreshes_on_monday_in_lima_and_archives_previous_version(self):
        fetch = Mock(side_effect=lambda data: data)
        late_sunday = self.monday - timedelta(minutes=1)
        sunday = get_catalog(self.path, late_sunday.astimezone(timezone.utc), fetch_catalog=fetch)
        repeated = get_catalog(self.path, late_sunday, fetch_catalog=fetch)
        monday = get_catalog(self.path, self.monday.astimezone(timezone.utc), fetch_catalog=fetch)
        archived = get_catalog(self.path, self.monday, use_archived_data=True, fetch_catalog=fetch)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sunday.id, repeated.id)
        self.assertGreater(monday.id, sunday.id)
        self.assertEqual(monday.status, "current")
        self.assertEqual((archived.id, archived.status), (sunday.id, "archived"))

    def test_network_failure_keeps_data_and_respects_retry_delay(self):
        fetch = Mock(side_effect=[OSError("Network failure"), load_seed_data()])
        with self.assertLogs("metrolima_mcp.storage", level="WARNING"):
            seed = get_catalog(self.path, self.monday, fetch_catalog=fetch)
        next_query = get_catalog(self.path, self.monday + timedelta(minutes=5), fetch_catalog=fetch)
        self.assertEqual(seed.status, "stale")
        self.assertEqual(next_query.id, seed.id)
        self.assertIsNone(get_catalog(self.path, self.monday, True, fetch_catalog=fetch))
        self.assertEqual(fetch.call_count, 1)

        refreshed = get_catalog(self.path, self.monday + timedelta(hours=1), fetch_catalog=fetch)
        previous = get_catalog(self.path, self.monday, True, fetch_catalog=fetch)
        self.assertEqual(refreshed.status, "current")
        self.assertEqual(previous.id, seed.id)
        self.assertIsNone(previous.captured_at)

    def test_offline_queries_leave_refresh_available_and_use_latest_saved_version(self):
        fetch = Mock(side_effect=lambda data: data)
        seed = get_catalog(self.path, self.monday, fetch_catalog=fetch, refresh=False)
        self.assertEqual(seed.catalog.resolve_station("Naranjal"), "terminal-naranjal")
        self.assertEqual(seed.status, "stale")
        fetch.assert_not_called()
        current = get_catalog(self.path, self.monday, fetch_catalog=fetch)
        offline = get_catalog(self.path, self.monday + timedelta(days=7), fetch_catalog=fetch, refresh=False)
        archived = get_catalog(self.path, self.monday, True, fetch_catalog=fetch, refresh=False)
        self.assertEqual((offline.id, offline.status, archived.id), (current.id, "stale", seed.id))
        fetch.assert_called_once()

    def test_invalid_data_keeps_the_current_version_and_history(self):
        current = get_catalog(self.path, self.monday, fetch_catalog=lambda data: data)
        next_week = self.monday + timedelta(days=7)
        with self.assertLogs("metrolima_mcp.storage", level="WARNING"):
            result = get_catalog(self.path, next_week, fetch_catalog=lambda _: {"stations": [], "services": []})
        previous = get_catalog(self.path, next_week, True)

        self.assertEqual((result.id, result.status), (current.id, "stale"))
        self.assertLess(previous.id, current.id)

    def test_other_queries_can_read_the_catalog_during_a_refresh(self):
        duplicate_fetch = Mock(side_effect=AssertionError("A refresh is already in progress."))

        def refresh(data):
            other = get_catalog(self.path, self.monday, fetch_catalog=duplicate_fetch)
            self.assertEqual(other.status, "stale")
            return data

        version = get_catalog(self.path, self.monday, fetch_catalog=refresh)
        self.assertEqual(version.status, "current")
        duplicate_fetch.assert_not_called()

    def test_manual_refresh_updates_during_the_same_week_and_archives_the_previous_catalog(self):
        first = get_catalog(self.path, self.monday, fetch_catalog=lambda data: data)
        tuesday = self.monday + timedelta(days=1)
        unexpected_fetch = Mock()

        def download(data):
            concurrent = get_catalog(self.path, tuesday, force_refresh=True, fetch_catalog=unexpected_fetch)
            self.assertEqual((concurrent.id, concurrent.refresh_status), (first.id, "deferred"))
            return data

        second = get_catalog(self.path, tuesday, force_refresh=True, fetch_catalog=download)
        self.assertEqual((second.id, second.refresh_status), (first.id + 1, "updated"))
        archived = get_catalog(self.path, tuesday, use_archived_data=True)
        self.assertEqual(archived.id, first.id)
        after = get_catalog(self.path, tuesday, fetch_catalog=unexpected_fetch)
        self.assertEqual(after.id, second.id)
        unexpected_fetch.assert_not_called()

        failed_fetch = Mock(side_effect=OSError("no network"))
        with self.assertLogs("metrolima_mcp.storage", level="WARNING"):
            failed = get_catalog(self.path, tuesday, force_refresh=True, fetch_catalog=failed_fetch)
        self.assertEqual((failed.id, failed.status, failed.refresh_status), (second.id, "current", "failed"))
        deferred = get_catalog(self.path, tuesday, force_refresh=True, fetch_catalog=unexpected_fetch)
        self.assertEqual((deferred.id, deferred.refresh_status), (second.id, "deferred"))

    def test_corrects_previous_sxn_schedule_in_active_cache_without_network(self):
        old_data = load_seed_data()
        sxn = next(
            service for service in old_data["services"]
            if (service["code"], service["direction"]) == ("SXN", "Norte → Sur")
        )
        sxn.update(stops=["terminal-naranjal", "central"], schedule=[[[0, 1, 2, 3, 4], "05:00", "10:00"]])
        get_catalog(self.path, self.monday, fetch_catalog=lambda _: old_data)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE catalog_versions SET payload = ?", (json.dumps(old_data),))
            db.execute("PRAGMA user_version = 1")

        fetch = Mock()
        version = get_catalog(self.path, self.monday, fetch_catalog=fetch)
        archived = get_catalog(self.path, self.monday, use_archived_data=True)
        offline = get_catalog(self.path, self.monday, refresh=False)
        friday = self.monday + timedelta(days=4, hours=17)
        for catalog in (version.catalog, offline.catalog):
            plan = plan_trip(catalog, "Naranjal", "Central", friday)
            self.assertEqual(plan.options[0].legs[0].service_code, "SXN")
        self.assertEqual((version.id, version.captured_at), (2, self.monday.isoformat()))
        self.assertTrue(all(
            leg.service_code != "SXN"
            for trip in plan_trip(archived.catalog, "Naranjal", "Central", friday).options
            for leg in trip.legs
        ))
        fetch.assert_not_called()

    def test_migrates_legacy_versions_with_existing_ids_timestamps_and_retry_state(self):
        legacy_path = self.path.parent / "metrolima-mcp" / "catalogo.sqlite3"
        legacy_path.parent.mkdir()
        previous_capture = (self.monday - timedelta(days=6)).isoformat()
        current_capture = self.monday.isoformat()
        payload = json.dumps({
            "estaciones": [
                {"id": "central", "nombre": "Estación Central", "alias": ["Central Grau"]},
                {"id": "matellini", "nombre": "Terminal Matellini"},
            ],
            "servicios": [{
                "codigo": "EX1", "nombre": "Expreso 1", "sentido": "Norte → Sur",
                "paradas": ["central", "matellini"], "horarios": [[[0], "06:00", "21:00"]],
                "fuentes": ["https://metrolima.info/metropolitano/expreso-1/"],
            }],
        })
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.executescript("""
                CREATE TABLE versiones (id INTEGER PRIMARY KEY, semana TEXT, capturado_en TEXT, contenido TEXT);
                CREATE TABLE actualizacion (id INTEGER PRIMARY KEY, ultimo_intento TEXT);
            """)
            db.executemany("INSERT INTO versiones VALUES (?, ?, ?, ?)", [
                (7, "2026-12-07", previous_capture, payload),
                (9, "2026-12-14", current_capture, payload),
            ])
            db.execute("INSERT INTO actualizacion VALUES (1, ?)", (current_capture,))

        with patch.dict("os.environ", {"XDG_DATA_HOME": str(self.path.parent), "METROLIMA_DB": ""}):
            self.assertEqual(get_database_path(), legacy_path)

        fetch = Mock()
        current = get_catalog(legacy_path, self.monday, fetch_catalog=fetch)
        previous = get_catalog(legacy_path, self.monday, use_archived_data=True, fetch_catalog=fetch)
        self.assertEqual((current.id, current.captured_at, current.status), (9, current_capture, "current"))
        self.assertEqual((previous.id, previous.captured_at, previous.status), (7, previous_capture, "archived"))
        self.assertEqual(previous.catalog.resolve_station("Central Grau"), "central")
        self.assertEqual(current.catalog.services[0].name, "Expreso 1")
        fetch.assert_not_called()
        with closing(sqlite3.connect(legacy_path)) as db:
            self.assertEqual(db.execute("SELECT last_attempt_at FROM catalog_refresh").fetchone()[0], current_capture)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_versions").fetchone()[0], 2)
