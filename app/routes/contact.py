import logging
import re
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from supabase import Client

from app.auth import require_staff
from app.config import Settings, get_settings
from app.email_notifications import send_contact_notification

router = APIRouter(tags=["contact"])
logger = logging.getLogger(__name__)


def get_contact_db(settings: Settings = Depends(get_settings)) -> Client:
    key = settings.supabase_service_role_key.get_secret_value()
    if not settings.supabase_url or not key:
        raise HTTPException(503, "Contact message management is not configured yet.")
    from supabase import ClientOptions, create_client
    return create_client(settings.supabase_url, key,
                         options=ClientOptions(auto_refresh_token=False, persist_session=False))


class ContactMessage(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone_number: str = Field(min_length=7, max_length=30)
    email: EmailStr = Field(max_length=254)
    message: str = Field(min_length=1, max_length=5000)

    @field_validator("phone_number")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        if not re.fullmatch(r"\+?[0-9().\s-]+", value):
            raise ValueError("Enter a valid phone number.")
        if not 7 <= len(re.sub(r"\D", "", value)) <= 15:
            raise ValueError("Enter a phone number containing 7 to 15 digits.")
        return value


class ContactReadState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_read: bool


class ContactSubmission(ContactMessage):
    turnstile_token: str | None = Field(default=None, max_length=2048)


def verify_contact_challenge(token: str | None, settings: Settings) -> str | None:
    secret = settings.turnstile_secret_key.get_secret_value()
    if not secret and not settings.turnstile_site_key:
        return None
    unavailable = "Spam verification is unavailable. Please try again or email us directly."
    if not secret or not settings.turnstile_site_key:
        logger.error("Contact form Turnstile configuration is incomplete")
        raise HTTPException(503, unavailable)
    invalid = "Please complete spam verification again and resend your message."
    if not token:
        raise HTTPException(400, invalid)
    try:
        response = httpx.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                              json={"secret": secret, "response": token}, timeout=5)
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("Contact form Turnstile verification is unavailable")
        raise HTTPException(503, unavailable) from None
    if not isinstance(result, dict) or "internal-error" in (result.get("error-codes") or []):
        raise HTTPException(503, unavailable)
    host = (urlsplit(settings.site_url).hostname or "").removeprefix("www.")
    if (result.get("success") is not True or result.get("action") != "contact"
            or not host or result.get("hostname") not in {host, f"www.{host}"}):
        raise HTTPException(400, invalid)
    return sha256(token.encode()).hexdigest()


@router.post("/contact-messages", status_code=201)
def send_message(data: ContactSubmission, db: Client = Depends(get_contact_db),
                 settings: Settings = Depends(get_settings)) -> dict[str, str]:
    token_hash = verify_contact_challenge(data.turnstile_token, settings)
    values = data.model_dump(exclude={"turnstile_token"})
    if token_hash:
        values["turnstile_token_hash"] = token_hash
    try:
        db.table("contact_messages").insert(values, returning="minimal").execute()
    except (APIError, httpx.HTTPError) as exc:
        if isinstance(exc, APIError) and exc.code == "23505" and "contact_messages_turnstile_token_hash_idx" in exc.message:
            raise HTTPException(400, "Please complete spam verification again and resend your message.") from None
        logger.warning("Contact message storage is unavailable")
        raise HTTPException(
            status_code=503,
            detail="We couldn’t save your message. Please try again or email us directly.",
        ) from None
    send_contact_notification(
        settings, first_name=data.first_name, last_name=data.last_name,
        sender_email=str(data.email), phone_number=data.phone_number, message=data.message,
    )
    return {"message": "Thanks for reaching out! Your message has been received."}


@router.get("/contact-messages/staff", dependencies=[Depends(require_staff)])
def staff_messages(response: Response, db: Client = Depends(get_contact_db)) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return db.table("contact_messages").select(
            "id,first_name,last_name,phone_number,email,message,created_at,read_at"
        ).order("created_at", desc=True).limit(200).execute().data or []
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, "Contact messages could not be loaded. Please retry.") from None


@router.patch("/contact-messages/staff/{message_id}", dependencies=[Depends(require_staff)])
def set_message_read_state(message_id: UUID, state: ContactReadState,
                           db: Client = Depends(get_contact_db)) -> dict:
    try:
        rows = db.table("contact_messages").update({
            "read_at": datetime.now(timezone.utc).isoformat() if state.is_read else None
        }).eq("id", str(message_id)).execute().data
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, "The message status could not be updated. Please retry.") from None
    if not rows:
        raise HTTPException(404, "Contact message not found.")
    return rows[0]
