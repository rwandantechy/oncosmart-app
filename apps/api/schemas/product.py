"""Inputs for registry evidence, private flags, and partner agreements."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Line = Annotated[str, StringConstraints(strip_whitespace=True, max_length=250)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1800)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductIdentity(Input):
    brand: Short
    licence_holder: Short
    manufacturer: Short
    strength: Line = ""
    dosage_form: Line = ""


class Registration(ProductIdentity):
    country: Short
    registration_number: Short
    registry_url: HttpUrl
    checked_on: date
    active: bool = True
    agreement_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None


class MatchConfirmation(ProductIdentity):
    registration_id: Short
    evidence_url: HttpUrl
    review_notes: Text
    evidence_confirmed: Literal[True]


class Photo(Input):
    mime_type: Literal["image/jpeg", "image/png", "image/webp"]
    data: str = Field(max_length=1_398_104)


class Concern(Input):
    request_id: UUID
    product_name: Short
    batch: Line = ""
    expiry: Line = ""
    country: Short
    source: Line = ""
    observation: Text
    photos: list[Photo] = Field(default_factory=list, max_length=2)
    product_only_confirmed: Literal[True]


class ReporterProfile(Input):
    receipt: str = Field(min_length=64, max_length=64)
    profession: Short
    country: Short
    practice_setting: Short
    email: EmailStr | None = None
    flag_follow_up: bool = False
    product_alerts: bool = False
    survey_invites: bool = False

    @model_validator(mode="after")
    def contact_details(self):
        if any((self.flag_follow_up, self.product_alerts, self.survey_invites)) != bool(self.email):
            raise ValueError("Provide an email only when you choose to be contacted.")
        return self


class ConcernReview(Input):
    status: Literal["new", "in_review", "closed"]
    notes: Line = ""


class Reason(Input):
    reason: Text


class PartnerAgreement(Input):
    organisation: Short
    agreement_reference: Short
    data_owner: Short
    permitted_use: Text
    country: Short
    status: Literal["draft", "active", "ended"] = "draft"
    allow_public_matches: bool = False
    signed_on: date | None = None
    ends_on: date | None = None

    @model_validator(mode="after")
    def agreement_dates(self):
        if self.status == "active" and not self.signed_on:
            raise ValueError("Record a signed date before marking the agreement active.")
        if self.signed_on and self.ends_on and self.ends_on < self.signed_on:
            raise ValueError("End date must be on or after the signed date.")
        return self
