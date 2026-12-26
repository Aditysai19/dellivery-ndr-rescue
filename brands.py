"""Per-brand configuration loaded from `config/brands/*.json` (Part 4 / M5).

One small JSON file per brand; the file stem is only a filename, the brand key
matched against the NDR `brand` field is the JSON `brand` value (case-insensitive).
Unknown brands fall back to `default.json`; if the folder is missing or a file is
invalid, built-in defaults are used and the server keeps working.

Fields:
  brand             brand key as it appears on NDR events (e.g. "Wakefit")
  display_name      human label shown in ops tooling
  default_language  en | hinglish | hi | ta, used when the NDR has no preferred_language
  support_label     where customers are redirected for out-of-scope requests (ops info)
  support_url       optional http(s) link for that support channel (ops info)
  notes             free-form pilot notes (ops info)

No secrets belong in these files: they are readable by anyone with repo access.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import Settings, get_settings
from .languages import DEFAULT_LANG, LANGS, normalize_language

log = logging.getLogger("ndr.brands")

DEFAULT_BRAND_KEY = "default"
_DEFAULT_SUPPORT_LABEL = "brand app or customer care"


@dataclass(frozen=True)
class BrandConfig:
    brand: str
    display_name: str
    default_language: str = DEFAULT_LANG
    support_label: str = _DEFAULT_SUPPORT_LABEL
    support_url: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _builtin_default() -> BrandConfig:
    return BrandConfig(brand=DEFAULT_BRAND_KEY, display_name="default")


def _clean_text(value: Any, *, limit: int, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text[:limit] if text else fallback


def _parse_brand(data: Any, *, fallback_key: str) -> BrandConfig | None:
    if not isinstance(data, dict):
        return None
    brand = _clean_text(data.get("brand"), limit=120, fallback=fallback_key)
    if not brand:
        return None
    display_name = _clean_text(data.get("display_name"), limit=120, fallback=brand)
    lang = normalize_language(data.get("default_language")) or DEFAULT_LANG
    support_url = data.get("support_url")
    if support_url is not None:
        cleaned_url = str(support_url).strip()[:300]
        support_url = cleaned_url if cleaned_url.startswith(("https://", "http://")) else None
    return BrandConfig(
        brand=brand,
        display_name=display_name,
        default_language=lang if lang in LANGS else DEFAULT_LANG,
        support_label=_clean_text(
            data.get("support_label"), limit=120, fallback=_DEFAULT_SUPPORT_LABEL
        ),
        support_url=support_url,
        notes=_clean_text(data.get("notes"), limit=500),
    )


def _config_dir(settings: Settings) -> Path:
    folder = Path(str(settings.brand_config_dir or "config/brands"))
    if not folder.is_absolute():
        folder = Path.cwd() / folder
    return folder


def load_brand_configs(settings: Settings | None = None) -> dict[str, BrandConfig]:
    """Load every valid JSON file in the brand config folder.

    Returns a dict keyed by lowercase brand name. A `default` entry always exists.
    Broken files are skipped with a warning (file name + exception type only).
    """
    settings = settings or get_settings()
    configs: dict[str, BrandConfig] = {}
    folder = _config_dir(settings)
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                log.warning("Skipping brand config %s (%s)", path.name, type(exc).__name__)
                continue
            cfg = _parse_brand(data, fallback_key=path.stem)
            if cfg is None:
                log.warning("Skipping brand config %s (invalid shape)", path.name)
                continue
            configs[cfg.brand.strip().lower()] = cfg
    if DEFAULT_BRAND_KEY not in configs:
        configs[DEFAULT_BRAND_KEY] = _builtin_default()
    return configs


def get_brand_config(brand: str | None, settings: Settings | None = None) -> BrandConfig:
    """Return the brand's config, falling back to the default brand entry."""
    configs = load_brand_configs(settings)
    key = str(brand or "").strip().lower()
    if key and key in configs:
        return configs[key]
    return configs[DEFAULT_BRAND_KEY]


def brand_default_language(brand: str | None, settings: Settings | None = None) -> str:
    """Language to use when the NDR itself has no preferred_language."""
    lang = get_brand_config(brand, settings).default_language
    return lang if lang in LANGS else DEFAULT_LANG


__all__ = [
    "BrandConfig",
    "DEFAULT_BRAND_KEY",
    "brand_default_language",
    "get_brand_config",
    "load_brand_configs",
]
