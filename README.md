# Oncology Medicine Report Dashboard

The API, public catalogue and review queue use MongoDB. The ingestion job collects oncology medicine notices from the sources configured in `src/pipeline/sources.json` and stages drafts for review.

## Run locally

Running the API and frontend together is documented in the workspace README one
directory up, which owns every Make target; the Makefile here only forwards to
it, so `make api` works from either directory. The rest of this file covers the
scrapers, which are specific to this repository.

Install the locked dependencies with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

Set `MONGODB_URI` and `MONGODB_DATABASE` for the API and the collector. Load the preserved historical notices and exclusions once, then run collection.

```bash
uv run python -m integrations.atlas.export_snapshot --if-needed
PIPELINE_START_DATE=2025-12-15 uv run python -m src.pipeline.main
```

Collection checks active ingredient names (International Nonproprietary Names,
or INNs) against the NCI cancer medicines catalog, including selected supportive
medicines. The collectors recognise brands linked to those ingredients. When
EMA supplies an active-substance field, the collector checks that field.
An INN entered in public search can also find published notices under known
brand names. The regulator's notice remains the source for the affected product,
formulation and batch.

To refresh the oncology drug list and brand aliases from the NCI:

```bash
PYTHONPATH=.:src uv run python src/main.py --update-drug-database
```

Raw source responses go to the configured capture directory. The workspace offers a CSV of the published MongoDB catalogue.

## Scheduled collection

GitHub Actions runs the collector daily at 06:43 UTC on the default branch. Configure the `MONGODB_URI` repository secret and the `MONGODB_DATABASE` repository variable to match the API deployment. A push to `main` that changes the collection workflow initializes the historical catalogue and backfills WHO, Ghana FDA, and AEMPS notices from December 15, 2025. Scheduled runs check all enabled sources over the last 30 days. Manual runs accept a different `start_date`.

## Run tests

```bash
EDM_TEST_MONGO_URI=mongodb://127.0.0.1:27017 uv run pytest
```

Configuration lives in `env.example`; copy it to `.env`, which is ignored.
Every operational value the API reads comes from the environment, so no key,
path, limit, or label is hardcoded.

## Ingest pipeline

The Prefect-style ingest path lives under `src/pipeline`. It reuses the
existing scrapers, can collect API/browser/Scrapy sources from a JSON registry,
saves original responses, validates with Pydantic, and routes failures into a
review queue.

```bash
cp src/pipeline/sources.example.json src/pipeline/sources.json
# edit sources.json, then in .env:
# PIPELINE_SOURCES_FILE=src/pipeline/sources.json

PYTHONPATH=.:src uv run python -m src.pipeline.main
PYTHONPATH=.:src uv run python -m src.pipeline.main --list-pending
PYTHONPATH=.:src uv run python -m src.pipeline.main --approve <record_id>
```

From the workspace root you can also run `make pipeline`.

Optional browser/Scrapy/Prefect extras:

```bash
uv sync --extra pipeline
uv run playwright install
```
