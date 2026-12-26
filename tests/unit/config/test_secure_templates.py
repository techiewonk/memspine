"""#45: the server templates ship secure defaults; the others are untouched."""

from __future__ import annotations

import pytest

from memspine.config.loader import load_config
from memspine.config.schema import MemspineConfig


def _config(template: str) -> MemspineConfig:
    return load_config(template=template, env={}).config


@pytest.mark.parametrize("template", ["multi_agent", "regulated_financial"])
def test_server_templates_turn_on_gate_redaction_and_wrapper(template: str) -> None:
    config = _config(template)
    assert config.integrity.enabled
    assert config.integrity.untrusted_wrap_below == 0.5
    assert config.firewall.redact_secrets
    assert config.firewall.pii == "redact"


@pytest.mark.parametrize("template", ["core", "base", "personal", "coding", "voice"])
def test_other_templates_keep_the_schema_defaults(template: str) -> None:
    config = _config(template)
    defaults = _config("core")
    assert config.integrity == defaults.integrity
    assert config.firewall == defaults.firewall


def test_the_default_template_masks_secrets_and_keeps_contact_details() -> None:
    config = _config("assistant")
    assert config.firewall.redact_secrets and config.firewall.signals.hold_orders
    assert config.firewall.pii == "off", "phone, e-mail and address are kept (ADR-106)"
