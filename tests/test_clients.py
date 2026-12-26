"""Per-key TMS client pool (production env key vs eval conversation key)."""

from __future__ import annotations

from app.clients import ClientPool
from app.models import Conversation
from tests.part2_helpers import make_settings
from tests.fake_tms import FakeTMS
from tests.helpers import TEST_API_KEY

EVAL_KEY = "tms_evalkey_fedcba9876543210"


_SEQ = iter(range(1, 1000))


def _conv(db, key: str | None) -> Conversation:
    n = next(_SEQ)
    conv = Conversation(ndr_id=f"NDR-pool-{n}", awb=f"DLVPOOL{n:04d}", brand="Wakefit", reason_code="ADDRESS_ISSUE", language="en", tms_api_key=key)
    db.add(conv)
    db.commit()
    return conv


def test_for_key_caches_clients_and_requires_a_key():
    fake = FakeTMS()
    settings = make_settings(tms_api_key=TEST_API_KEY)
    pool = ClientPool(settings, transport=fake.transport())
    a1 = pool.for_key(EVAL_KEY)
    a2 = pool.for_key(EVAL_KEY)
    b = pool.for_key(TEST_API_KEY)
    assert a1 is not None and a1 is a2
    assert b is not None and b is not a1
    assert pool.for_key("") is None and pool.for_key("   ") is None and pool.for_key(None) is None
    pool.close()
    assert pool.for_key(EVAL_KEY) is not a1  # cache cleared; rebuilds lazily


def test_for_conversation_uses_eval_key_when_present_else_env_key(db):
    fake = FakeTMS()
    settings = make_settings(tms_api_key=TEST_API_KEY)
    pool = ClientPool(settings, transport=fake.transport())

    env_client = pool.for_conversation(None)
    assert env_client is pool.for_key(TEST_API_KEY)

    conv_env = _conv(db, None)
    assert pool.for_conversation(conv_env) is env_client

    conv_eval = _conv(db, EVAL_KEY)
    eval_client = pool.for_conversation(conv_eval)
    assert eval_client is pool.for_key(EVAL_KEY) and eval_client is not env_client

    # requests actually carry the right Bearer key for each conversation
    env_client.list_ndr(awb="DLV1")
    eval_client.list_ndr(awb="DLV2")
    auth = [r["headers"].get("authorization") for r in fake.requests if r["path"] == "/v1/ndr"]
    assert auth == [f"Bearer {TEST_API_KEY}", f"Bearer {EVAL_KEY}"]

    # blank/whitespace conversation key falls back to the env key
    conv_blank = _conv(db, "   ")
    assert pool.for_conversation(conv_blank) is env_client
    pool.close()
