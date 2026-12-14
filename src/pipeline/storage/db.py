"""SQLite helpers for the approved recalls table and the review queue."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.pipeline import settings
from src.pipeline.models import DraftAlert, ReviewStatus


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or settings.database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def ensure_schema(connection: sqlite3.Connection) -> None:
    approved = settings.approved_table()
    review = settings.review_table()
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {approved} (
            record_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_org TEXT NOT NULL,
            source_url TEXT NOT NULL,
            product_name TEXT,
            source_country TEXT,
            manufacturer TEXT,
            distributor TEXT,
            publish_date TEXT,
            scraped_at TEXT NOT NULL,
            reason TEXT,
            more_info TEXT,
            affected_product TEXT
        )
        """
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {review} (
            record_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_org TEXT NOT NULL,
            source_url TEXT NOT NULL,
            product_name TEXT,
            source_country TEXT,
            manufacturer TEXT,
            distributor TEXT,
            publish_date TEXT,
            scraped_at TEXT NOT NULL,
            reason TEXT,
            more_info TEXT,
            status TEXT NOT NULL,
            validation_errors TEXT NOT NULL,
            extraction_method TEXT NOT NULL,
            raw_path TEXT,
            affected_product TEXT
        )
        """
    )
    ensure_affected_product_column(connection, approved)
    ensure_affected_product_column(connection, review)
    connection.commit()


def ensure_affected_product_column(connection: sqlite3.Connection, table: str) -> None:
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if "affected_product" not in columns:
        try:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN affected_product TEXT")
        except sqlite3.OperationalError:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "affected_product" not in columns:
                raise


def upsert_approved(connection: sqlite3.Connection, alert: DraftAlert) -> None:
    table = settings.approved_table()
    row = alert.as_drug_alert().model_dump()
    row["affected_product"] = alert.affected_product.model_dump_json() if alert.affected_product else None
    columns = list(row.keys())
    placeholders = ", ".join("?" * len(columns))
    updates = ", ".join(
        f"{column}=excluded.{column}"
        if column in {"source_id", "source_org", "source_url", "scraped_at"}
        else f"{column}=COALESCE(excluded.{column}, {table}.{column})"
        for column in columns
        if column != "record_id"
    )
    connection.execute(
        f"""
        INSERT INTO {table} ({", ".join(columns)})
        VALUES ({placeholders})
        ON CONFLICT(record_id) DO UPDATE SET {updates}
        """,
        tuple(row[column] for column in columns),
    )


def upsert_review(connection: sqlite3.Connection, alert: DraftAlert) -> None:
    table = settings.review_table()
    row = alert.model_dump()
    row["validation_errors"] = "|".join(alert.validation_errors)
    row["status"] = alert.status.value
    row["affected_product"] = json.dumps(row["affected_product"]) if alert.affected_product else None
    columns = list(row.keys())
    placeholders = ", ".join("?" * len(columns))
    connection.execute(
        f"""
        INSERT INTO {table} ({", ".join(columns)})
        VALUES ({placeholders})
        ON CONFLICT(record_id) DO UPDATE SET
          {", ".join(f"{column}=excluded.{column}" for column in columns if column != "record_id")}
        """,
        tuple(row[column] for column in columns),
    )


def list_pending(connection: sqlite3.Connection, *, include_screened=False) -> list[DraftAlert]:
    table = settings.review_table()
    cursor = connection.execute(
        f"SELECT * FROM {table} WHERE status IN (?, ?)",
        (ReviewStatus.pending.value, ReviewStatus.screened.value if include_screened else None),
    )
    drafts: list[DraftAlert] = []
    for row in cursor.fetchall():
        data = dict(row)
        data["affected_product"] = json.loads(data["affected_product"]) if data.get("affected_product") else None
        data["validation_errors"] = [
            part for part in (data.get("validation_errors") or "").split("|") if part
        ]
        drafts.append(DraftAlert(**data))
    return drafts


def get_review(connection: sqlite3.Connection, record_id: str) -> DraftAlert | None:
    table = settings.review_table()
    row = connection.execute(
        f"SELECT * FROM {table} WHERE record_id = ?",
        (record_id,),
    ).fetchone()
    if not row:
        return None
    data = dict(row)
    data["affected_product"] = json.loads(data["affected_product"]) if data.get("affected_product") else None
    data["validation_errors"] = [
        part for part in (data.get("validation_errors") or "").split("|") if part
    ]
    return DraftAlert(**data)


def set_review_status(
    connection: sqlite3.Connection, record_id: str, status: ReviewStatus
) -> None:
    table = settings.review_table()
    connection.execute(
        f"UPDATE {table} SET status = ? WHERE record_id = ?",
        (status.value, record_id),
    )


def approved_exists(connection: sqlite3.Connection, record_id: str) -> bool:
    table = settings.approved_table()
    row = connection.execute(
        f"SELECT 1 FROM {table} WHERE record_id = ? LIMIT 1",
        (record_id,),
    ).fetchone()
    return row is not None


def delete_review(connection: sqlite3.Connection, record_id: str) -> bool:
    table = settings.review_table()
    cursor = connection.execute(
        f"DELETE FROM {table} WHERE record_id = ?",
        (record_id,),
    )
    return cursor.rowcount > 0
