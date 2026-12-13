# Metrolima MCP

Station-to-station trip planner for the Metropolitano de Lima. It supports `stdio` and [Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) through the official MCP Python SDK. Station names, service names, direction labels, and traveler-facing messages are in Spanish.

## Getting started

This branch contains the AI implementation. From the project directory, use Python 3.11 or later with the `America/Lima` time zone available on your system.

```bash
git switch codex/proyecto-completo-ia
python -m venv .venv
source .venv/bin/activate
python -m pip install .
```

The virtual environment now contains a copy of this branch, so you can switch back to `main` to work on your own implementation while your agents run this one. Configure your MCP client with the absolute paths to the executable and a dedicated test database. This example starts offline and initializes the database with the bundled network on first use.

```json
{
  "mcpServers": {
    "metrolima": {
      "command": "/path/to/project/.venv/bin/metrolima-mcp",
      "env": {
        "METROLIMA_OFFLINE": "1",
        "METROLIMA_DB": "/path/to/project/.venv/catalog-ia.sqlite3"
      }
    }
  }
}
```

Try asking «Estoy en Chimpu Ocllo y quiero ir a Matellini el lunes a las 7:30. ¿Dónde hago transbordo?». With a fresh test database the first option takes Expreso 13 to Estación Central and Expreso 1 to Terminal Matellini. The client can call `plan_trip` with these arguments.

```json
{"origin": "Chimpu Ocllo", "destination": "Matellini", "date": "lunes", "time": "07:30"}
```

`date` and `time` are optional. Each omitted value comes from the server's current clock in `America/Lima`. `date` accepts `YYYY-MM-DD`, `hoy`, `mañana`, or a weekday in Spanish. A weekday selects its next occurrence, including today. `time` accepts any valid 24-hour `HH:MM` value. `search_stations` accepts a partial `query`, such as `canada`. Omit `query` to list the available stations.

Each leg includes the boarding station, service, direction, terminus, and alighting station. Set `include_schedule_exclusions` to `true` on `plan_trip` to include `excluded_by_schedule` separately from recommendations. A leg with `service_start` and `service_end` set to `null` has no active operating window at the requested time.

The `sources` field on each leg contains links to route pages on `metrolima.info`. It can be empty when a leg has no route page.

Use a station's published name, an alias, or its catalog ID for `origin` and `destination`. For example, `Naranjal`, `Terminal Naranjal`, and `terminal-naranjal` resolve to the same station. `Estación Central` and `central` also resolve to the same station. The lookup ignores accents, case, and extra whitespace. Use `search_stations` for partial names, then pass an exact match to `plan_trip`.

## Run with Docker

To build the AI edition locally, run this command from this branch:

```bash
docker build -t docker.io/luiggip/metrolima-mcp:ia-0.1.3 .
```

Configure your MCP client to start the image over standard input and output. The named volume preserves the SQLite history across runs. The example uses the bundled data for offline testing. Remove the `-e` and `METROLIMA_OFFLINE=1` arguments to enable weekly refreshes.

```json
{
  "mcpServers": {
    "metrolima": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "-e", "METROLIMA_OFFLINE=1", "-v", "metrolima-ia:/data", "docker.io/luiggip/metrolima-mcp:ia-0.1.3"]
    }
  }
}
```

Podman supports the same build and run commands. Set the client's `command` to `podman` to use it.

Run `docker compose up -d` to start Streamable HTTP. Set the MCP client's endpoint to `http://127.0.0.1:8080/mcp` from the host or `http://mcp-metrolima:8080/mcp` from the Compose network. Set `METROLIMA_HOST_PORT` to change the published port on the host.

For Kubernetes, use the image's default entrypoint and set `TRANSPORT=http` and `PORT=8080`. To accept requests through a Service, set `METROLIMA_ALLOWED_HOSTS` to the comma-separated names and ports that clients use, such as `mcp-metrolima:8080,mcp-metrolima.assistant.svc.cluster.local:8080`. HTTP listens on all interfaces inside the image and on loopback for a local package installation. Set `HOST` to override the bind address. The HTTP endpoint is intended for a trusted network.

## Architecture

