"""Reconcile isolated historical SQLite copies with archived regulator captures.

The source DB is opened read-only. Original rows are preserved in the output
copy. The audit table distinguishes evidence gaps from excluded records.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from src.pipeline.extract.api_map import make_record_id
from src.scrapers.eligibility import AffectedProduct, key, load_eligibility, publication_decision
from src.scrapers.fdausa import FDAUSAScraper
from src.scrapers.nafdac import NafDacScraper
from src.scrapers.oncology import CATALOG_PATH, OncologyMedicines

FDA_FILES = (
    "fda-case.json",
    "fda-window.json",
    "fda-events.json",
    "fda-100168.json",
    "fda-holdout.json",
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def write_csv(path, records):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def fda_rows(paths):
    return {
        row["recall_number"]: row
        for path in paths
        for row in read_json(path)["results"]
        if row["recall_number"]
    }


def fda_drafts(rows, tmp):
    scraper = FDAUSAScraper(datetime(2019, 1, 1))
    scraper.collect_candidates = True
    with patch.dict("os.environ", {"PIPELINE_RAW_DIR": str(tmp)}):
        with patch.object(scraper, "_fetch_all_openfda", return_value=list(rows)):
            return scraper.standardize()


def historical_product(row, by_event, canada, nafdac, legacy_matcher):
    url = row["source_url"]
    if row["source_id"] == "FDA_US":
        event = parse_qs(urlsplit(url).query).get("Event", [""])[0]
        raw = (row["more_info"] or "").strip()
        matching = [
            entry for entry in by_event[event] if raw.startswith(entry["product_description"])
        ]
        if len(matching) == 1:
            entry = matching[0]
            return AffectedProduct(
                name=entry["product_description"][:6000],
                source_url=url,
                source_key=entry["recall_number"],
                batches=[entry["code_info"]] if entry.get("code_info") else [],
                generic_names=entry.get("openfda", {}).get("generic_name", []),
            ), "archived FDA product description and recall number"
        # Legacy FDA collector put the product description at the start of
        # more_info. A legacy reason/title hit by itself is never evidence.
        if raw and url:
            return AffectedProduct(
                name=raw[:6000], source_url=url
            ), "retained legacy FDA product description"
    if row["source_id"] == "HEALTH_CANADA" and url in canada:
        entry = canada[url]
        product = (entry.get("Product") or "").strip()
        if product and ";" not in product and "\n" not in product:
            return AffectedProduct(
                name=product, source_url=url, source_key=str(entry["NID"])
            ), "archived Canada product field"
    if row["source_id"] == "NAFDAC_NG" and url in nafdac:
        choices = [
            (name, batches)
            for name, batches in nafdac[url]
            if (match := legacy_matcher.match(name))
            and key(match.label) == key(row["product_name"] or "")
        ]
        if len(choices) == 1:
            name, batches = choices[0]
            return AffectedProduct(
                name=name, source_url=url, batches=batches
            ), "archived NAFDAC affected-product row"
    return None, "no source field conclusively associates an affected product with this row"


def evaluate(records):
    labelled = [row for row in records if row["truth"] != "conditional"]
    tp = sum(row["truth"] == "eligible" and row["decision"] == "eligible" for row in labelled)
    fp = sum(row["truth"] == "excluded" and row["decision"] == "eligible" for row in labelled)
    fn = sum(row["truth"] == "eligible" and row["decision"] != "eligible" for row in labelled)
    tn = sum(row["truth"] == "excluded" and row["decision"] != "eligible" for row in labelled)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "false_positive_rate": fp / (fp + tn) if fp + tn else None,
        "false_negative_rate": fn / (fn + tp) if fn + tp else None,
        "held": sum(row["decision"] == "conditional" for row in records),
        "unscored": len(records) - len(labelled),
    }


def result(product, decision, status, record, provenance):
    return {
        "source": record["source_id"],
        "record_id": record["record_id"],
        "source_url": record["source_url"],
        "historic_label": record.get("product_name"),
        "affected_product": product.name if product else "",
        "source_key": product.source_key if product else "",
        "batches": "; ".join(product.batches) if product else "",
        "disposition": status,
        "reason": decision.reason,
        "provenance": provenance,
    }


def reconcile(source, table, output, captures, fda, discoveries, baseline):
    by_event = defaultdict(list)
    for row in fda.values():
        by_event[str(row["event_id"])].append(row)
    canada = {row["URL"]: row for row in read_json(captures / "canada.json")}
    nafdac = {}
    for name, slug in (
        (
            "mixed",
            "public-alert-no-015-2026-alert-on-confirmed-counterfeit-of-avastin-400mg-16ml-and-tecentriq-1200mg-20ml-in-nigeria/",
        ),
        (
            "mabthera",
            "public-alert-no-016-2026-alert-on-confirmed-counterfeit-of-mabthera-500mg-50ml-in-nigeria/",
        ),
    ):
        html = (captures / f"nafdac-{name}.html").read_bytes()
        nafdac["https://nafdac.gov.ng/" + slug] = NafDacScraper()._affected_rows(
            BeautifulSoup(html, "html.parser")
        )
    destination = output / f"reconciled-{table}.db"
    if destination.resolve() == source.resolve() or destination.exists():
        raise FileExistsError(
            f"Choose a fresh output directory instead of replacing {destination}."
        )
    matcher = load_eligibility()
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(destination) as copy:
            original.backup(copy)
            copy.row_factory = sqlite3.Row
            records = [
                dict(row)
                for row in copy.execute(f"SELECT * FROM {table} ORDER BY source_id, record_id")
            ]
            decisions = []
            known = set()
            for record in records:
                product, origin = historical_product(record, by_event, canada, nafdac, baseline)
                decision = matcher.classify(product)
                disposition = {
                    "eligible": "retained",
                    "excluded": "excluded",
                    "conditional": "uncertain",
                }[decision.status]
                decisions.append(result(product, decision, disposition, record, origin))
                if product:
                    # Exact recall numbers take precedence over the event link.
                    if record["source_id"] == "FDA_US" and product.source_key:
                        known.add((record["source_id"], product.source_key, "fda"))
                    known.add((record["source_id"], product.source_url, decision.ingredients))
            for record, product, origin in discoveries:
                decision = matcher.classify(product)
                identity = (record["source_id"], product.source_url, decision.ingredients)
                if record["source_id"] == "FDA_US" and product.source_key:
                    if (record["source_id"], product.source_key, "fda") in known:
                        continue
                    # Do not infer that an unknown event member is a new row.
                    if identity in known and any(
                        row["source_url"] == product.source_url and not row["source_key"]
                        for row in decisions
                    ):
                        continue
                elif identity in known:
                    continue
                if decision.status == "eligible":
                    decisions.append(result(product, decision, "newly_discovered", record, origin))
                    known.add(identity)
                    if record["source_id"] == "FDA_US" and product.source_key:
                        known.add((record["source_id"], product.source_key, "fda"))
            columns = list(decisions[0])
            copy.execute(
                "CREATE TABLE oncology_reconciliation ("
                + ", ".join(f"{col} TEXT" for col in columns)
                + ")"
            )
            copy.executemany(
                "INSERT INTO oncology_reconciliation VALUES ("
                + ", ".join("?" for _ in columns)
                + ")",
                [tuple(row[col] for col in columns) for row in decisions],
            )
            copy.execute(
                f"CREATE VIEW retained_oncology AS SELECT a.* FROM {table} a "
                "JOIN oncology_reconciliation r USING(record_id) WHERE r.disposition = 'retained'"
            )
    write_csv(output / f"reconciliation-{table}.csv", decisions)
    return {
        "source_rows": len(records),
        "dispositions": dict(Counter(row["disposition"] for row in decisions)),
        "by_source": {
            source: dict(
                Counter(row["disposition"] for row in decisions if row["source"] == source)
            )
            for source in sorted({row["source"] for row in decisions})
        },
    }


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    captures = args.audit / "reference"
    fda = fda_rows(captures / name for name in FDA_FILES)
    independent = fda_rows([args.independent])
    more = fda_rows([args.extra_independent]) if args.extra_independent else {}
    all_fda = {**fda, **independent, **more}
    baseline = OncologyMedicines.load(args.baseline_catalog, include_verified_aliases=False)
    matcher = load_eligibility()

    FDA = "FDA_US"
    positive = []
    draft_map = {}
    for draft in fda_drafts(all_fda.values(), args.output / "raw-replay"):
        draft_map[draft.affected_product.source_key] = draft
        if publication_decision(draft.model_dump(), CATALOG_PATH).status == "eligible":
            positive.append(
                (draft.model_dump(), draft.affected_product, "archived FDA enforcement product row")
            )

    # Supplement the historical store with official non-FDA positives from the
    # reviewed source captures. These names were transcribed in the audit.
    for case in read_csv(args.audit / "verified-sample.csv"):
        if case["source"] == FDA or case["manual_scope"] != "include":
            continue
        for index, field in enumerate(case["affected_products"].split(";")):
            product = AffectedProduct(name=field.split("|", 1)[0], source_url=case["notice_url"])
            if case["source"] == "MHRA_UPDATE":
                case["source"] = "MHRA_UK"
            record = {
                "source_id": case["source"],
                "source_url": case["notice_url"],
                "record_id": make_record_id(
                    case["source"],
                    "" if index == 0 else product.name.casefold(),
                    case["notice_url"],
                ),
                "product_name": product.name,
            }
            positive.append((record, product, "affected product verified in archived audit notice"))

    stats = {
        "public_snapshot": reconcile(
            args.snapshot, "alerts", args.output, captures, all_fda, positive, baseline
        ),
        "legacy_recalls": reconcile(
            args.legacy, "recalls", args.output, captures, all_fda, positive, baseline
        ),
    }
    development = []
    for case in read_csv(args.audit / "verified-sample.csv"):
        if case["source"] == FDA:
            actual = publication_decision(draft_map[case["source_key"]].model_dump())
        else:
            outcomes = [
                matcher.classify(
                    AffectedProduct(name=name.replace("|", " "), source_url=case["notice_url"])
                )
                for name in case["affected_products"].split(";")
                if name
            ]
            actual = next((outcome for outcome in outcomes if outcome.status == "eligible"), None)
            actual = actual or next(
                (outcome for outcome in outcomes if outcome.status == "conditional"), None
            )
            actual = actual or outcomes[0]
        development.append(
            {
                "source": case["source"],
                "source_key": case["source_key"],
                "truth": {"include": "eligible", "exclude": "excluded", "review": "conditional"}[
                    case["manual_scope"]
                ],
                "decision": actual.status,
                "reason": actual.reason,
            }
        )
    write_csv(args.output / "development-evaluation.csv", development)
    stats["development"] = evaluate(development)
    labelled_sets = [
        ("audit_holdout", args.audit / "fda-holdout-labels.csv"),
        ("independent", args.labels),
    ]
    if args.extra_labels:
        labelled_sets.append(("independent_2", args.extra_labels))
    for name, labels in labelled_sets:
        before = []
        after = []
        for case in read_csv(labels):
            raw = all_fda[case["source_key"]]
            product = raw["product_description"].split(",", 1)[0]
            older = baseline.match(product) or any(
                baseline.match(alias) for alias in raw.get("openfda", {}).get("generic_name", [])
            )
            decision = publication_decision(draft_map[case["source_key"]].model_dump())
            truth = {
                "include": "eligible",
                "exclude": "excluded",
                "review": "conditional",
                "eligible": "eligible",
                "excluded": "excluded",
            }[case["manual_scope"]]
            row = {"source_key": case["source_key"], "truth": truth, "product": product}
            before.append({**row, "decision": "eligible" if older else "excluded"})
            after.append(
                {
                    **row,
                    "decision": decision.status,
                    "reason": decision.reason,
                    "before": before[-1]["decision"],
                }
            )
        write_csv(args.output / f"{name}-evaluation.csv", after)
        stats[name] = {"before": evaluate(before), "after": evaluate(after)}
    (args.output / "reconciliation-summary.json").write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps(stats, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "snapshot",
        "legacy",
        "audit",
        "baseline-catalog",
        "independent",
        "labels",
        "output",
    ):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--extra-independent", type=Path)
    parser.add_argument("--extra-labels", type=Path)
    args = parser.parse_args()
    if bool(args.extra_independent) != bool(args.extra_labels):
        parser.error("Provide both --extra-independent and --extra-labels.")
    run(args)


if __name__ == "__main__":
    main()
