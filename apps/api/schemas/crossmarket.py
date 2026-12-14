"""Reviewer decisions on cross-market evidence."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.crossmarket.applicability import NoticeType, Scope

# same_lot: the reviewer checked that both notices name the same lot of the same product.
# same_product: same product or presentation, but no shared lot is established.
# not_same: the shared code or firm is a coincidence.
# unsure: the evidence cannot settle it yet.
LinkDecision = Literal["same_lot", "same_product", "not_same", "unsure"]


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notice_type: NoticeType
    scope: Scope
    note: str = Field(default="", max_length=2000)


class LinkReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: LinkDecision
    note: str = Field(default="", max_length=2000)
