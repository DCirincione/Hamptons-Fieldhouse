"""Staff mailing list and recipient unsubscribe links."""

import hmac
import logging
import re
import smtplib
from base64 import b64decode
from binascii import Error as Base64Error
from collections import Counter
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr
from hashlib import sha256
from pathlib import PurePath
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from supabase import Client

from app.auth import require_staff
from app.config import Settings, get_settings
from app.email_notifications import smtp_connection
from app.routes.bookings import get_booking_db

router = APIRouter(prefix="/mailing", tags=["mailing"])
logger = logging.getLogger(__name__)
batch_size = 10
max_attachment_bytes = 3 * 1024 * 1024
attachment_types = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    ".webp": ("image/webp", (b"RIFF",)),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", (b"PK\x03\x04",)),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", (b"PK\x03\x04",)),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", (b"PK\x03\x04",)),
}


class CampaignAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=160)
    content_base64: str = Field(min_length=4, max_length=(max_attachment_bytes // 3) * 4)


def decode_attachments(attachments: list[CampaignAttachment]) -> list[tuple[str, str, bytes]]:
    decoded = []
    total = 0
    for attachment in attachments:
        filename = attachment.filename.strip()
        extension = PurePath(filename).suffix.lower()
        if extension not in attachment_types or re.search(r"[/\\\x00-\x1f\x7f]", filename):
            raise HTTPException(422, "Choose a supported image, PDF, or Office document.")
        content_type, prefixes = attachment_types[extension]
        try:
            content = b64decode(attachment.content_base64, validate=True)
        except (Base64Error, ValueError):
            raise HTTPException(422, "An attachment could not be read. Please add it again.") from None
        if not content.startswith(prefixes) or (extension == ".webp" and content[8:12] != b"WEBP"):
            raise HTTPException(422, "An attachment does not match its file type. Please choose a valid file.")
        total += len(content)
        if total > max_attachment_bytes:
            raise HTTPException(413, "Attachments can be up to 3 MB total per email.")
        decoded.append((filename, content_type, content))
    return decoded


class CampaignDraft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: UUID
    audience: Literal["all", "selected"]
    emails: list[EmailStr] = Field(default_factory=list, max_length=10000)
    subject: str = Field(min_length=1, max_length=160)
    message: str = Field(min_length=1, max_length=20000)
    attachments: list[CampaignAttachment] = Field(default_factory=list, max_length=5)

    @field_validator("subject")
    @classmethod
    def single_line_subject(cls, value: str) -> str:
        if any(char in value for char in "\r\n"):
            raise ValueError("Enter the subject on one line.")
        return value


@contextmanager
def mailing_storage():
    try:
        yield
    except (APIError, httpx.HTTPError) as exc:
        if isinstance(exc, APIError) and exc.code in ("PGRST204", "42703") and "attachments" in exc.message:
            raise HTTPException(503, "Apply the mailing attachments migration in Supabase before attaching files.") from None
        logger.warning("Mailing storage unavailable (%s)", getattr(exc, "code", type(exc).__name__))
        raise HTTPException(503, "Mailing list storage is unavailable. Please try again.") from None


def sending_configured(settings: Settings) -> bool:
    if "\r" in settings.site_url or "\n" in settings.site_url:
        return False
    origin = urlsplit(settings.site_url)
    return bool(settings.smtp_host and settings.smtp_username and settings.smtp_password.get_secret_value()
                and settings.mailing_signing_key.get_secret_value() and origin.scheme == "https" and origin.netloc)


def require_mailing_settings(settings: Settings):
    if not sending_configured(settings):
        raise HTTPException(503, "Mailing is unavailable until the sending configuration is set up.")


def mailing_contacts(db: Client) -> list[dict]:
    contacts = []
    page_size = 500
    while True:
        page = db.table("mailing_contacts").select("email,name,unsubscribed").order("email").range(
            len(contacts), len(contacts) + page_size - 1
        ).execute().data
        contacts.extend(page)
        if len(page) < page_size:
            return contacts


def saved_campaign(db: Client, campaign_id: UUID) -> dict | None:
    rows = db.table("mailing_campaigns").select("*").eq("id", str(campaign_id)).limit(1).execute().data
    return rows[0] if rows else None


def delivery_states(db: Client, campaign_id: str) -> dict[int, str]:
    states = {}
    page_size = 500
    while True:
        page = db.table("mailing_deliveries").select("recipient_index,status").eq(
            "campaign_id", campaign_id
        ).order("recipient_index").range(len(states), len(states) + page_size - 1).execute().data
        states.update({row["recipient_index"]: row["status"] for row in page})
        if len(page) < page_size:
            return states


def campaign_progress(db: Client, campaign: dict) -> dict:
    states = delivery_states(db, campaign["id"])
    count = len(campaign["recipients"])
    pending = next((index for index in range(count) if index not in states), None)
    totals = Counter(states.values())
    return {"id": campaign["id"], "subject": campaign["subject"], "total": count,
            "attachment_names": [entry["filename"] for entry in campaign.get("attachments", [])],
            "accepted": totals["accepted"], "skipped": totals["skipped"], "rejected": totals["rejected"],
            "unconfirmed": totals["sending"],
            "next_batch": pending // campaign_batch_size(campaign) if pending is not None else None}


def campaign_batch_size(campaign: dict) -> int:
    return 3 if campaign.get("attachments") else batch_size


@router.get("/staff/contacts", dependencies=[Depends(require_staff)])
def list_mailing_contacts(response: Response, db: Client = Depends(get_booking_db),
                          settings: Settings = Depends(get_settings)):
    response.headers["Cache-Control"] = "no-store"
    with mailing_storage():
        return {"contacts": mailing_contacts(db), "sending_enabled": sending_configured(settings)}


@router.post("/staff/campaigns", dependencies=[Depends(require_staff)], status_code=201)
def create_campaign(draft: CampaignDraft, db: Client = Depends(get_booking_db),
                    settings: Settings = Depends(get_settings)):
    require_mailing_settings(settings)
    selected = {str(email).lower() for email in draft.emails}
    if (draft.audience == "selected") != bool(selected):
        raise HTTPException(422, "Select recipients or choose everybody on the list.")
    decode_attachments(draft.attachments)
    attachments = [entry.model_dump() for entry in draft.attachments]
    with mailing_storage():
        campaign = saved_campaign(db, draft.id)
        if campaign is None:
            available = {row["email"] for row in mailing_contacts(db) if not row["unsubscribed"]}
            if not selected.issubset(available):
                raise HTTPException(409, "Some selected addresses are no longer eligible. Refresh the list and choose recipients again.")
            recipients = sorted(selected or available)
            if not recipients:
                raise HTTPException(422, "There are no eligible recipients to email.")
            db.table("mailing_campaigns").upsert({
                "id": str(draft.id), "audience": draft.audience, "subject": draft.subject,
                "message": draft.message, "recipients": recipients,
                **({"attachments": attachments} if attachments else {}),
            }, on_conflict="id", ignore_duplicates=True, returning="minimal").execute()
            campaign = saved_campaign(db, draft.id)
            if not campaign:
                raise HTTPException(503, "Could not confirm the saved email. Please retry.")
        if (campaign["audience"] != draft.audience or campaign["subject"] != draft.subject
                or campaign["message"] != draft.message or campaign.get("attachments", []) != attachments
                or (selected and set(campaign["recipients"]) != selected)):
            raise HTTPException(409, "This send already has saved content. Resume it as originally composed.")
        return campaign_progress(db, campaign)


@router.get("/staff/campaigns/{campaign_id}", dependencies=[Depends(require_staff)])
def get_campaign(campaign_id: UUID, response: Response, db: Client = Depends(get_booking_db)):
    response.headers["Cache-Control"] = "no-store"
    with mailing_storage():
        campaign = saved_campaign(db, campaign_id)
        if not campaign:
            raise HTTPException(404, "Email send not found.")
        return campaign_progress(db, campaign)


def recipient_hash(email: str) -> str:
    return sha256(email.encode()).hexdigest()


def unsubscribe_signature(digest: str, settings: Settings) -> str:
    return hmac.digest(settings.mailing_signing_key.get_secret_value().encode(), digest.encode(), "sha256").hex()


def broadcast_message(email: str, campaign: dict, settings: Settings,
                      attachments: list[tuple[str, str, bytes]] | None = None) -> EmailMessage:
    digest = recipient_hash(email)
    token = f"{digest}.{unsubscribe_signature(digest, settings)}"
    url = f"{settings.site_url.rstrip('/')}/api/mailing/unsubscribe/{token}"
    message = EmailMessage()
    message["From"] = formataddr(("Hamptons Fieldhouse", settings.smtp_username))
    message["To"] = email
    message["Subject"] = campaign["subject"]
    message["List-Unsubscribe"] = f"<{url}>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content(
        f"{campaign['message']}\n\nYou received this email because your address was used for a Fieldhouse registration or booking."
        "\nHamptons Fieldhouse\n605 Old Country Road, Riverhead, NY 11901"
        f"\n\nUnsubscribe from these emails: {url}"
    )
    for filename, content_type, content in attachments or []:
        maintype, subtype = content_type.split("/", 1)
        message.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
    return message


def claim_recipient(db: Client, campaign_id: str, index: int, status: str) -> bool:
    rows = db.table("mailing_deliveries").upsert({
        "campaign_id": campaign_id, "recipient_index": index, "status": status,
    }, on_conflict="campaign_id,recipient_index", ignore_duplicates=True).execute().data
    return bool(rows)


def send_recipient(db: Client, campaign: dict, index: int, server: smtplib.SMTP, settings: Settings,
                   attachments: list[tuple[str, str, bytes]] | None = None):
    email = campaign["recipients"][index]
    message = broadcast_message(email, campaign, settings, attachments)
    if not claim_recipient(db, campaign["id"], index, "sending"):
        return

    def delivery_row(query):
        return query.eq("campaign_id", campaign["id"]).eq("recipient_index", index).eq("status", "sending")

    state = "accepted"
    try:
        server.send_message(message, from_addr=settings.smtp_username, to_addrs=[email])
    except smtplib.SMTPRecipientsRefused as exc:
        code, detail = next(iter(exc.recipients.values()))
        if 400 <= code < 500 or b"5.4.5" in detail:
            delivery_row(db.table("mailing_deliveries").delete()).execute()
            raise HTTPException(503, "The mail server paused this send. Resume after the sending limit clears.") from None
        state = "rejected"
    except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused):
        delivery_row(db.table("mailing_deliveries").delete()).execute()
        raise HTTPException(503, "The mail server declined this send. Check your Gmail sending limits before resuming.") from None
    # If the connection ends mid-send, keep the claim. SMTP cannot tell us whether the mail was accepted.
    delivery_row(db.table("mailing_deliveries").update({"status": state})).execute()


@router.post("/staff/campaigns/{campaign_id}/batch/{batch_number}", dependencies=[Depends(require_staff)])
def send_batch(campaign_id: UUID, batch_number: int, db: Client = Depends(get_booking_db),
               settings: Settings = Depends(get_settings)):
    require_mailing_settings(settings)
    with mailing_storage():
        campaign = saved_campaign(db, campaign_id)
        if not campaign:
            raise HTTPException(404, "Email send not found.")
        size = campaign_batch_size(campaign)
        if not 0 <= batch_number < (len(campaign["recipients"]) + size - 1) // size:
            raise HTTPException(404, "Email batch not found.")
        states = delivery_states(db, campaign["id"])
        start = batch_number * size
        end = min(start + size, len(campaign["recipients"]))
        pending = {index: recipient_hash(campaign["recipients"][index])
                   for index in range(start, end) if index not in states}
        if not pending:
            return campaign_progress(db, campaign)
        opt_out = db.table("mailing_unsubscribes").select("recipient_hash").in_(
            "recipient_hash", list(pending.values())
        ).execute().data
        suppressed = {row["recipient_hash"] for row in opt_out}
        active = []
        for index, digest in pending.items():
            if digest in suppressed:
                claim_recipient(db, campaign["id"], index, "skipped")
            else:
                active.append(index)
        if active:
            attachments = decode_attachments([CampaignAttachment(**entry) for entry in campaign.get("attachments", [])])
            try:
                with smtp_connection(settings) as server:
                    for index in active:
                        send_recipient(db, campaign, index, server, settings, attachments)
            except OSError:
                raise HTTPException(503, "SMTP was interrupted. Resume to continue with the remaining recipients. Review any unconfirmed deliveries separately.") from None
        return campaign_progress(db, campaign)


def unsubscribe_recipient(token: str, settings: Settings) -> str:
    if not settings.mailing_signing_key.get_secret_value() or not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", token):
        raise HTTPException(404, "Unsubscribe link not found.")
    digest, signature = token.split(".")
    if not hmac.compare_digest(signature, unsubscribe_signature(digest, settings)):
        raise HTTPException(404, "Unsubscribe link not found.")
    return digest


def unsubscribe_response(body: str) -> HTMLResponse:
    return HTMLResponse(f'<!doctype html><html lang="en"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width, initial-scale=1">'
                        f'<title>Hamptons Fieldhouse email preferences</title><main>{body}</main></html>',
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"})


@router.get("/unsubscribe/{token}", response_class=HTMLResponse, include_in_schema=False)
def confirm_unsubscribe(token: str, settings: Settings = Depends(get_settings)):
    unsubscribe_recipient(token, settings)
    return unsubscribe_response('<h1>Unsubscribe from Hamptons Fieldhouse emails</h1>'
                                '<form method="post"><button type="submit">Unsubscribe</button></form>')


@router.post("/unsubscribe/{token}", response_class=HTMLResponse, include_in_schema=False)
def unsubscribe(token: str, db: Client = Depends(get_booking_db), settings: Settings = Depends(get_settings)):
    digest = unsubscribe_recipient(token, settings)
    with mailing_storage():
        db.table("mailing_unsubscribes").upsert({"recipient_hash": digest}, on_conflict="recipient_hash",
                                               ignore_duplicates=True).execute()
    return unsubscribe_response('<h1>You’re unsubscribed</h1><p>You’ll stop receiving mailing list emails from Hamptons Fieldhouse.</p>')
