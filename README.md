# Fund Look-Through Service

Exact look-through exposure for fund-of-fund holdings, served over FastAPI and
stored in SQLite. Given one fund's holdings report, the service unwinds
fund-of-fund positions to the underlying securities, merges duplicate securities
by weight, and reports anything it cannot pierce as an explicit unresolved
bucket. All weights are exact rationals; results always sum to exactly `1`.

## Requirements

- Python 3.11+
- Docker + Docker Compose (only for the containerised run)

## Run with Docker Compose

```bash
docker compose up --build
```

The API listens on `http://127.0.0.1:8000`. Interactive OpenAPI docs are at
`/docs`; liveness is `/health`. SQLite lives on the named volume `fund-data`.

Then run the end-to-end demonstration:

```bash
python3 demo/demo.py http://127.0.0.1:8000
```

The demo seeds circular holdings, an exitless loop, a backfilled fund, a
rejected report, and a query running while another client keeps amending a
report. It asserts the expected exact fractions along the way and prints
`DEMO OK` at the end.

## Run locally without Docker

```bash
python3 -m pip install -r requirements.txt
FUND_DB_PATH=./data/funds.sqlite3 uvicorn app.main:app --port 8000
```

## Tests

```bash
python3 -m pip install pytest httpx
python3 -m pytest tests -q
```

## API

Weights are accepted as integers, exact decimal strings (`"0.25"`) or ratio
strings (`"1/3"`). JSON floats are rejected: `0.1` cannot be represented
exactly and would break the sum-to-one guarantee. Every weight in a response is
rendered as `"numerator/denominator"`.

### Registering a fund

`PUT /funds/{fund_id}` marks an identifier as a fund. This matters for the
report: a referenced identifier that is registered (or has a stored report) but
has no report in the queried snapshot is treated as an unresolved missing fund,
not as a terminal security.

```bash
curl -X PUT http://127.0.0.1:8000/funds/FUND-ALPHA
```

### Submitting a report

`PUT /funds/{fund_id}/report` replaces the fund's complete holdings table.

```bash
curl -X PUT http://127.0.0.1:8000/funds/FUND-ALPHA/report \
  -H 'Content-Type: application/json' \
  -d '{
        "holdings": [
          {"security_id": "FUND-BETA", "weight": "1/2"},
          {"security_id": "BOND-2029", "weight": "1/4"},
          {"security_id": "EQUITY-XYZ", "weight": "1/4"}
        ]
      }'
```

Rules, enforced before anything is written:

- every weight is a positive exact fraction;
- no security appears twice in one report;
- the weights sum to exactly `1`;
- a rejected report returns `409` and leaves the previously accepted report
  untouched.

On acceptance the response carries the new `version`. The write is one SQLite
transaction: readers never observe a half-submitted table.

### Reading a report

```bash
curl http://127.0.0.1:8000/funds/FUND-ALPHA/report
curl http://127.0.0.1:8000/funds
```

### Look-through query

`GET /funds/{fund_id}/exposure` returns:

- `exits`: every terminal security reachable through the holdings, merged across
  paths, with its exact total weight;
- `unresolved`: weight that cannot be pierced, as either
  - `kind: "missing"` — one fund whose report is absent from the snapshot, with
    `trapped_weight` and the `referenced_by` funds; or
  - `kind: "cycle"` — a strongly connected group of funds with no exit at all,
    with its `fund_ids`, `trap_weight`, and `entered_from`;
- `total_exit_weight` + `total_unresolved_weight` = `grand_total_weight` =
  `1/1`;
- `funds_considered` and `reports_used` (fund id → report version) show exactly
  which reports the answer was built from, plus `snapshot_version`.

Only reports reachable from the target are read. One look-through runs in a
single SQLite read transaction (WAL snapshot), so every table it uses comes from
one committed state: concurrent submissions or corrections during the query
are invisible to it, and become visible on the next query.

## How circular holdings are handled

A fund report is a row-stochastic transition matrix over funds and terminal
securities. Exposure of the target to each terminal security is its absorption
probability. Funds are grouped into strongly connected components:

- an acyclic chain is followed directly;
- a component with exits forms a linear system `(I − Q)·A = R`, solved exactly
  by fraction-free elimination, which accounts for all repeated round trips
  through the loop;
- a component with no outgoing edge at all keeps its entering mass forever and
  is reported as an unresolved cycle group;
- a fund without a report in the snapshot is an unresolved sink.

Because each accepted report has positive weights summing to exactly 1, the
exits and unresolved buckets always add up to exactly 1 — no rounding, no
silent leakage.

## Layout

```
app/
  main.py            FastAPI routes and error mapping
  models.py          Pydantic request/response schemas
  repository.py      SQLite schema, atomic writes, read snapshots
  engine.py          reachability, SCCs, look-through assembly
  exact_linalg.py    fraction-free exact linear solver
  fractions_util.py  exact weight parsing/formatting
demo/demo.py         end-to-end demonstration script
tests/               pytest suite (39 tests)
Dockerfile, docker-compose.yml
```
