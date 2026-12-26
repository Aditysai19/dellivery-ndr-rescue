"""Shared outcome / status vocabulary (used by ops console, metrics and agent).

* FINAL_STATUSES: conversation is closed to the AI agent.
* RESOLVED_OUTCOMES: counted as resolved in pilot metrics.
* RESCUED_OUTCOMES: confirmed saving writes (the NDR was actually rescued).
"""

from __future__ import annotations

FINAL_STATUSES: tuple[str, ...] = (
    "resolved",
    "rto",
    "opted_out",
    "closed",
    "handed_over",
)

RESOLVED_OUTCOMES: tuple[str, ...] = (
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "opt_out",
    "close_politely",
)

RESCUED_OUTCOMES: tuple[str, ...] = (
    "reattempt",
    "address_update",
    "prepaid",
)

# Outcomes after which a customer chat is closed for new messages.
CLOSED_CHAT_STATUSES: tuple[str, ...] = (
    "resolved",
    "rto",
    "opted_out",
    "closed",
)

__all__ = [
    "CLOSED_CHAT_STATUSES",
    "FINAL_STATUSES",
    "RESCUED_OUTCOMES",
    "RESOLVED_OUTCOMES",
]
