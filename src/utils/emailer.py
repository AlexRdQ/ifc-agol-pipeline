"""SMTP e-mail (standard library only, so alerts work even when ArcGIS Pro is broken)."""

from __future__ import annotations

import html as html_lib
import smtplib
import socket
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from utils.logger import get_logger

logger = get_logger("utils.emailer")

MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024  # larger files are truncated to their tail (where errors are)


def send_mail(*, server: str, port: int, sender: str, password: str, to: Sequence[str], subject: str, plain: str,
              html: Optional[str] = None, cc: Sequence[str] = (), bcc: Sequence[str] = (),
              attachments: Iterable[Path] = ()) -> None:
    """Send one message over STARTTLS; raises on failure."""
    root = MIMEMultipart("mixed")
    root["From"], root["To"] = sender, ", ".join(to)
    if cc:
        root["Cc"] = ", ".join(cc)
    root["Subject"] = str(Header(subject, "utf-8"))
    root["Date"] = formatdate(localtime=True)
    root["Message-ID"] = make_msgid(domain=socket.gethostname() or "localhost")
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(plain, "plain", "utf-8"))
    if html:
        body.attach(MIMEText(html, "html", "utf-8"))
    root.attach(body)
    for path in map(Path, attachments):
        if path.is_file():
            data = path.read_bytes()
            if len(data) > MAX_ATTACHMENT_BYTES:
                data = b"[... truncated ...]\n" + data[-MAX_ATTACHMENT_BYTES:]
            part = MIMEApplication(data, Name=path.name)
            part["Content-Disposition"] = f'attachment; filename="{path.name}"'
            root.attach(part)
    with smtplib.SMTP(server, port, timeout=60) as smtp:
        smtp.starttls()
        smtp.login(sender, password)
        smtp.sendmail(sender, [*to, *cc, *bcc], root.as_string())


class Emailer:
    """Run summaries for ``settings.notifications``: subject prefix, signature, HTML shell."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.sender, self.password = config.resolve_sender()
        if not (self.sender and self.password):
            raise ValueError("notification sender e-mail/password not configured")

    def send(self, *, subject: str, body_plain: str, body_html: Optional[str] = None,
             attachments: Iterable[Path] = ()) -> None:
        cfg = self.config
        if not cfg.recipients:
            logger.warning("No recipients configured; e-mail not sent")
            return
        contact = cfg.contact_email or cfg.recipients[0]
        footer = f"{cfg.signature} - automated message; questions to {contact}."
        html = None
        if body_html:
            html = ("<html><body style='margin:0;background:#f6f8fc'><div style='max-width:720px;margin:16px auto;"
                    "padding:20px;background:#fff;border:1px solid #e5e9f5;border-radius:10px;"
                    "font:15px/1.5 Segoe UI,Arial,sans-serif;color:#1f2333'>"
                    f"{body_html}<p style='margin-top:24px;color:#6b7280;font-size:12px'>{html_lib.escape(footer)}</p>"
                    "</div></body></html>")
        send_mail(server=cfg.smtp_server, port=int(cfg.smtp_port), sender=self.sender, password=self.password,
                  to=list(cfg.recipients), cc=list(cfg.cc), bcc=list(cfg.bcc),
                  subject=f"{cfg.subject_prefix} {subject}".strip(), plain=f"{body_plain.strip()}\n\n--\n{footer}",
                  html=html, attachments=attachments)
        logger.info("E-mail sent to %s", ", ".join([*cfg.recipients, *cfg.cc]))
