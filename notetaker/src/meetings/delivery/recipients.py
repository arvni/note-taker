"""Who may receive a meeting's notes (spec §6.3). Pure functions."""

from __future__ import annotations

import re
from dataclasses import dataclass

from meetings.config import DeliveryPolicy

_EMAIL = re.compile(r"^[^@\s<>,;\"]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


@dataclass(frozen=True, slots=True)
class RecipientCheck:
    email: str
    internal: bool
    allowed: bool
    reason: str = ""


def normalise_email(value: str) -> str | None:
    email = value.strip().lower()
    return email if _EMAIL.match(email) else None


def is_internal(email: str, internal_domains: list[str]) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d.lower() or domain.endswith("." + d.lower()) for d in internal_domains)


def check_recipients(
    emails: list[str], policy: DeliveryPolicy, *, approved_external: bool
) -> list[RecipientCheck]:
    """External addresses need both the policy switch and an explicit approval."""
    checks: list[RecipientCheck] = []
    seen: set[str] = set()
    for raw in emails:
        email = normalise_email(raw)
        if email is None:
            checks.append(RecipientCheck(raw.strip(), False, False, "not a valid email address"))
            continue
        if email in seen:
            continue
        seen.add(email)
        internal = is_internal(email, policy.internal_domains)
        if internal:
            checks.append(RecipientCheck(email, True, True))
        elif not policy.allow_external_recipients:
            checks.append(
                RecipientCheck(email, False, False, "external recipients are off in policy")
            )
        elif not approved_external:
            checks.append(RecipientCheck(email, False, False, "external recipient not approved"))
        else:
            checks.append(RecipientCheck(email, False, True))
    return checks
