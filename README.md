# Metrolima MCP

Station-to-station trip planner for the Metropolitano de Lima. It runs locally over `stdio` using the [official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk). Station names, service names, direction labels, and traveler-facing messages are in Spanish.

## Getting started

From the project directory, use Python 3.11 or later with the `America/Lima` time zone available on your system.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Configure your MCP client to launch `metrolima-mcp`. Replace the example path with the absolute path to your virtual environment.

```json
{
  "mcpServers": {
    "metrolima": {
      "command": "/path/to/project/.venv/bin/metrolima-mcp"
    }
  }
}
```

Try asking «Estoy en Central y quiero ir a Benavides el lunes a las 7:30». The client can call `plan_trip` with these arguments.

```json
{"origin": "Central", "destination": "Benavides", "date": "lunes", "time": "07:30"}
```

`date` and `time` are optional. Each omitted value comes from the server's current clock in `America/Lima`. `date` accepts `YYYY-MM-DD`, `hoy`, `mañana`, or a weekday in Spanish. A weekday selects its next occurrence, including today. `time` accepts any valid 24-hour `HH:MM` value. `search_stations` accepts a partial `query`, such as `canada`. Omit `query` to list the available stations.

Each leg includes the boarding station, service, direction, terminus, and alighting station. Set `include_schedule_exclusions` to `true` on `plan_trip` to include `excluded_by_schedule` separately from recommendations. A leg with `service_start` and `service_end` set to `null` has no active operating window at the requested time.

## Architecture

```mermaid
flowchart LR
    Client["MCP client"] -->|stdio| Server["MCP server"]
    Server --> Storage["Catalog storage"]
    Storage --> Database["SQLite version history"]
    Storage -->|when a refresh is due| Scraper["HTML scraper"]
    Scraper --> Website["MetroLima.info"]
    Storage --> Catalog["Station and service catalog"]
    Catalog -->|initial data| Seed["Bundled JSON"]
    Server --> Planner["Trip planner"]
    Planner -->|reads| Catalog
```

| Module | Responsibility |
|---|---|
| [`server.py`](src/metrolima_mcp/server.py) | Exposes the MCP tools and parses local departure dates and times. |
| [`storage.py`](src/metrolima_mcp/storage.py) | Refreshes the catalog and stores complete versions in SQLite. |
| [`scraper.py`](src/metrolima_mcp/scraper.py) | Reads `robots.txt`, extracts ordered stops and operating windows, and validates the result. |
| [`catalog.py`](src/metrolima_mcp/catalog.py) | Loads the catalog and resolves station names and aliases, including spelling without accents. |
| [`planner.py`](src/metrolima_mcp/planner.py) | Finds direct trips and trips with one transfer using the in-memory catalog. |

The [seed catalog](src/metrolima_mcp/data/trunk_network.json) covers Ruta C, Expreso 1, and Expreso 12. Each direction has its own stop list and weekly operating windows. Days are numbered from `0` (Monday) through `6` (Sunday). A window includes its start time and ends just before its closing time. For overnight services, days refer to when the window starts.

The planner returns up to three options ordered by fewest transfers and then fewest stops. If a direct trip exists, transfer options need to have fewer stops than the best direct trip. For each leg, the count includes the station where the traveler gets off and excludes the boarding station.

The planner evaluates published service windows at the requested departure time for every leg. The feeder network has a separate directory. Travelers should confirm that the bus stops at their station and that connections and special schedules apply, especially near closing time and on holidays. A traveler who provides an address or landmark is asked for the corresponding station.

## Refresh and history

The first query attempts a download. A successful download stays current until the following Monday at 00:00 in Lima. The first query that week triggers a refresh, even if it arrives later in the week. Refresh timing follows the current date in Lima. The tool arguments `date` and `time` apply to the requested trip.

The scraper discovers trunk services from the route directory and reads their individual route pages and the schedule table. It checks that stop counts match the route maps, verifies that the schedule covers the week, and resolves station names. For EX1, it uses the ATU reference to reconcile the known direction labels and the 28 de Julio stop. A different published EX1 schedule requires review before the new catalog can be saved. [MetroLima.info schedules](https://metrolima.info/metropolitano/horario/) · [ATU reference](https://www.gob.pe/institucion/atu/noticias/1087204-atu-el-servicio-expreso-1-del-metropolitano-tambien-funcionara-los-domingos)

Every successful refresh stores a complete version in SQLite. Failed downloads and incomplete data leave the previous catalog in use. A later query can retry after one hour. Set `use_archived_data` to `true` on either tool to read the immediately preceding version directly from SQLite. `plan_trip` returns `catalog_version`, `catalog_captured_at`, and `catalog_status` (`current`, `stale`, or `archived`). The bundled seed has no download timestamp.

New databases are stored at `$XDG_DATA_HOME/metrolima-mcp/catalog.sqlite3` or `~/.local/share/metrolima-mcp/catalog.sqlite3`. Set `METROLIMA_DB` in the MCP server environment to choose a specific file. Existing installations with `catalogo.sqlite3` keep using that path. On first access, the server copies the legacy records into the English schema inside a transaction, preserving history IDs, timestamps, and refresh state. To update an existing installation, rerun `python -m pip install -e .` and restart the MCP client so it picks up `plan_trip`, `search_stations`, and their English argument names.

MetroLima.info publishes terms for reusing its content for learning. [Terms of use](https://metrolima.info/aviso-legal-y-terminos-de-uso/)

## Exercises for learning pathfinding

1. Model two routes using lists. The regular service runs `A → B → C` and the express runs `C → E`. Write a Python function that checks whether the origin comes before the destination in a single list. Try `A → C` and `C → A`.
2. Plan a trip from `A` to `E` by finding a station where both routes stop. The expected result is the regular service to `C`, then the express to `E`. Add a test with the express running in reverse and another with the express outside its operating hours.
3. Build a directed graph with `(station, service, direction)` as the state. Connect services where travelers can transfer. Try breadth-first search with equal edge costs. Once you have travel, waiting, and transfer times, implement Dijkstra with `heapq` and compare the routes each criterion selects.

## Tests

```bash
python -m unittest discover -s tests -v
```
