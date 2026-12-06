"""Owner e-mail notifications through the agent's own Gmail authorization (``gmail.send``).

The recipient defaults to the authorized account itself (Gmail ``getProfile``), so the owner's
address is never stored in config or code.
"""

from __future__ import annotations

import base64
from email.message import EmailMessage


class NotifyError(RuntimeError):
    pass


def send_email(subject: str, body: str, to: str | None = None, service=None) -> str:
    """Send a plain-text e-mail; returns the Gmail message id."""
    try:
        if service is None:
            from googleapiclient.discovery import build

            from agent.inbox.sources.gmail import load_credentials

            service = build("gmail", "v1", credentials=load_credentials(), cache_discovery=False)
        me = service.users().getProfile(userId="me").execute()["emailAddress"]
        msg = EmailMessage()
        msg["To"] = to or me
        msg["From"] = me
        msg["Subject"] = subject
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        sent = service.users().messages().send(userId="me", body={"raw": raw}).execute()
        return sent["id"]
    except Exception as e:
        raise NotifyError(f"e-mail not sent: {type(e).__name__}: {str(e)[:200]}") from None
