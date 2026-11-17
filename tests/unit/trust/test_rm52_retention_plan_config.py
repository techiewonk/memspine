"""RM-52 cap config and precedence over ordinary retention, never holds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from memspine.config.schema.privacy import RetentionConfig
from memspine.schemas.durable.common import OwnerScope
from memspine.trust.retention import (
    RetentionProfile,
    RetentionRecord,
    RetentionRule,
    retention_plan,
)


@pytest.mark.parametrize(
    "caps",
    [
        {"unknown": 2},
        {"location": 0},
        {"location": -1},
        {"location": True},
        {"location": 2.0},
        {"location": float("nan")},
        {"location": float("inf")},
        {"location": "2"},
    ],
)
def test_semantic_caps_reject_non_authorizing_inputs(caps: dict[str, object]) -> None:
    with pytest.raises((ValidationError, ValueError)):
        RetentionConfig(semantic_caps=caps)


def test_semantic_caps_empty_by_default_and_accept_positive_integer() -> None:
    assert RetentionConfig().semantic_caps == {}
    assert RetentionConfig(semantic_caps={"location": 2}).semantic_caps == {"location": 2}


def test_cap_is_earlier_deadline_after_all_holds() -> None:
    now = datetime(2026, 11, 17, tzinfo=UTC)
    born = now - timedelta(days=3)
    scope = OwnerScope(tenant="default", owner="a")
    profile = RetentionProfile(name="none")
    short = RetentionProfile(name="short", classes=(RetentionRule(name="one-day", ttl="P1D"),))
    hold = RetentionProfile(
        name="hold", classes=(RetentionRule(name="held", ttl="P1D", hold=True),)
    )

    def item(name: str, **kw: object) -> RetentionRecord:
        return RetentionRecord(id=name, kind="semantic", layer="L1", created_at=born, **kw)

    capped = item("capped", semantic_cap_days=2)
    assert retention_plan([capped], now, profile, scope=scope).expired_ids == ("capped",)
    assert retention_plan([item("uncapped")], now, profile, scope=scope).expired_ids == ()
    earlier = retention_plan([capped], now, short, scope=scope)
    assert earlier.expire[0].retention_class == "one-day"
    assert earlier.expire[0].expires_at == born + timedelta(days=1)
    held = retention_plan(
        [
            item("legal", semantic_cap_days=2, legal_hold=True),
            item("pending", semantic_cap_days=2, pending=True),
        ],
        now,
        profile,
        scope=scope,
    )
    assert held.expired_ids == ()
    assert {x.record_id: x.reason for x in held.held} == {
        "legal": "legal_hold",
        "pending": "pending_work",
    }
    assert retention_plan([capped], now, hold, scope=scope).held[0].reason == "hold_class"
    l0 = RetentionRecord(id="log", kind="turn", layer="L0", created_at=born, semantic_cap_days=2)
    log_plan = retention_plan([l0], now, profile, scope=scope)
    assert log_plan.expired_ids == () and log_plan.l0_protected == 1
