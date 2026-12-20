"""Regression tests for Gate 2 Empirical Challenger Shard 2 findings."""
from __future__ import annotations

import pytest

from schemas.test_plan_ir import is_volatile_assertion_text


@pytest.mark.parametrize(
    "volatile_text",
    [
        "Session ID: deadbeef01",
        "Request ID: abc1234567",
        "Trace ID: 9876543210",
        "Correlation ID: corr12345",
    ],
)
def test_volatile_filter_rejects_space_separated_named_ids(volatile_text: str) -> None:
    """Space-separated '<kind> ID: <token>' strings must be rejected as volatile."""
    assert is_volatile_assertion_text(volatile_text) is True


@pytest.mark.parametrize(
    "business_label",
    [
        "WarehouseLocation1",
        "SupportTicket101",
        "ThermalScanner10",
    ],
)
def test_volatile_filter_preserves_camel_case_business_identifiers(business_label: str) -> None:
    """Deterministic >=16-char business identifiers with trailing digits must not be falsely rejected."""
    assert is_volatile_assertion_text(business_label) is False
