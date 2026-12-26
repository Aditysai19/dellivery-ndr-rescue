"""Swappable LLM extractor factory. See app/llm/base.py for the contract."""

from __future__ import annotations

from ..config import Settings
from .base import BaseExtractor, Extraction
from .gemini import GeminiExtractor
from .rules import RulesExtractor


def build_extractor(settings: Settings) -> BaseExtractor:
    """Pick Gemini when a key is configured (or provider=gemini), else local rules."""
    provider = (settings.llm_provider or "auto").strip().lower()
    key = settings.gemini_api_key.get_secret_value()
    if provider == "rules":
        return RulesExtractor()
    if provider in ("gemini", "auto") and key:
        return GeminiExtractor(
            key,
            model=settings.llm_model,
            base_url=settings.gemini_base_url,
            timeout=settings.llm_timeout_seconds,
            max_output_tokens=settings.llm_max_output_tokens,
            max_retries=settings.llm_max_retries,
            backoff_seconds=settings.llm_retry_backoff_seconds,
        )
    return RulesExtractor()


__all__ = ["BaseExtractor", "Extraction", "GeminiExtractor", "RulesExtractor", "build_extractor"]
