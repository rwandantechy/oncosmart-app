"""Public medicine-alert search. No session: patients must be able to read notices."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from fastapi.responses import RedirectResponse

from src.crossmarket.applicability import hints

from ..core import content
from ..dependencies import WORKSPACE
from ..schemas.alerts import Alert, AlertFilters
from ..services import alerts, insights
from ..services.grounded_ai import explain_alert_record
from ..services.source_links import (
    FDA_DRUG_RECALL_PATTERN,
    fda_enforcement_record,
    fda_recall_data_url,
    resolve_fda_recall_event,
)

router = APIRouter(tags=["alerts"])


def public_check_kind(reason: str | None) -> str:
    """Use explicit notice wording to select a checklist, with a neutral default."""
    matched = hints(reason)
    if len(matched) == 1:
        return matched[0].notice_type
    text = (reason or "").casefold().strip()
    if not matched and text.startswith(("labeling:", "labelling:")):
        return "labelling"
    if not matched and text.startswith(("product quality", "product mix-up", "quality defect")):
        return "quality_defect"
    return "unclear"


@router.get("/api/alerts")
def list_alerts(filters: Annotated[AlertFilters, Depends(AlertFilters.as_query)]) -> dict:
    page = alerts.search(filters)
    for record in page["items"]:
        record["public_check_kind"] = public_check_kind(record.get("reason"))
        _, fallback = fda_enforcement_record(record.get("source_id"), record.get("source_url"))
        if fallback:
            record["source_fallback_url"] = fallback
    return page


@router.get("/api/alerts/geo")
def alert_geo() -> dict:
    """Public filter options from the same notices served by search."""
    regulators = {row["reporting_regulator"] for row in insights.sources()}
    return {
        "countries": insights.country_counts(),
        "regulators": sorted(filter(None, regulators)),
    }


@router.get("/api/alerts/fda/{recall_number}/source", response_class=RedirectResponse)
def fda_recall_source(
    recall_number: Annotated[str, Path(pattern=f"^{FDA_DRUG_RECALL_PATTERN}$")],
) -> RedirectResponse:
    event_url = resolve_fda_recall_event(recall_number)
    return RedirectResponse(
        event_url or fda_recall_data_url(recall_number),
        status_code=status.HTTP_302_FOUND,
        headers={"Cache-Control": "public, max-age=3600" if event_url else "no-store"},
    )


@router.get("/api/alerts/{record_id}", response_model=Alert)
def alert_detail(record_id: str) -> Alert:
    record = alerts.get(record_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=content.ERRORS["alert_not_found"],
        )
    return Alert(**record)


@router.post("/api/alerts/{record_id}/explain", dependencies=WORKSPACE)
def explain_alert(record_id: str) -> dict:
    record = alerts.get(record_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=content.ERRORS["alert_not_found"],
        )
    return explain_alert_record(record)
