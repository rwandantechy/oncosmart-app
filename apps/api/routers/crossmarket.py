"""Administrator routes for phase 1 cross-market evidence."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from ..dependencies import ADMIN, require_admin
from ..schemas.auth import SessionUser
from ..schemas.crossmarket import Assessment, LinkReview
from ..services import crossmarket

PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
RecordId = Annotated[str, Path(min_length=1, max_length=200)]
Admin = Annotated[SessionUser, Depends(require_admin)]
UNAVAILABLE = "Saving cross-market reviews needs the MongoDB review store."


def private(response: Response):
    response.headers.update(PRIVATE_HEADERS)


router = APIRouter(
    prefix="/api/admin/crossmarket",
    tags=["cross-market evidence"],
    dependencies=[*ADMIN, Depends(private)],
)


@router.get("/alerts/{record_id}/candidates")
def candidates(record_id: RecordId, include_same_market: bool = False):
    try:
        return crossmarket.candidates(record_id, include_same_market)
    except crossmarket.NotFound as error:
        raise HTTPException(404, "Published notice not found.") from error


@router.post("/alerts/{record_id}/extraction")
def extraction(record_id: RecordId):
    try:
        return crossmarket.extract(record_id)
    except crossmarket.NotFound as error:
        raise HTTPException(404, "Published notice not found.") from error


@router.get("/lots")
def lots(lot: Annotated[str, Query(min_length=3, max_length=60)]):
    return crossmarket.notices_for_lot(lot)


@router.put("/alerts/{record_id}/assessment")
def save_assessment(record_id: RecordId, form: Assessment, user: Admin):
    try:
        return crossmarket.save_assessment(record_id, form, user.id, user.name or str(user.email))
    except crossmarket.ReviewsUnavailable as error:
        raise HTTPException(503, UNAVAILABLE) from error
    except crossmarket.NotFound as error:
        raise HTTPException(404, "Published notice not found.") from error


@router.put("/alerts/{record_id}/links/{other_id}")
def save_link_review(record_id: RecordId, other_id: RecordId, form: LinkReview, user: Admin):
    try:
        return crossmarket.save_link_review(
            record_id, other_id, form, user.id, user.name or str(user.email)
        )
    except crossmarket.ReviewsUnavailable as error:
        raise HTTPException(503, UNAVAILABLE) from error
    except crossmarket.NotFound as error:
        raise HTTPException(404, "Published notice not found.") from error
    except crossmarket.LinkMissing as error:
        raise HTTPException(
            409, "The current evidence no longer links these notices. Reload the candidates."
        ) from error
    except crossmarket.InvalidDecision as error:
        raise HTTPException(422, str(error)) from error