```mermaid
flowchart LR
    Client["MCP client"] -->|stdio or HTTP| Server["MCP server"]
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
| [`planner.py`](src/metrolima_mcp/planner.py) | Finds directed paths through the operating services and ranks the itineraries. |

The bundled snapshot covers the 19 services in the trunk directory, with 44 stations and 33 service directions. Each direction has an ordered list of stops and weekly operating windows. Days are numbered from `0` (Monday) through `6` (Sunday). A window includes its start time and ends just before its closing time. Multiple non-overlapping windows can apply to the same day. For overnight services, days refer to when the window starts. [Seed catalog](src/metrolima_mcp/data/trunk_network.json) · [MetroLima.info route directory](https://metrolima.info/metropolitano/rutas/)

The planner returns up to three distinct service combinations, ordered by fewest transfers and then fewest stops. It searches the station graph backwards from the destination to find the minimum number of rides and considers paths with that many rides. For a direct trip it also considers one-transfer alternatives that save stops. Paths follow the published direction and visit each station at most once. The stop count includes the alighting station and excludes the boarding station. Optional schedule exclusions use the same search depth rule on the full network.

The planner evaluates published service windows at the requested departure time for every leg. The feeder network has a separate directory. Travelers should confirm that the bus stops at their station and that connections and special schedules apply, especially near closing time and on holidays. A traveler who provides an address or landmark is asked for the corresponding station.

## Refresh and history

With `METROLIMA_OFFLINE=1`, the server reads the latest local catalog and skips network requests. A new database starts with the bundled snapshot, reported as `stale` until a successful refresh. To enable online updates, remove `METROLIMA_OFFLINE` from the client configuration and restart the server. The first query then attempts a download. A successful download stays current until the following Monday at 00:00 in Lima. The first query that week triggers a refresh, even if it arrives later in the week. Refresh timing follows the current date in Lima. The tool arguments `date` and `time` apply to the requested trip.

The scraper discovers trunk services from the route directory and reads their individual route pages and the schedule table. It checks that stop counts match the route maps, verifies that the schedule covers the week, and resolves station names. For EX1, it uses the ATU reference to reconcile the known direction labels and the 28 de Julio stop. A different published EX1 schedule requires review before the new catalog can be saved. [MetroLima.info schedules](https://metrolima.info/metropolitano/horario/) · [ATU reference](https://www.gob.pe/institucion/atu/noticias/1087204-atu-el-servicio-expreso-1-del-metropolitano-tambien-funcionara-los-domingos)

For Súper Expreso Norte from Naranjal to Central, the catalog uses separate weekday windows of 05:00–10:00 and 16:30–20:30. On upgrade, the server corrects the known morning-only entry in the active SQLite catalog. [ATU route and afternoon service](https://www.gob.pe/institucion/atu/noticias/1080993-desde-este-28-de-diciembre-el-superexpreso-norte-tendra-nuevas-paradas-en-estaciones-del-centro-de-lima)

Every successful refresh stores a complete version in SQLite. Failed downloads and incomplete data leave the previous catalog in use. A later query can retry after one hour. Set `use_archived_data` to `true` on `plan_trip` or `search_stations` to read the immediately preceding version. `plan_trip` returns `catalog_version`, `catalog_captured_at`, and `catalog_status` (`current`, `stale`, or `archived`). The bundled seed has no download timestamp.

Ask your agent to refresh the Metropolitano catalog, or call `refresh_catalog` with `{}`. It uses the weekly download and validation flow even if the current catalog was downloaded this week. A successful refresh saves a new version and preserves the previous one. The result includes the version, capture time, and whether the refresh was updated, failed, deferred, or offline. The tool respects `METROLIMA_OFFLINE` and the retry delay after a failed download.

New databases default to `$XDG_DATA_HOME/metrolima-mcp/catalog.sqlite3` or `~/.local/share/metrolima-mcp/catalog.sqlite3`. Set `METROLIMA_DB` in the MCP server environment to choose a specific file. Existing installations with `catalogo.sqlite3` keep using that path. On first access, the server copies the legacy records into the English schema inside a transaction, preserving history IDs, timestamps, and refresh state. To update the installed copy, rerun `python -m pip install .` from this branch and restart the MCP client.

MetroLima.info data. Copyright Vanaheimr Digital LLC. [Terms of use](https://metrolima.info/aviso-legal-y-terminos-de-uso/)

## Exercises for learning pathfinding

1. Model two routes using lists. The regular service runs `A → B → C` and the express runs `C → E`. Write a Python function that checks whether the origin comes before the destination in a single list. Try `A → C` and `C → A`.
2. Plan a trip from `A` to `E` by finding a station where both routes stop. The expected result is the regular service to `C`, then the express to `E`. Add a test with the express running in reverse and another with the express outside its operating hours.
3. Build a directed graph with `(station, service, direction)` as the state. Connect services where travelers can transfer. Try breadth-first search with equal edge costs. Once you have travel, waiting, and transfer times, implement Dijkstra with `heapq` and compare the routes each criterion selects.

## Tests

Run these from the virtual environment after installing the current revision. The suite includes an offline test that launches the installed executable and calls both tools with the official MCP client.

```bash
python -m unittest discover -s tests -v
```
