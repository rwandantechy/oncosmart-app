"""Public product tools and administrator-only stewardship."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import ValidationError

from src.pipeline import settings as ingest_settings

from ..db import mongo, snapshot
from ..dependencies import ADMIN, require_admin
from ..schemas import product as schema
from ..schemas.auth import SessionUser
from ..services import alerts, countries, product, publication

router = APIRouter(tags=["products"])
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
MAX_CONCERN_BODY = 3 * 1024 * 1024
Reference = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
Admin = Annotated[SessionUser, Depends(require_admin)]
Offset = Annotated[int, Query(ge=0, le=100000)]


def private(response: Response):
    response.headers.update(PRIVATE_HEADERS)


admin = APIRouter(
    prefix="/api/admin/product",
    tags=["product administration"],
    dependencies=[*ADMIN, Depends(private)],
)


def published_notice(record_id):
    record = alerts.get(record_id)
    if record is None:
        raise HTTPException(404, "Published notice not found.")
    return record


@router.get("/api/market-resources")
def market_resources():
    return product.market_resources()


@router.get("/api/countries")
def country_catalog(response: Response):
    catalog = countries.country_catalog()
    response.headers["Cache-Control"] = "public, max-age=3600" if catalog else "public, max-age=300"
    return {"countries": catalog}


@router.get("/api/coverage")
def coverage():
    counts = {
        row["source_id"]: row
        for row in snapshot.rows(
            "SELECT source_id, COUNT(*) AS published_count, "
            "MAX(publish_date) AS latest_publication "
            "FROM alerts GROUP BY source_id"
        )
    }
    runs = {}
    if publication.enabled():
        runs = {
            run["_id"]: run
            for run in publication.source_runs().find(
                {}, {"last_success_at": 1, "last_result": 1, "started_at": 1}
            )
        }
    return [
        {
            "id": source["id"],
            "name": source["org"],
            "published_count": counts.get(source["id"], {}).get("published_count", 0),
            "latest_publication": counts.get(source["id"], {}).get("latest_publication"),
            "last_success_at": runs.get(source["id"], {}).get("last_success_at"),
            "last_result": runs.get(source["id"], {}).get("last_result"),
            "last_attempt_at": runs.get(source["id"], {}).get("started_at"),
        }
        for source in ingest_settings.load_sources()
    ]


@router.get("/api/alerts/{record_id}/registrations")
def registration_matches(record_id: str):
    alert = published_notice(record_id)
    return product.visible_matches(alert) if mongo.uri() else []


@router.post("/api/concerns", status_code=201, dependencies=[Depends(private)])
async def submit_concern(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_CONCERN_BODY:
            raise HTTPException(413, "The report is too large. Each photo must be 1 MB or smaller.")
        data.extend(chunk)
    try:
        form = schema.Concern.model_validate_json(data)
    except ValidationError as error:
        raise HTTPException(
            422, "Check the product fields, confirmation, and supported photo formats."
        ) from error
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(
        product.submit_concern, form, request.client.host if request.client else "unknown"
    )


@router.post("/api/concerns/{reference}/profile", dependencies=[Depends(private)])
def register_profile(reference: Reference, form: schema.ReporterProfile):
    return product.save_profile(reference, form)


@admin.get("/registrations")
def list_registrations(offset: Offset = 0):
    return product.list_records(product.REGISTRATIONS, offset=offset)


@admin.get("/registrations/search")
def search_registrations(
    country: Annotated[str, Query(min_length=1, max_length=160)],
    q: Annotated[str, Query(min_length=2, max_length=160)],
):
    return product.search_registrations(country, q)


@admin.put("/registrations")
def save_registration(form: schema.Registration, user: Admin, preserve_existing: bool = False):
    return product.save_registration(form, user.id, preserve_existing=preserve_existing)


@admin.get("/matches")
def list_matches(offset: Offset = 0):
    return product.list_records(product.MATCHES, offset=offset)


@admin.put("/alerts/{record_id}/registrations")
def match_registration(record_id: str, form: schema.MatchConfirmation, user: Admin):
    return product.confirm_match(published_notice(record_id), form, user.id)


@admin.delete("/matches/{match_id}")
def remove_match(match_id: str, user: Admin):
    result = mongo.collection(product.MATCHES).update_one(
        {"_id": match_id},
        {"$set": {"active": False, "updated_at": publication.now(), "updated_by": user.id}},
    )
    if not result.matched_count:
        raise HTTPException(404, "Match not found.")
    return {"id": match_id}


@admin.post("/alerts/{record_id}/correction")
def request_correction(record_id: str, user: Admin):
    publication.correction(published_notice(record_id), user.id)
    return {"record_id": record_id, "status": "pending"}


@admin.post("/alerts/{record_id}/withdraw")
def withdraw_notice(record_id: str, form: schema.Reason, user: Admin):
    if not publication.enabled():
        raise HTTPException(503, "Enable live publication before withdrawing a notice.")
    publication.withdraw(published_notice(record_id), form.reason, user.id)
    return {"record_id": record_id, "status": "withdrawn"}


@admin.get("/alerts/{record_id}/history")
def publication_history(record_id: str):
    row = publication.review_records().find_one({"_id": record_id}, {"history": 1})
    return row.get("history", []) if row else []


@admin.get("/publication/history")
def recent_publication_history():
    rows = (
        publication.review_records()
        .find(
            {"history": {"$exists": True}},
            {
                "product_name": 1,
                "status": 1,
                "history": {"$slice": -1},
            },
        )
        .sort("history.at", -1)
        .limit(30)
    )
    return [
        {
            "record_id": row["_id"],
            "product_name": row.get("product_name")
            or row["history"][-1].get("notice", {}).get("product_name"),
            "status": row["status"],
            "last_event": row["history"][-1],
        }
        for row in rows
        if row.get("history")
    ]


@admin.get("/concerns")
def list_concerns(offset: Offset = 0):
    return product.list_records(product.PRIVATE_FLAGS, exclude=("photos",), offset=offset)


@admin.patch("/concerns/{reference}")
def update_concern(reference: Reference, form: schema.ConcernReview, user: Admin):
    result = mongo.collection(product.PRIVATE_FLAGS).update_one(
        {"_id": reference},
        {"$set": {**form.model_dump(), "updated_at": publication.now(), "updated_by": user.id}},
    )
    if not result.matched_count:
        raise HTTPException(404, "Concern not found.")
    return {"reference": reference, "status": form.status}


@admin.get("/concerns/{reference}/photos/{index}")
def concern_photo(reference: Reference, index: Annotated[int, Path(ge=0, le=1)]):
    row = mongo.collection(product.PRIVATE_FLAGS).find_one({"_id": reference}, {"photos": 1})
    photos = row.get("photos", []) if row else []
    if index >= len(photos):
        raise HTTPException(404, "Photo not found.")
    photo = photos[index]
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[photo["mime_type"]]
    return Response(
        content=photo["data"],
        media_type=photo["mime_type"],
        headers={
            **PRIVATE_HEADERS,
            "Content-Disposition": f'attachment; filename="product-photo-{index + 1}.{extension}"',
        },
    )


@admin.get("/partners")
def list_partners(offset: Offset = 0):
    return product.list_records(product.PARTNERS, offset=offset)


@admin.post("/partners", status_code=201)
def create_partner(form: schema.PartnerAgreement, user: Admin):
    return product.save_partner(form, user.id)


@admin.put("/partners/{agreement_id}")
def update_partner(agreement_id: UUID, form: schema.PartnerAgreement, user: Admin):
    return product.save_partner(form, user.id, agreement_id.hex)
