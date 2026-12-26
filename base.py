"""One swappable LLM extractor interface.

The LLM's ONLY job is to turn a PII-masked customer message into a small,
validated JSON object (`Extraction`). It never writes customer-facing text and
the state machine never executes anything the model says without validating it
against code-owned rules.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

IntentName = Literal[
    "reattempt", "address", "prepaid", "rto", "confirm_yes", "confirm_no", "human", "other"
]
SlotName = Literal["morning", "afternoon", "evening"]


class Extraction(BaseModel):
    """Validated JSON returned by every extractor (rules or Gemini)."""

    model_config = ConfigDict(extra="ignore")

    intent: IntentName = "other"
    # Relative day: 0 = today, 1 = tomorrow, 2 = day after tomorrow ... (IST).
    day_offset: int | None = Field(default=None, ge=0, le=30)
    date_iso: str | None = None
    slot: SlotName | None = None

    @field_validator("date_iso")
    @classmethod
    def _valid_iso_date(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        try:
            return date.fromisoformat(str(value).strip()).isoformat()
        except ValueError as exc:
            raise ValueError("date_iso must be YYYY-MM-DD") from exc


class BaseExtractor(ABC):
    """Swappable extractor: Gemini (free tier) or the local rule extractor."""

    name: str = "base"

    @abstractmethod
    def extract(
        self,
        masked_text: str,
        *,
        language: str = "en",
        today: date | None = None,
        reason_code: str = "",
        context: dict[str, Any] | None = None,
    ) -> Extraction:
        """Extract JSON from PII-masked text. Must never raise for bad model output."""
