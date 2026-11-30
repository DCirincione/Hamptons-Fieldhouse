# Hamptons Fieldhouse

FastAPI starter with Supabase and native Vercel deployment support. Requires Python 3.13.

## Local development

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --reload
```

- Homepage: http://localhost:8000
- Interactive API docs: http://localhost:8000/docs
- Health check: http://localhost:8000/api/health

The starter runs without Supabase credentials. Add your project's URL and publishable
key (or legacy anon key) to `.env` when you are ready to use the database.
Keep row level security enabled and add policies for the data your API should access.
Email/password accounts are available at `/account`. Staff access requires a
confirmed account with an admin role; see [account and booking setup](docs/bookings.md).

For owner-facing instructions on managing the schedule, services, bookings, contact
messages, and About Us gallery, see the [Hamptons Fieldhouse owner manual](docs/owner-user-manual.md).

## Website styles and pages

Home (`/`) and About Us (`/about`) extend `app/web/templates/base.html`, which
loads the shared stylesheets for every page:

- `app/web/assets/global.css`: brand colors and font variables, Anton headings,
  DM Sans body text, and the Georgia accent font.
- `app/web/assets/styles.css`: shared components, page layouts, and responsive rules.

New pages should extend `base.html` and use the existing CSS variables instead of
hard-coded colors or fonts. Use semantic heading elements to inherit Anton.

## Add routes

Create route modules in `app/routes/` and register their routers in `app/main.py`.
For database routes, inject the Supabase client:

```python
from fastapi import APIRouter, Depends
from supabase import Client

from app.dependencies import get_supabase

router = APIRouter(prefix="/items", tags=["items"])

@router.get("")
def list_items(db: Client = Depends(get_supabase)):
    return db.table("items").select("*").limit(100).execute().data
```

This example requires an `items` table and an appropriate select policy in Supabase.
Use regular `def` routes with this synchronous client. Requests use the configured
project key; authenticated user tokens are not automatically forwarded to Supabase.

## Deploy to Vercel

1. Push this repository and import it as a new Vercel project.
2. Use the repository root as the Root Directory and the FastAPI framework preset.
   Keep the default build settings. Vercel discovers `app/main.py` and installs
   `requirements.txt`; no custom routing configuration is needed.
3. Add `SUPABASE_URL`, `SUPABASE_KEY`, `SITE_URL`, and `CORS_ORIGINS` in Vercel's
   production environment settings. Set `SITE_URL` to the canonical HTTPS origin
   and `CORS_ORIGINS` to a JSON array of exact allowed origins. Set
   `SQUARE_WEBHOOK_URL` to `SITE_URL + "/api/square/webhook"` and update the
   matching Square webhook subscription URL and signature key.
4. Deploy, then visit `/docs` and `/api/health` on the deployment URL.

Environment files are ignored by Git. Vercel needs the variables set in its dashboard;
it will not receive your local `.env`.

References: [FastAPI on Vercel](https://vercel.com/docs/frameworks/backend/fastapi)
and [Supabase Python client](https://supabase.com/docs/reference/python/initializing).

## Contact form

`/contact` posts First Name, Last Name, Phone Number, Email, and Message to
`/api/contact-messages`. The endpoint writes through the server-only
`SUPABASE_SERVICE_ROLE_KEY`. The form reports success after storage succeeds.

To enable Cloudflare Turnstile, first deploy the service-role contact endpoint and
apply `scripts/sql/contact_form_turnstile.sql` in the Supabase SQL Editor. The SQL
blocks direct public inserts and prevents a challenge token from being used twice.
Create a Managed widget for `hamptonsfieldhouse.com` and `www.hamptonsfieldhouse.com`,
then add `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` to Vercel and redeploy.
The server verifies the token, hostname, and contact form action before saving a
message or sending an email alert. For local testing, use Cloudflare's test keys.

Optional email alerts send new contact form messages to
`EMAIL_NOTIFICATION_TO` (defaults to `hamptonsfieldhouse@gmail.com`). Configure
`SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, `SMTP_USERNAME`, and `SMTP_PASSWORD` in
the server environment. For Gmail, use a Google App Password for `SMTP_PASSWORD`,
not the account's regular password. Without SMTP credentials, messages continue to
be stored in Supabase and no email alert is sent.

## Admin email list

Apply `scripts/sql/admin_mailing_list.sql` in Supabase. The Email List tab in
Staff Bookings reads past and new bookings and program registrations, deduplicates
email addresses, and excludes contact-form submissions. Owners can compose one
email and send it to selected addresses or everyone eligible.
Use this list for registration-related messages recipients agreed to receive.

Mailing reuses the same SMTP account as contact notifications. To enable sending,
add a stable random `MAILING_SIGNING_KEY` to the server environment and use the
site's public HTTPS `SITE_URL`. Keep the signing key private and stable so older
unsubscribe links continue to work. All sends share the account's Gmail quota.
If interrupted, use **Resume send** in the same browser tab. The progress count
shows how many messages SMTP accepted, rejected, or left unconfirmed. A resumed
send continues with unattempted recipients and leaves unconfirmed attempts for review.

For email attachments, apply `scripts/sql/mailing_attachments.sql` after the
mailing list schema is installed. Owners can add up to five files totaling
3 MB per email. The composer accepts common images, PDFs, and modern Word,
Excel, and PowerPoint files. Saved campaigns retain their attachments when resumed.

### Shared content cards

Wrap major content groups on all new pages with `class="card"` (or `panel`).
The global stylesheet provides the same navy-tinted border, rounded corners,
responsive padding, and soft shadow used on Home, About Us, and Contact.
Use `card-inset` for smaller grouped details within a card. Adjust the shared
`--border-card`, `--shadow-card`, `--padding-card`, and radius variables in
`global.css` to update the treatment site-wide.

Use `page-heading` for page titles and subtitles: these introductions are compact,
unboxed, and aligned with the content container. Reserve `card` for content groups.

## Book & Register

`/space-rentals` offers service-specific calendars for full-field rentals, the
combined speed/agility and batting cage, and both birthday packages. Customers
choose a time, review pricing/extras, and submit a request that holds the slot
pending staff approval. `/admin/bookings` lets staff approve or cancel requests.
Staff can also block individual dates, daily repeats, or selected weekdays for
regular customers, and release one occurrence or a whole series. Square and
automated email/SMS notifications are not integrated yet.

Configure the server-only `SUPABASE_SERVICE_ROLE_KEY` and `SITE_URL` after the
database has been provisioned outside this repository. Booking fails closed until
configured; the JSON catalog fallback does not invent available times. See
[booking setup and tests](docs/bookings.md) for application configuration.

Customer accounts at `/account` include a name/phone profile, upcoming and past
bookings, and approval status updates every 20 seconds while visible. Booking
requires a confirmed account and supports cash/Venmo plus selected-date repeat
requests.

## Admin photo gallery

The Photo Gallery tab in `/admin/bookings` lets administrators add and remove About
Us carousel images and edit their section labels, captions, and accessible image
descriptions. The required gallery table and `gallery-images` storage bucket are
managed outside this repository. Uploads are resized in the browser and are limited
to JPEG, PNG, or WebP.
