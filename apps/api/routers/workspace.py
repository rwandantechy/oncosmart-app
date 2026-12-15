"""Research workspace reads. Every route here requires a verified access token."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse

from ..core import content, settings
from ..dependencies import ADMIN, WORKSPACE, current_user, is_admin, require_admin
from ..schemas.auth import SessionUser
from ..schemas.drugs import DrugsResponse
from ..schemas.research import ResearchQuestion
from ..schemas.review import ReviewActionResult, ReviewItem, ReviewPage, ReviewUpdate
from ..services import alerts, drugs, insights, notice_summary, research, review

router = APIRouter(tags=["workspace"], dependencies=WORKSPACE)


@router.get("/api/drugs", response_model=DrugsResponse)
def oncology_drugs() -> dict:
    """NCI oncology drug names used for notice matching (Atlas-backed)."""
    try:
        return drugs.catalog()
    except (drugs.Missing, drugs.StoreUnavailable) as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=content.ERRORS["drugs_unavailable"],
        ) from error


@router.get("/api/dataset")
def dataset() -> dict:
    found = insights.dataset()
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=content.ERRORS["no_active_snapshot"],
        )
    return found


@router.get("/api/insights/summary")
def insights_summary() -> dict:
    return insights.summary()


@router.get("/api/insights/sources")
def insight_sources() -> list[dict]:
    return insights.sources()


@router.get("/api/insights/timeline")
def insight_timeline() -> dict:
    return insights.timeline()


@router.get("/api/insights/completeness")
def insight_completeness() -> list[dict]:
    return insights.completeness()


@router.get("/api/insights/research")
def insight_research() -> dict:
    return insights.research_brief()


@router.get("/api/insights/report.csv")
def download_report() -> StreamingResponse:
    return StreamingResponse(
        iter([alerts.report_csv()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={settings.REPORT_FILENAME}"},
    )


@router.post("/api/research/ask")
def ask_research_question(payload: ResearchQuestion, user: SessionUser = Depends(current_user)) -> dict:
    can_review = is_admin(user)
    if payload.review_record_id and not can_review:
        raise HTTPException(status.HTTP_403_FORBIDDEN, content.ERRORS["admin_required"])
    try:
        return research.answer(
            payload.question.strip(), can_review=can_review, review_record_id=payload.review_record_id,
            history=[turn.model_dump() for turn in payload.history],
        )
    except (review.NotFound, review.ReadUnavailable) as error:
        raise _review_error(error) from error


@router.get("/api/review/pending", dependencies=ADMIN, response_model=ReviewPage)
def review_pending(include_screened: bool = False) -> dict:
    return review.pending(include_screened=include_screened)


def _review_error(error: Exception) -> HTTPException:
    if isinstance(error, review.PublicationDisabled):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if isinstance(error, (review.ReadUnavailable, review.WriteUnavailable)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error) or content.ERRORS["review_write_unavailable"],
        )
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=content.ERRORS["review_not_found"],
    )


@router.get("/api/review/{record_id}", dependencies=ADMIN, response_model=ReviewItem)
def review_detail(record_id: str) -> dict:
    try:
        return review.pending_item(record_id)
    except (review.NotFound, review.ReadUnavailable) as error:
        raise _review_error(error) from error


@router.post("/api/review/{record_id}/summary", dependencies=ADMIN)
def review_summary(record_id: str) -> dict:
    try:
        record = review.pending_item(record_id)
    except (review.NotFound, review.ReadUnavailable) as error:
        raise _review_error(error) from error
    return notice_summary.summarize(record)


@router.patch("/api/review/{record_id}", dependencies=ADMIN, response_model=ReviewItem)
def review_update(record_id: str, payload: ReviewUpdate) -> dict:
    fields = payload.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=content.ERRORS["invalid_request"].format(reason="no fields to update"),
        )
    try:
        return review.update(record_id, fields)
    except (review.NotFound, review.WriteUnavailable) as error:
        raise _review_error(error) from error


@router.post("/api/review/{record_id}/approve", response_model=ReviewActionResult)
def review_approve(record_id: str, user: SessionUser = Depends(require_admin)) -> dict:
    try:
        return review.approve(record_id, user.id)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (review.NotFound, review.WriteUnavailable) as error:
        raise _review_error(error) from error


@router.post("/api/review/{record_id}/reject", response_model=ReviewActionResult)
def review_reject(record_id: str, user: SessionUser = Depends(require_admin)) -> dict:
    try:
        return review.reject(record_id, user.id)
    except (review.NotFound, review.WriteUnavailable) as error:
        raise _review_error(error) from error


@router.delete("/api/review/{record_id}", dependencies=ADMIN, response_model=ReviewActionResult)
def review_delete(record_id: str) -> dict:
    try:
        return review.remove(record_id)
    except (review.NotFound, review.WriteUnavailable) as error:
        raise _review_error(error) from error
