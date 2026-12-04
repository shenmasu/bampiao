"""Retention policy shared by task outputs and persisted references."""

DAY_SECONDS = 24 * 60 * 60
WEB_OUTPUT_TTL_DAYS = 7
AGENT_OUTPUT_TTL_DAYS = 3
REFERENCE_TTL_DAYS = 3


def output_ttl_seconds(source: str) -> int:
    return (WEB_OUTPUT_TTL_DAYS if str(source) == "web" else AGENT_OUTPUT_TTL_DAYS) * DAY_SECONDS


def reference_ttl_seconds() -> int:
    return REFERENCE_TTL_DAYS * DAY_SECONDS
