"""Shapes the model-backed workers return."""
from pydantic import BaseModel, Field


class Finding(BaseModel):
    claim: str = Field(min_length=1, max_length=600)
    source_id: int
    quote: str = Field(min_length=1, max_length=300)


class Findings(BaseModel):
    findings: list[Finding] = Field(max_length=30)


class Report(BaseModel):
    markdown: str = Field(min_length=1)


class OutlineSection(BaseModel):
    heading: str = Field(min_length=1, max_length=120)
    purpose: str = Field(min_length=1, max_length=400)
    criterion_ids: list[str] = Field(default_factory=list, max_length=20)
    finding_ids: list[str] = Field(default_factory=list, max_length=30)


class Outline(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    sections: list[OutlineSection] = Field(min_length=1, max_length=12)
