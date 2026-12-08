"""Failures that can be corrected before any browser action executes."""


class StructuredOutputError(ValueError):
    """A provider returned data that does not satisfy the requested contract."""


class DecisionTransportTimeout(RuntimeError):
    """No browser action was executed: a provider decision request timed out."""
