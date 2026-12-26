"""Local rule extractor - the same interface as Gemini, zero network, no PII risk.

Used when no Gemini key is configured (`llm_provider=rules` / `auto`), and as
the fallback whenever the LLM errors, times out or returns invalid JSON.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ..clock import ist_today
from ..intents import detect_yes_no
from ..languages import detect_language_hint  # noqa: F401  (kept for symmetry)
from ..parsing import parse_choice
from .base import BaseExtractor, Extraction
from .keywords import ADDRESS_WORDS, HUMAN_WORDS, PREPAID_WORDS, REATTEMPT_WORDS, RTO_WORDS


def _hit(text: str, words: tuple[str, ...]) -> bool:
    for word in words:
        if all(ord(ch) < 128 for ch in word):
            if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text):
                return True
        elif word in text:
            return True
    return False


class RulesExtractor(BaseExtractor):
    name = "rules"

    def extract(
        self,
        masked_text: str,
        *,
        language: str = "en",
        today: date | None = None,
        reason_code: str = "",
        context: dict[str, Any] | None = None,
    ) -> Extraction:
        today = today or ist_today()
        text = (masked_text or "").strip()
        low = text.lower()
        choice = parse_choice(text, today)

        yes_no = detect_yes_no(text)
        intent = "other"
        if _hit(low, HUMAN_WORDS):
            intent = "human"
        elif _hit(low, PREPAID_WORDS):
            intent = "prepaid"
        elif _hit(low, RTO_WORDS):
            intent = "rto"
        elif _hit(low, ADDRESS_WORDS) or "[ADDRESS]" in text or "[LANDMARK]" in text:
            intent = "address"
        elif yes_no == "yes":
            intent = "confirm_yes"
        elif yes_no == "no":
            intent = "confirm_no"
        elif choice.day_offset is not None or choice.explicit_date is not None or choice.slot:
            intent = "reattempt"
        elif _hit(low, REATTEMPT_WORDS):
            intent = "reattempt"

        return Extraction(
            intent=intent,
            day_offset=choice.day_offset,
            date_iso=choice.explicit_date.isoformat() if choice.explicit_date else None,
            slot=choice.slot,
        )
