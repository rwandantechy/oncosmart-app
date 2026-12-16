"""Compatibility entry point for collection and oncology catalogue refresh."""

import argparse
import os
from datetime import date

from src.pipeline.main import main
from src.scrapers.base import BaseScraper

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--update-drug-database", action="store_true")
    args = parser.parse_args()
    if args.update_drug_database:
        BaseScraper().fetch_oncology_drug_names()
    else:
        if args.start_date:
            os.environ["PIPELINE_START_DATE"] = args.start_date.isoformat()
        raise SystemExit(main([]))
