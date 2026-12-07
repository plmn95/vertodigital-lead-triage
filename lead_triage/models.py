import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from pydantic_core import PydanticCustomError


class Inquiry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: int
    name: str
    email: str
    company: str
    job_title: str
    company_size: str
    country: str
    message: str


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    category: Literal["hot", "warm", "cold", "not a lead"]
    destination: Literal["sales", "HR", "partnerships", "nowhere"]
    reason: str

    @model_validator(mode="after")
    def check_route(self) -> Self:
        if (self.category != "not a lead") != (self.destination == "sales"):
            raise PydanticCustomError(
                "triage_route", "Buyer categories must route to sales and all others must route elsewhere"
            )
        return self

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value: str) -> str:
        value = value.strip()
        sentence_check = re.sub(r"\b(?:[A-Z]\.){2,}", lambda match: match[0].replace(".", ""), value)
        if (
            not 1 <= len(value) <= 300
            or len(value.splitlines()) != 1
            or re.search(r"[.!?]\s+[A-Z]", sentence_check)
        ):
            raise ValueError("Provide one short sentence")
        return value


class FollowUp(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sales_brief: str
    draft_reply: str

    @field_validator("sales_brief", "draft_reply")
    @classmethod
    def check_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Follow-up text is required")
        return value
