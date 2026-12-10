"""Shapes for the grounded research assistant."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..core import settings


class ResearchTurn(BaseModel):
    question: str = Field(min_length=1, max_length=settings.QUESTION_MAX_LENGTH)
    answer: str = Field(min_length=1, max_length=1600)


class ResearchQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=settings.QUESTION_MAX_LENGTH)
    review_record_id: str | None = Field(default=None, min_length=1, max_length=128)
    history: list[ResearchTurn] = Field(default_factory=list, max_length=6)
