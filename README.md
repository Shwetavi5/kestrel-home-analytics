# Kestrel Home Analytics

A production-style batch data platform for a fictional e-commerce brand, **Kestrel Home**.
It closes a 4–7% net-revenue gap between Finance and Growth caused by late refunds,
attributes churn to the plan a customer actually held, and tests whether late deliveries
drive churn.

**Stack:** Python · Postgres · Docker · Apache Airflow 3 · dbt · BigQuery · GitHub Actions

> Status: **Week 1 in progress.** The orders source database and its simulator are built.
> The payments API, event stream, extractors, dbt models and Airflow DAGs follow.

## What runs today

| Component | What it does |
| --- | --- |
| `postgres` | The shop's operational database (`shop` schema): customers, subscriptions, orders, order lines, products, shipments |
| `orders-generator` | Simulates the business: generates 18 months of history, then keeps writing new orders, plan changes, deliveries and churn in real time |

All data is synthetic. Messiness is controlled by [`config/chaos.yaml`](config/chaos.yaml).
One effect is **planted on purpose**: customers whose first delivery is more than 3 days late
churn 2.5× more often. The analytics layer must rediscover it from the data.

## Run it

Requires Docker Desktop.

```bash
make up       # start Postgres + generator (first run backfills history; watch with `make logs`)
make counts   # row counts and the simulated clock
make psql     # SQL shell on the source database
make down     # stop (data is kept); `make reset` wipes it
```

Postgres is exposed on `localhost:55432` (change `POSTGRES_HOST_PORT` in `.env` if that port is taken) (user `kestrel`, password in `.env`).

## Design notes

- **Two clocks.** Business timestamps (`ordered_at`, `delivered_at`, …) follow the simulated
  clock. `updated_at` is set by a database trigger from the real clock. Extractors load
  incrementally on `updated_at`, just as they would against a real app database.
- **Things change in place.** Plans, loyalty tiers, regions and prices are overwritten, and
  customers are soft-deleted. This is the problem SCD Type 2 dimensions will solve.
- **Hidden truth.** Planned delivery times live in a separate `sim` schema that is never
  extracted, so a delivery date only appears once it happens.
- **Least privilege.** The extractor will connect as a read-only `extractor` role.

## Incidents and fixes

| Symptom | Root cause | Fix |
| --- | --- | --- |
| Backfill got slower every simulated day; `pg_stat_user_tables` showed no activity at all | The first query opened an implicit transaction that never committed, so every per-tick `conn.transaction()` became a savepoint inside one giant transaction. Postgres tracks only 64 subtransactions in memory, then falls back to slow lookups. | Connect with `autocommit=True`, so each tick is its own committed transaction |
| Generator crashed with `Permission denied` on its own script | Files on the host were readable only by their owner, and the container runs as a non-root user | `COPY --chmod=0644` in the Dockerfile |
| `make up` failed: port already in use | A local Postgres was already using the host port | Host port is configurable via `POSTGRES_HOST_PORT`, default 55432 |

## Roadmap

- [x] Week 1a: repo skeleton, Postgres source, orders simulator
- [ ] Week 1b: payments mock API and app-event files
- [ ] Week 1c: idempotent extract/load to GCS + BigQuery, CI v1
- [ ] Week 2: dbt staging, SCD2 snapshots, star schema, tests
- [ ] Week 3: Airflow 3 DAGs with Cosmos, chaos mode
- [ ] Week 4: Slim CI/CD, cost optimization, dashboards
