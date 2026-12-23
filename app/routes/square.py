"""Square booking payments. Only verified Square completion approves dates."""
import base64
import hashlib
import hmac
from datetime import date, datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import urlparse
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator
from starlette.concurrency import run_in_threadpool

from app.auth import verified_customer
from app.config import Settings, get_settings
from app.routes.bookings import get_booking_db
from app.routes.contact import ContactMessage
from app.routes.rentals import get_rental_catalog

router = APIRouter(prefix='/square', tags=['payments'])


def square_credentials(settings):
    if settings.square_environment == 'production':
        return {
            'access_token': settings.square_production_access_token.get_secret_value(),
            'application_id': settings.square_production_application_id,
            'location_id': settings.square_production_location_id,
            'webhook_signature_key': settings.square_production_webhook_signature_key.get_secret_value(),
            'api_base': 'https://connect.squareup.com/v2',
        }
    return {
        'access_token': settings.square_sandbox_access_token.get_secret_value(),
        'application_id': settings.square_sandbox_application_id,
        'location_id': settings.square_sandbox_location_id,
        'webhook_signature_key': settings.square_sandbox_webhook_signature_key.get_secret_value(),
        'api_base': 'https://connect.squareupsandbox.com/v2',
    }


def credentials_configured(settings):
    credentials = square_credentials(settings)
    return bool(credentials['access_token']) and bool(credentials['location_id'])


def configured(settings):
    return settings.square_booking_payments_enabled and credentials_configured(settings)


def require_square(settings):
    if not configured(settings):
        raise HTTPException(503, 'Square checkout is not available yet.')


def square_request(settings, method, path, body=None):
    if not credentials_configured(settings):
        raise HTTPException(503, 'Square is not configured yet.')
    credentials = square_credentials(settings)
    try:
        response = httpx.request(method, credentials['api_base'] + path,
            headers={'Authorization': 'Bearer ' + credentials['access_token'],
                     'Square-Version': '2026-09-16'}, json=body, timeout=25)
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Payment status is uncertain. Check payment status before trying another payment.') from None
    return response.status_code, data


def db_rpc(db, name, params):
    try:
        return db.rpc(name, params).execute().data
    except APIError as exc:
        if exc.code in ('22023', 'P0001'):
            raise HTTPException(409, 'These dates are no longer payable or a payment is processing. Refresh My Bookings and check payment status.') from None
        if exc.code in ('PGRST202', 'PGRST204', '42883', '42703'):
            raise HTTPException(503, 'Square checkout needs a database update. Apply scripts/sql/square_hosted_booking_checkout.sql in Supabase, then retry from My Bookings.') from None
        raise HTTPException(503, 'Payment records are unavailable. Check payment status before retrying.') from None
    except httpx.HTTPError:
        raise HTTPException(503, 'Payment records are unavailable. Check payment status before retrying.') from None


class Dates(BaseModel):
    model_config = ConfigDict(extra='forbid')
    booking_ids: list[UUID] = Field(min_length=1, max_length=30)


class Charge(Dates):
    request_id: UUID
    expected_amount_cents: int = Field(gt=0, strict=True)
    source_id: str = Field(min_length=1, max_length=2048)


class HostedCheckout(Dates):
    request_id: UUID


