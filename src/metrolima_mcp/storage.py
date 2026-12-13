"""Store complete catalog versions and refresh them weekly in Lima time."""

import json
import logging
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from typing import Literal

from .catalog import LIMA, Catalog, CatalogStatus, load_catalog, load_seed_data
from .scraper import scrape_catalog

RETRY_DELAY = timedelta(hours=1)
log = logging.getLogger(__name__)

VERSION_TABLE = """
    CREATE TABLE IF NOT EXISTS catalog_versions (
        id INTEGER PRIMARY KEY,
        week_start TEXT,
        captured_at TEXT,
        payload TEXT NOT NULL
    )
"""
SCHEMA = (
    VERSION_TABLE,
    """
    CREATE TABLE IF NOT EXISTS catalog_refresh (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_attempt_at TEXT NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class CatalogVersion:
    id: int
    captured_at: str | None
    status: CatalogStatus
    catalog: Catalog
    refresh_status: Literal["updated", "failed", "deferred"] | None = None


def get_database_path() -> Path:
    configured_path = os.environ.get("METROLIMA_DB")
    if configured_path:
        return Path(configured_path).expanduser()
    app_directory = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "metrolima-mcp"
    path = app_directory / "catalog.sqlite3"
    legacy_path = app_directory / "catalogo.sqlite3"
    if not path.exists() and legacy_path.exists():
        return legacy_path
    return path


def _migrate_legacy_payload(payload: str) -> str:
    legacy = json.loads(payload)
    data = {
        "stations": [
            {"id": row["id"], "name": row["nombre"], "aliases": row.get("alias", [])}
            for row in legacy["estaciones"]
        ],
        "services": [
            {
                "code": row["codigo"], "name": row["nombre"], "direction": row["sentido"],
                "stops": row["paradas"], "schedule": row["horarios"], "sources": row["fuentes"],
            }
            for row in legacy["servicios"]
        ],
    }
    load_catalog(data)
    return json.dumps(data, ensure_ascii=False)


def _initialize_schema(db: sqlite3.Connection, seed: dict) -> None:
    for statement in SCHEMA:
        db.execute(statement)

    legacy_tables = {
        name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('versiones', 'actualizacion')"
        )
    }
    if "versiones" in legacy_tables:
        for version_id, week, captured_at, payload in db.execute(
            "SELECT id, semana, capturado_en, contenido FROM versiones ORDER BY id"
        ):
            db.execute(
                "INSERT INTO catalog_versions (id, week_start, captured_at, payload) VALUES (?, ?, ?, ?)",
                (version_id, week, captured_at, _migrate_legacy_payload(payload)),
            )
    if "actualizacion" in legacy_tables:
        db.execute("INSERT INTO catalog_refresh SELECT id, ultimo_intento FROM actualizacion")

    db.execute(
        "INSERT INTO catalog_versions (id, payload) "
        "SELECT 1, ? WHERE NOT EXISTS (SELECT 1 FROM catalog_versions)",
        (json.dumps(seed, ensure_ascii=False),),
    )


def _correct_cached_sxn(db: sqlite3.Connection, seed: dict) -> None:
    version_id, _, _, payload = _read_version(db)
    data = json.loads(payload)
    corrected = next(
        service for service in seed["services"]
        if (service["code"], service["direction"]) == ("SXN", "Norte → Sur")
    )
    for service in data["services"]:
        if (service["code"], service["direction"]) != ("SXN", "Norte → Sur"):
            continue
        if service["schedule"] != [[[0, 1, 2, 3, 4], "05:00", "10:00"]]:
            return
        if service["stops"] not in (["terminal-naranjal", "central"], corrected["stops"]):
            return

        service.update(stops=corrected["stops"], schedule=corrected["schedule"], sources=corrected["sources"])
        station_ids = {row["id"] for row in data["stations"]}
        data["stations"].extend(
            row for row in seed["stations"] if row["id"] in corrected["stops"] and row["id"] not in station_ids
        )
        load_catalog(data)
        db.execute(
            "UPDATE catalog_versions SET payload = ? WHERE id = ?",
            (json.dumps(data, ensure_ascii=False), version_id),
        )
        return


def _initialize_database(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return

    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= 3:
            return
        if version < 2:
            seed = load_seed_data()
            if version < 1:
                _initialize_schema(db, seed)
            _correct_cached_sxn(db, seed)
        if version in (1, 2):
            db.execute("ALTER TABLE catalog_versions RENAME TO catalog_versions_legacy")
            db.execute(VERSION_TABLE)
            db.execute("INSERT INTO catalog_versions SELECT * FROM catalog_versions_legacy")
            db.execute("DROP TABLE catalog_versions_legacy")
            db.execute(
                "DELETE FROM catalog_refresh WHERE last_attempt_at = "
                "(SELECT captured_at FROM catalog_versions ORDER BY id DESC LIMIT 1)"
            )
        db.execute("PRAGMA user_version = 3")


def _read_version(db: sqlite3.Connection, archived: bool = False):
    return db.execute(
        "SELECT id, week_start, captured_at, payload FROM catalog_versions ORDER BY id DESC LIMIT 1 OFFSET ?",
        (int(archived),),
    ).fetchone()


def _claim_refresh(db: sqlite3.Connection, now: datetime, week_start: str, force: bool) -> bool:
    # Hold the write lock only while recording the attempt. Fetch web pages afterward.
    with db:
        db.execute("BEGIN IMMEDIATE")
        _, stored_week, _, _ = _read_version(db)
        if not force and stored_week and stored_week >= week_start:
            return False
        row = db.execute("SELECT last_attempt_at FROM catalog_refresh WHERE id = 1").fetchone()
        if row is not None:
            last_attempt = datetime.fromisoformat(row[0])
            if last_attempt.date().isoformat() >= week_start and now - last_attempt < RETRY_DELAY:
                return False
        db.execute(
            "INSERT INTO catalog_refresh VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_attempt_at = excluded.last_attempt_at",
            (now.isoformat(),),
        )
        return True


def get_catalog(
    path: Path,
    now: datetime,
    use_archived_data: bool = False,
    fetch_catalog: Callable[[dict], dict] = scrape_catalog,
    *,
    refresh: bool = True,
    force_refresh: bool = False,
) -> CatalogVersion | None:
    now = now.astimezone(LIMA)
    week_start = (now.date() - timedelta(days=now.weekday())).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(path)) as db:
        _initialize_database(db)

        if use_archived_data:
            archived = _read_version(db, archived=True)
            if archived is None:
                return None
            version_id, _, captured_at, payload = archived
            return CatalogVersion(version_id, captured_at, "archived", load_catalog(json.loads(payload)))

        refresh_status = "deferred" if force_refresh else None
        if refresh and _claim_refresh(db, now, week_start, force_refresh):
            _, _, _, previous_payload = _read_version(db)
            try:
                data = fetch_catalog(json.loads(previous_payload))
                load_catalog(data)
            except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
                log.warning("Keeping the existing catalog after a failed refresh: %s", error)
                refresh_status = "failed"
            else:
                with db:
                    # An expired attempt must never overwrite a more recent refresh.
                    attempt = now.isoformat()
                    saved = db.execute(
                        "DELETE FROM catalog_refresh WHERE id = 1 AND last_attempt_at = ?", (attempt,),
                    )
                    if saved.rowcount:
                        db.execute(
                            "INSERT INTO catalog_versions (week_start, captured_at, payload) VALUES (?, ?, ?)",
                            (week_start, attempt, json.dumps(data, ensure_ascii=False)),
                        )
                        refresh_status = "updated"

        version_id, week, captured_at, payload = _read_version(db)
        status = "current" if week and week >= week_start else "stale"
        return CatalogVersion(version_id, captured_at, status, load_catalog(json.loads(payload)), refresh_status)
