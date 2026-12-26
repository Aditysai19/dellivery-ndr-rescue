"""Part 4: per-brand config JSON files (load, fallback, default language, ops API)."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from app.agent import start_conversation
from app.brands import (
    brand_default_language,
    get_brand_config,
    load_brand_configs,
)
from app.ingest import upsert_ndr
from app.models import Message
from app.templates import render
from tests.part2_helpers import NOW0, make_settings
from tests.part3_helpers import login, make_env
from tests.fake_tms import FakeTMS

REPO_BRAND_DIR = Path(__file__).resolve().parents[1] / "config" / "brands"


def repo_settings(**overrides):
    return make_settings(brand_config_dir=str(REPO_BRAND_DIR), **overrides)


def write_brand(folder: Path, filename: str, payload) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (folder / filename).write_text(text, encoding="utf-8")


def opening_message(db, conv) -> Message:
    return db.scalar(
        select(Message)
        .where(Message.conversation_id == conv.id, Message.role == "agent")
        .order_by(Message.id.asc())
    )


# ------------------------------------------------------------------ repo configs
def test_repo_brand_configs_load_and_unknown_brands_fall_back_to_default():
    settings = repo_settings()
    configs = load_brand_configs(settings)
    assert {"default", "wakefit"} <= set(configs)
    wakefit = get_brand_config("Wakefit", settings)
    assert wakefit.brand == "Wakefit" and wakefit.display_name == "Wakefit"
    assert wakefit.default_language == "en"
    assert get_brand_config("wakefit", settings).brand == "Wakefit"
    assert get_brand_config("  WAKEFIT  ", settings).brand == "Wakefit"
    assert brand_default_language("Wakefit", settings) == "en"
    unknown = get_brand_config("SomeOtherBrand", settings)
    assert unknown.brand == "default" and unknown.default_language == "en"
    assert get_brand_config(None, settings).brand == "default"
    blob = json.dumps([cfg.to_dict() for cfg in configs.values()]).lower()
    assert "api_key" not in blob and "secret" not in blob and "password" not in blob


# ---------------------------------------------------------- default language use
def test_brand_default_language_is_used_when_ndr_has_no_preferred_language(tmp_path):
    write_brand(
        tmp_path,
        "acme.json",
        {
            "brand": "Acme",
            "display_name": "Acme Retail",
            "default_language": "hinglish",
            "support_label": "Acme customer care",
        },
    )
    settings = make_settings(brand_config_dir=str(tmp_path))
    fake = FakeTMS()
    ndr_raw, _shipment = fake.add_shipment(
        "DLV2607300001", ndr_id="NDR-BRAND-1", brand="Acme",
        reason_code="CUSTOMER_NOT_REACHABLE", language=None,
    )
    env = make_env()
    try:
        with env.sessions() as db:
            event, _ = upsert_ndr(db, ndr_raw, now=NOW0)
            conv, created = start_conversation(db, event, settings=settings, now=NOW0)
            db.commit()
            assert created is True
            assert conv.brand == "Acme" and conv.language == "hinglish"
            opening = opening_message(db, conv)
            assert opening.template_id == "opening_not_reachable"
            assert opening.language == "hinglish"
            assert opening.body == render("opening_not_reachable", "hinglish").text
    finally:
        env.close()


def test_ndr_preferred_language_wins_over_brand_default(tmp_path):
    write_brand(
        tmp_path,
        "acme.json",
        {"brand": "Acme", "display_name": "Acme Retail", "default_language": "hi"},
    )
    settings = make_settings(brand_config_dir=str(tmp_path))
    fake = FakeTMS()
    ndr_raw, _shipment = fake.add_shipment(
        "DLV2607300002", ndr_id="NDR-BRAND-2", brand="Acme",
        reason_code="CUSTOMER_REFUSED", language="ta",
    )
    env = make_env()
    try:
        with env.sessions() as db:
            event, _ = upsert_ndr(db, ndr_raw, now=NOW0)
            conv, _created = start_conversation(db, event, settings=settings, now=NOW0)
            db.commit()
            assert conv.language == "ta"
            opening = opening_message(db, conv)
            assert opening.template_id == "opening_refused"
            assert opening.language == "ta"
            assert opening.body == render("opening_refused", "ta").text
    finally:
        env.close()


# ------------------------------------------------------ missing / broken configs
def test_missing_brand_config_dir_falls_back_to_builtin_default(tmp_path):
    settings = make_settings(brand_config_dir=str(tmp_path / "does-not-exist"))
    configs = load_brand_configs(settings)
    assert set(configs) == {"default"}
    assert configs["default"].default_language == "en"
    assert brand_default_language("Wakefit", settings) == "en"


def test_broken_or_invalid_brand_files_are_skipped_safely(tmp_path):
    write_brand(tmp_path, "bad.json", "{not json")
    write_brand(tmp_path, "list.json", "[1, 2, 3]")
    write_brand(tmp_path, "empty.json", "   ")
    write_brand(
        tmp_path,
        "weird.json",
        {
            "brand": "Weird",
            "default_language": "klingon",
            "support_url": "javascript:alert(1)",
            "display_name": "",
        },
    )
    settings = make_settings(brand_config_dir=str(tmp_path))
    configs = load_brand_configs(settings)
    assert set(configs) == {"weird", "default"}
    weird = configs["weird"]
    assert weird.display_name == "Weird"
    assert weird.default_language == "en"  # unknown language falls back to English
    assert weird.support_url is None  # only http(s) support links are kept
    assert weird.support_label == "brand app or customer care"
    assert brand_default_language("Weird", settings) == "en"


# -------------------------------------------------------------------- ops API
def test_ops_brands_endpoint_requires_login_and_lists_configs(tmp_path):
    write_brand(
        tmp_path,
        "acme.json",
        {
            "brand": "Acme",
            "display_name": "Acme Retail",
            "default_language": "hi",
            "support_label": "Acme care",
            "support_url": "https://help.acme.example/",
        },
    )
    env = make_env()
    try:
        _app, client = env.build(brand_config_dir=str(tmp_path))
        anon = client.get("/api/ops/brands")
        assert anon.status_code == 401

        assert login(client).status_code == 303
        response = client.get("/api/ops/brands")
        assert response.status_code == 200
        assert response.headers.get("cache-control") == "no-store"
        brands = response.json()["brands"]
        names = [b["brand"] for b in brands]
        assert names == sorted(names) and "Acme" in names and "default" in names
        acme = next(b for b in brands if b["brand"] == "Acme")
        assert acme == {
            "brand": "Acme",
            "display_name": "Acme Retail",
            "default_language": "hi",
            "support_label": "Acme care",
            "support_url": "https://help.acme.example/",
            "notes": "",
        }
        lowered = json.dumps(response.json()).lower()
        assert "api_key" not in lowered and "password" not in lowered and "secret" not in lowered
    finally:
        env.close()