class CampRegistration(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    request_id: UUID
    service_slug: str = Field(min_length=1, max_length=80, pattern=r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
    session_label: str = Field(min_length=1, max_length=240)
    price_label: str = Field(min_length=1, max_length=80)
    expected_amount_cents: int | None = Field(default=None, ge=0, le=10_000_000, strict=True)
    guardian_name: str = Field(min_length=2, max_length=160)
    guardian_email: EmailStr = Field(max_length=254)
    guardian_phone: str = Field(min_length=7, max_length=30)
    participant_name: str = Field(min_length=2, max_length=160)
    participant_grade: str = Field(min_length=1, max_length=80)
    participant_birth_date: date | None = None
    registration_answers: dict[UUID, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]] = Field(default_factory=dict, max_length=10)
    waiver_confirmed: bool

    @field_validator('guardian_phone')
    @classmethod
    def valid_phone(cls, value: str) -> str:
        return ContactMessage.validate_phone(value)


def payable_rows(db, user, ids):
    ids = [str(i) for i in ids]
    if len(set(ids)) != len(ids):
        raise HTTPException(422, 'Choose each date once.')
    try:
        rows = db.table('bookings').select('id,total_price_cents,starts_at,status,payment_status,square_attempt_id').eq(
            'customer_user_id', str(user.id)).in_('id', ids).execute().data
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Could not check your booking totals.') from None
    if len(rows) != len(ids) or any(r['status'] not in ('pending', 'confirmed') or r['payment_status'] != 'unpaid'
            or r.get('square_attempt_id') or datetime.fromisoformat(r['starts_at'].replace('Z','+00:00')) <= datetime.now(timezone.utc) for r in rows):
        raise HTTPException(409, 'One or more dates are no longer payable. Refresh My Bookings.')
    return rows


def require_booking_checkout_enabled(db, user, ids):
    try:
        rows = db.table('bookings').select('id,offerings(category,program_data)').eq(
            'customer_user_id', str(user.id)).in_('id', [str(value) for value in ids]).execute().data
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Could not check this service’s checkout setting.') from None
    if len(rows) != len(ids):
        raise HTTPException(404, 'One or more bookings could not be found.')
    for row in rows:
        offering = row.get('offerings') or {}
        category = offering.get('category')
        enabled = (offering.get('program_data') or {}).get('square_checkout_enabled', category in ('camp', 'clinic'))
        if category in ('field_rental', 'birthday') and not enabled:
            raise HTTPException(403, 'Please call 631-278-4374 to arrange payment for this service.')


@router.get('/config')
def config(response: Response, settings: Settings = Depends(get_settings)):
    response.headers['Cache-Control'] = 'no-store'
    rental_services = {}
    for offering in get_rental_catalog():
        if offering.get('category') in ('field_rental', 'birthday'):
            data = offering.get('program_data') or {}
            rental_services[offering['slug']] = bool(data.get('square_checkout_enabled', False))
    return {'enabled': bool(configured(settings)), 'environment': settings.square_environment,
            'rental_services': rental_services}


@router.post('/quote')
def quote(data: Dates, user=Depends(verified_customer), db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    require_square(settings)
    require_booking_checkout_enabled(db, user, data.booking_ids)
    ids = [str(value) for value in data.booking_ids]
    try:
        rows = db.table('bookings').select('id,square_attempt_id').eq('customer_user_id', str(user.id)).in_('id', ids).execute().data
        attempt_ids = {row.get('square_attempt_id') for row in rows}
        if len(rows) == len(ids) and len(attempt_ids) == 1 and None not in attempt_ids:
            existing = db.table('booking_square_payments').select('*').eq('id', next(iter(attempt_ids))).execute().data
            if (existing and existing[0].get('status') == 'processing'
                    and not existing[0].get('source_id')
                    and sorted(existing[0].get('booking_ids', [])) == sorted(ids)):
                return {'amount_cents': existing[0]['amount_cents'], 'currency': 'USD',
                        'date_count': len(ids), 'billing_contact': {'email': user.email}}
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Could not check your booking totals.') from None
    rows = payable_rows(db, user, data.booking_ids)
    metadata = getattr(user, 'user_metadata', {}) or {}
    names = str(metadata.get('name', '')).split(maxsplit=1)
    contact = {'email': user.email}
    if names:
        contact['givenName'] = names[0]
    if len(names) > 1:
        contact['familyName'] = names[1]
    if metadata.get('phone_number'):
        contact['phone'] = metadata['phone_number']
    return {'amount_cents': sum(r['total_price_cents'] for r in rows), 'currency': 'USD',
            'date_count': len(rows), 'billing_contact': contact}


@router.post('/checkout')
def hosted_checkout(data: HostedCheckout, user=Depends(verified_customer),
                    db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    require_square(settings)
    require_booking_checkout_enabled(db, user, data.booking_ids)
    ids = [str(value) for value in data.booking_ids]
    # Do one read to reuse a previous attempt or calculate the amount. The
    # begin-payment RPC repeats all payable/ownership/amount checks atomically.
    try:
        rows = db.table('bookings').select(
            'id,total_price_cents,starts_at,status,payment_status,square_attempt_id'
        ).eq('customer_user_id', str(user.id)).in_('id', ids).execute().data
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Could not check your booking payment.') from None
    credentials = square_credentials(settings)
    attempt = None
    if len(rows) == len(ids) and rows and all(row.get('square_attempt_id') for row in rows):
        attempt_ids = {row['square_attempt_id'] for row in rows}
        if len(attempt_ids) == 1:
            try:
                existing = db.table('booking_square_payments').select('*').eq('id', next(iter(attempt_ids))).execute().data
            except (APIError, httpx.HTTPError):
                raise HTTPException(503, 'Could not check your booking payment.') from None
            if (existing and existing[0].get('status') == 'processing'
                    and sorted(existing[0].get('booking_ids', [])) == sorted(ids)):
                attempt = existing[0]
                if attempt.get('source_id'):
                    raise HTTPException(409, 'A card payment is already processing. Check payment status before starting another payment.')
                if attempt.get('square_order_id') and attempt.get('payment_link_url'):
                    return {'checkout_url': attempt['payment_link_url']}
            elif existing:
                raise HTTPException(409, 'This booking is part of a different or completed Square checkout. Refresh My Bookings.')
    if attempt is None:
        payable = [row for row in rows if row.get('status') in ('pending', 'confirmed')
                   and row.get('payment_status') == 'unpaid' and not row.get('square_attempt_id')
                   and datetime.fromisoformat(row['starts_at'].replace('Z', '+00:00')) > datetime.now(timezone.utc)]
        if len(payable) != len(ids):
            raise HTTPException(409, 'One or more dates are no longer payable. Refresh My Bookings.')
        amount_cents = sum(row['total_price_cents'] for row in payable)
        attempt = db_rpc(db, 'begin_booking_square_payment', {
            'p_id': str(data.request_id), 'p_user_id': str(user.id), 'p_booking_ids': ids,
            'p_source': '', 'p_location': credentials['location_id'], 'p_expected': amount_cents})
    if attempt.get('square_order_id') and attempt.get('payment_link_url'):
        return {'checkout_url': attempt['payment_link_url']}
    options = {}
    site = urlparse(settings.site_url)
    if site.scheme == 'https' and site.hostname:
        options['redirect_url'] = settings.site_url.rstrip('/') + '/account?booking_checkout=complete'
    code, result = square_request(settings, 'POST', '/online-checkout/payment-links', {
        'idempotency_key': attempt['id'],
        'description': f"Hamptons Fieldhouse booking {attempt['id']}",
        'payment_note': f"Fieldhouse booking {attempt['id']}",
        'order': {
            'location_id': credentials['location_id'],
            'reference_id': attempt['id'],
            'line_items': [{
                'name': f"Fieldhouse booking · {len(ids)} date{'s' if len(ids) != 1 else ''}",
                'quantity': '1',
                'base_price_money': {'amount': attempt['amount_cents'], 'currency': 'USD'},
            }],
            'pricing_options': {'auto_apply_taxes': False},
        },
        'checkout_options': options,
    })
    link = result.get('payment_link', {})
    order_id, checkout_url = link.get('order_id'), link.get('url')
    parsed = urlparse(checkout_url or '')
    allowed_hosts = {'sandbox.square.link'} if settings.square_environment == 'sandbox' else {'square.link', 'checkout.square.site'}
    if (code not in (200, 201) or not order_id or parsed.scheme != 'https'
            or parsed.hostname not in allowed_hosts):
        raise HTTPException(502, 'Square could not start secure checkout. Your booking is still held; try again or check payment status.')
    attempt = db_rpc(db, 'attach_booking_square_link', {
        'p_id': attempt['id'], 'p_order_id': order_id, 'p_url': checkout_url})
    return {'checkout_url': attempt['payment_link_url']}


@router.post('/camp-checkout')
def camp_checkout(data: CampRegistration, db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    if not data.waiver_confirmed:
        raise HTTPException(422, 'A parent or guardian must confirm the participant waiver before registering.')
    try:
        offerings = db.table('offerings').select('id,name,category,published,program_data').eq(
            'slug', data.service_slug).limit(1).execute().data
        if not offerings or not offerings[0]['published'] or offerings[0]['category'] not in ('camp', 'clinic'):
            raise HTTPException(404, 'This program is not accepting registrations right now.')
        offering = offerings[0]
        program = offering.get('program_data') or {}
        if data.session_label not in (program.get('sessions') or []):
            raise HTTPException(409, 'That session is no longer available. Refresh the page and try again.')
        selected = next((option for option in (program.get('price_options') or [])
                         if option.get('label') == data.price_label), None)
        amount_cents = selected.get('price_cents') if selected else None
        if type(amount_cents) is not int or amount_cents < 0:
            raise HTTPException(409, 'That registration option is no longer available. Refresh the page and try again.')
        if data.expected_amount_cents is not None and data.expected_amount_cents != amount_cents:
            raise HTTPException(409, 'That registration price has changed. Refresh the page and try again.')
        if amount_cents > 0:
            require_square(settings)
        birth_date = data.participant_birth_date.isoformat() if data.participant_birth_date else None
        answers = {str(field_id): value for field_id, value in data.registration_answers.items()}
        requested_id = str(data.request_id)
        is_clinic = offering['category'] == 'clinic'
        existing = db.table('camp_registrations').select('*').eq('request_id', requested_id).limit(1).execute().data
        checkout_id = requested_id
        if existing:
            registration = existing[0]
        else:
            fields = []
            if is_clinic:
                fields = program.get('registration_fields') or []
                if not data.participant_birth_date or data.participant_birth_date > datetime.now(ZoneInfo('America/New_York')).date():
                    raise HTTPException(422, 'Enter a valid participant date of birth.')
            elif birth_date:
                raise HTTPException(422, 'Date of birth is only collected for clinic registrations.')
            if answers.keys() != {field['id'] for field in fields}:
                raise HTTPException(422, 'Complete the clinic registration fields. If the form has changed, refresh the page and try again.')
            saved_answers = [dict(id=field['id'], label=field['label'], value=answers[field['id']]) for field in fields]
            try:
                function = 'begin_clinic_registration' if is_clinic else 'reserve_camp_registration'
                reserved = db.rpc(function, {
                    'p_id': requested_id, 'p_offering_id': offering['id'],
                    'p_session_label': data.session_label, 'p_price_label': data.price_label,
                    'p_amount_cents': amount_cents, 'p_guardian_name': data.guardian_name,
                    'p_guardian_email': str(data.guardian_email), 'p_guardian_phone': data.guardian_phone,
                    'p_participant_name': data.participant_name, 'p_participant_grade': data.participant_grade,
                    'p_participant_birth_date': birth_date, 'p_registration_answers': saved_answers,
                }).execute().data
                if is_clinic:
                    if not reserved:
                        raise HTTPException(503, 'Could not load the saved registration. Please retry.')
                    checkout_id = reserved
            except APIError as exc:
                detail = getattr(exc, 'message', '') or str(exc)
                if exc.code == 'P0001' and 'session is full' in detail.casefold():
                    raise HTTPException(409, 'That camp or clinic session is full. Choose another session or contact the Fieldhouse.') from None
                if exc.code == 'P0002':
                    raise HTTPException(409, 'That session or registration option is no longer available. Refresh the page and try again.') from None
                if exc.code in ('PGRST202', 'PGRST205', 'PGRST204', '42P01', '42703'):
                    raise HTTPException(503, 'Clinic registration needs a database update. Run scripts/sql/camp_registration_capacity.sql in Supabase.') from None
                if exc.code == '23514' and amount_cents == 0:
                    raise HTTPException(503, 'Free registration is temporarily unavailable. Please contact the Fieldhouse.') from None
                raise
            rows = db.table('camp_registrations').select('*').eq('request_id', checkout_id).limit(1).execute().data
            if not rows:
                raise HTTPException(503, 'Could not load the saved registration. Please retry.')
            registration = rows[0]
        same_participant = registration['participant_name'] == data.participant_name
        if checkout_id != requested_id:
            same_participant = (' '.join(registration['participant_name'].lower().split())
                                == ' '.join(data.participant_name.lower().split()))
        same = (registration['offering_id'] == offering['id']
                and registration['session_label'] == data.session_label
                and registration['price_label'] == data.price_label
                and registration['amount_cents'] == amount_cents
                and registration['guardian_name'] == data.guardian_name
                and registration['guardian_email'].casefold() == str(data.guardian_email).casefold()
                and registration['guardian_phone'] == data.guardian_phone
                and same_participant
                and registration['participant_grade'] == data.participant_grade
                and registration.get('participant_birth_date') == birth_date
                and {answer['id']: answer['value'] for answer in registration.get('registration_answers', [])} == answers)
        if not same:
            if checkout_id != requested_id:
                raise HTTPException(409, 'An active signup already exists for this participant and session. Contact the Fieldhouse to check or change it.')
            raise HTTPException(409, 'This registration request has already been used. Refresh the form and try again.')
        if registration.get('removed_at'):
            raise HTTPException(409, 'This clinic registration was removed. Start a new registration if you still want to attend.')
        if amount_cents == 0:
            if registration['status'] != 'confirmed':
                raise HTTPException(503, 'Could not confirm this registration. Please contact the Fieldhouse.')
            return {'status': 'confirmed'}
        if registration['status'] == 'paid':
            raise HTTPException(409, 'This registration has already been paid.')
        if registration['status'] == 'payment_failed':
            raise HTTPException(409, 'Payment did not complete. Refresh the registration form to try again.')
        if registration.get('payment_link_url'):
            return {'checkout_url': registration['payment_link_url']}
        credentials = square_credentials(settings)
        options = {}
        site = urlparse(settings.site_url)
        if site.scheme == 'https' and site.hostname:
            options['redirect_url'] = settings.site_url.rstrip('/') + '/space-rentals?camp_registration=complete'
        code, result = square_request(settings, 'POST', '/online-checkout/payment-links', {
            'idempotency_key': checkout_id,
            'description': f"{offering['name']} · {data.price_label}",
            'payment_note': f"Camp registration {checkout_id}",
            'pre_populated_data': {'buyer_email': registration['guardian_email']},
            'order': {
                'location_id': credentials['location_id'], 'reference_id': checkout_id,
                'line_items': [{
                    'name': f"{offering['name']} · {data.price_label} · {data.session_label}",
                    'quantity': '1',
                    'base_price_money': {'amount': amount_cents, 'currency': 'USD'},
                }],
                'pricing_options': {'auto_apply_taxes': False},
            },
            'checkout_options': options,
        })
        link = result.get('payment_link', {})
        order_id, checkout_url = link.get('order_id'), link.get('url')
        parsed = urlparse(checkout_url or '')
        allowed_hosts = {'sandbox.square.link'} if settings.square_environment == 'sandbox' else {'square.link', 'checkout.square.site'}
        if code not in (200, 201) or not order_id or parsed.scheme != 'https' or parsed.hostname not in allowed_hosts:
            raise HTTPException(502, 'Square could not start secure checkout. Your registration is saved; retry from this form.')
        db.table('camp_registrations').update({
            'square_order_id': order_id, 'payment_link_url': checkout_url,
        }).eq('request_id', checkout_id).execute()
        return {'checkout_url': checkout_url}
    except HTTPException:
        raise
    except APIError as exc:
        if exc.code in ('PGRST205', 'PGRST204', '42P01', '42703'):
            raise HTTPException(503, 'Camp registration needs a database update. Rerun scripts/sql/dynamic_booking_offerings.sql in Supabase.') from None
        raise HTTPException(503, 'Could not save this registration. Please retry.') from None
    except HTTPError:
        raise HTTPException(503, 'Could not reach the registration service. Please retry.') from None


def finish(db, attempt, payment):
    if (payment.get('reference_id') != attempt['id'] or payment.get('location_id') != attempt['location_id']
            or payment.get('amount_money') != {'amount': attempt['amount_cents'], 'currency': 'USD'}
            or payment.get('source_type') != 'CARD' or not payment.get('id')):
        raise HTTPException(409, 'Payment verification needs staff review. Do not pay again.')
    status = payment.get('status')
    if status in ('COMPLETED', 'FAILED', 'CANCELED'):
        return db_rpc(db, 'finish_booking_square_payment', {'p_id': attempt['id'], 'p_payment_id': payment['id'], 'p_completed': status == 'COMPLETED'})
    return {'status': 'processing'}


def process(db, settings, attempt):
    if attempt['status'] != 'processing':
        return {'status': attempt['status']}
    if attempt.get('square_order_id'):
        return process_hosted(db, settings, attempt)
    # Never replay an old unknown charge indefinitely after Square's idempotency window.
    if datetime.fromisoformat(attempt['created_at'].replace('Z','+00:00')) < datetime.now(timezone.utc) - timedelta(hours=1):
        raise HTTPException(409, 'This payment needs staff reconciliation. Do not pay again; contact the Fieldhouse.')
    code, result = square_request(settings, 'POST', '/payments', {
        'idempotency_key': attempt['id'], 'source_id': attempt['source_id'],
        'amount_money': {'amount': attempt['amount_cents'], 'currency': 'USD'},
        'location_id': attempt['location_id'], 'reference_id': attempt['id'], 'autocomplete': True,
    })
    if result.get('payment'):
        return finish(db, attempt, result['payment'])
    # Only explicit card failures release dates for a new attempt. Timeouts/unknown
    # responses retain the durable request and are retried with the SAME Square key.
    declined = {'CARD_DECLINED', 'CVV_FAILURE', 'ADDRESS_VERIFICATION_FAILURE', 'CARD_EXPIRED',
                'INSUFFICIENT_FUNDS', 'GENERIC_DECLINE', 'INVALID_CARD', 'CARD_NOT_SUPPORTED',
                'VERIFY_CVV_FAILURE', 'VERIFY_AVS_FAILURE', 'CARD_TOKEN_EXPIRED', 'INVALID_EXPIRATION'}
    errors = {e.get('code') for e in result.get('errors', [])}
    if code == 400 and errors and errors <= declined:
        return db_rpc(db, 'finish_booking_square_payment', {'p_id': attempt['id'], 'p_payment_id': None, 'p_completed': False})
    raise HTTPException(503, 'Payment status is uncertain. Use Check payment status; do not start another payment.')


def finish_hosted(db, attempt, payment):
    if (payment.get('order_id') != attempt.get('square_order_id')
            or payment.get('location_id') != attempt['location_id']
            or payment.get('amount_money') != {'amount': attempt['amount_cents'], 'currency': 'USD'}
            or not payment.get('id')):
        raise HTTPException(409, 'Payment verification needs staff review. Do not pay again.')
    if payment.get('status') == 'COMPLETED':
        return db_rpc(db, 'finish_booking_square_payment', {
            'p_id': attempt['id'], 'p_payment_id': payment['id'], 'p_completed': True})
    # A hosted link can be retried after a declined payment. Keep the dates locked
    # to this same link until Square confirms completion.
    return {'status': 'processing'}


def process_hosted(db, settings, attempt):
    code, result = square_request(settings, 'GET', '/orders/' + attempt['square_order_id'])
    order = result.get('order', {})
    if code != 200 or not order:
        raise HTTPException(503, 'Could not check hosted checkout status.')
    if (order.get('id') != attempt['square_order_id'] or order.get('location_id') != attempt['location_id']
            or order.get('reference_id') != attempt['id']
            or order.get('total_money') != {'amount': attempt['amount_cents'], 'currency': 'USD'}):
        raise HTTPException(409, 'Payment verification needs staff review. Do not pay again.')
    for tender in order.get('tenders', []):
        payment_id = tender.get('payment_id')
        if not payment_id:
            continue
        payment_code, payment_result = square_request(settings, 'GET', '/payments/' + payment_id)
        if payment_code != 200 or not payment_result.get('payment'):
            raise HTTPException(503, 'Could not check hosted checkout status.')
        outcome = finish_hosted(db, attempt, payment_result['payment'])
        if outcome.get('status') == 'completed':
            return outcome
    return {'status': 'processing'}


@router.post('/pay')
def pay(data: Charge, user=Depends(verified_customer), db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    require_square(settings)
    require_booking_checkout_enabled(db, user, data.booking_ids)
    if data.source_id.upper() in ('CASH', 'EXTERNAL'):
        raise HTTPException(422, 'Use a card through the Square payment form.')
    attempt = db_rpc(db, 'begin_booking_square_payment', {'p_id': str(data.request_id), 'p_user_id': str(user.id),
        'p_booking_ids': [str(i) for i in data.booking_ids], 'p_source': data.source_id,
        'p_location': square_credentials(settings)['location_id'], 'p_expected': data.expected_amount_cents})
    return process(db, settings, attempt)


@router.post('/reconcile')
def reconcile(user=Depends(verified_customer), db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    require_square(settings)
    try:
        rows = db.table('booking_square_payments').select('*').eq('customer_user_id', str(user.id)).eq('status','processing').limit(30).execute().data
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Could not check payment status.') from None
    results = [process(db, settings, row) for row in rows]
    return {'processing': any(r['status'] == 'processing' for r in results), 'checked': len(results)}


@router.post('/webhook')
async def webhook(request: Request, db=Depends(get_booking_db), settings: Settings=Depends(get_settings)):
    require_square(settings)
    key = square_credentials(settings)['webhook_signature_key']
    url = settings.square_webhook_url
    if not key or not url:
        raise HTTPException(503, 'Webhook is not configured.')
    raw = await request.body()
    expected = base64.b64encode(hmac.new(key.encode(), url.encode() + raw, hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(expected, request.headers.get('x-square-hmacsha256-signature','')):
        raise HTTPException(403, 'Invalid signature.')
    event = await request.json()
    return await run_in_threadpool(handle_webhook, event, db, settings)


def handle_webhook(event, db, settings):
    try:
        payment_id = event.get('data',{}).get('object',{}).get('payment',{}).get('id')
        if event.get('type') not in ('payment.created','payment.updated') or not payment_id:
            return {'received': True}
        code, result = square_request(settings, 'GET', '/payments/' + payment_id)
        if code != 200 or not result.get('payment'):
            raise HTTPException(503, 'Could not verify payment.')
        payment = result['payment']
        order_id = payment.get('order_id')
        if order_id:
            rows = db.table('booking_square_payments').select('*').eq('square_order_id', order_id).execute().data
            if rows:
                finish_hosted(db, rows[0], payment)
                return {'received': True}
            registrations = db.table('camp_registrations').select('*').eq('square_order_id', order_id).limit(1).execute().data
            if registrations:
                registration = registrations[0]
                if (payment.get('order_id') != order_id
                        or payment.get('location_id') != square_credentials(settings)['location_id']
                        or payment.get('amount_money') != {'amount': registration['amount_cents'], 'currency': 'USD'}):
                    raise HTTPException(409, 'Camp payment verification needs staff review.')
                status = payment.get('status')
                updates = {'square_payment_id': payment.get('id')}
                if status == 'COMPLETED':
                    updates['status'] = 'paid'
                elif status in ('FAILED', 'CANCELED'):
                    updates['status'] = 'payment_failed'
                db.table('camp_registrations').update(updates).eq('id', registration['id']).execute()
                return {'received': True}
        try:
            attempt_id = str(UUID(payment.get('reference_id','')))
        except (ValueError, TypeError):
            return {'received': True}
        rows = db.table('booking_square_payments').select('*').eq('id', attempt_id).execute().data
        if rows:
            finish(db, rows[0], payment)
    except (APIError, httpx.HTTPError):
        raise HTTPException(503, 'Payment reconciliation unavailable.') from None
    return {'received': True}
