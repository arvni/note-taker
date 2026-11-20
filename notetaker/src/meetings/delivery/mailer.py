"""Outbound mail: the single send path in the repository (spec §2, §6.3).

Only this module talks to a mail server, and only as the ``notetaker@``
mailbox configured in ``MEETINGS_SMTP__*``. A boundary test keeps every other
package from importing ``smtplib`` or calling a send method.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from meetings.config import SmtpSettings


class MailerUnavailable(RuntimeError):
    """No outbound mailbox is configured."""


class SendFailed(RuntimeError):
    pass


class Mailer(Protocol):
    from_address: str

    def send(self, message: EmailMessage) -> None: ...


class SmtpMailer:
    def __init__(self, settings: SmtpSettings, *, timeout: float = 30.0) -> None:
        if not settings.host or not settings.from_address:
            raise MailerUnavailable("MEETINGS_SMTP__HOST and __FROM_ADDRESS are not set")
        self.settings = settings
        self.from_address = settings.from_address
        self.timeout = timeout

    def send(self, message: EmailMessage) -> None:
        s = self.settings
        try:
            with smtplib.SMTP(s.host, s.port, timeout=self.timeout) as smtp:
                if s.starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if s.username:
                    smtp.login(s.username, s.password)
                smtp.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            raise SendFailed(f"{type(exc).__name__}: {exc}") from exc


def build_mailer(settings: SmtpSettings) -> Mailer:
    return SmtpMailer(settings)
