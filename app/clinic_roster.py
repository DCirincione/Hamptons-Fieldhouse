"""Printable registration rosters for the staff clinic dashboard."""
from collections.abc import Iterable
from datetime import datetime
from io import BytesIO
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer


def clinic_roster_pdf(clinic_name: str, sessions: Iterable[str], registrations: list[dict]) -> bytes:
    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=letter, leftMargin=42, rightMargin=42,
        topMargin=42, bottomMargin=42, title=f"{clinic_name} Clinic Roster",
        author="Hamptons Fieldhouse",
    )
    styles = getSampleStyleSheet()
    navy = colors.HexColor("#082754")
    styles["Heading1"].textColor = navy
    styles["Heading3"].textColor = navy
    story = [Paragraph("Clinic Roster", styles["Normal"]), Paragraph(escape(clinic_name), styles["Heading1"])]

    payment_labels = {"confirmed": "Free", "paid": "Paid", "awaiting_payment": "Awaiting payment"}
    by_session: dict[str, list[dict]] = {session: [] for session in sessions}
    for registration in registrations:
        if registration["status"] in payment_labels:
            by_session[registration["session_label"]].append(registration)

    def detail(label, value):
        return Paragraph(f"<b>{escape(label)}:</b> {escape(value or 'Not provided')}", styles["Normal"])

    for session, participants in by_session.items():
        heading = Paragraph(f"{escape(session)} • {len(participants)} registered", styles["Heading3"])
        rows = [[heading, ""], ["Participant and guardian", "Registration and payment"]]
        for registration in participants:
            participant = [
                Paragraph(escape(registration["participant_name"]), styles["Heading3"]),
                detail("Grade", registration.get("participant_grade")),
                detail("Date of birth", registration.get("participant_birth_date")),
                detail("Parent or guardian", registration.get("guardian_name")),
                detail("Email", registration.get("guardian_email")),
                detail("Phone", registration.get("guardian_phone")),
            ]
            participant.extend(detail(answer["label"], answer["value"]) for answer in registration.get("registration_answers", []))
            amount = registration.get("amount_cents")
            created_at = registration.get("created_at")
            registered = datetime.fromisoformat(created_at).astimezone(ZoneInfo("America/New_York")) if created_at else None
            signup = [
                detail("Payment", payment_labels[registration["status"]]),
                detail("Option", registration.get("price_label")),
                detail("Amount", f"${amount / 100:,.2f}" if amount is not None else None),
                detail("Waiver", "Confirmed" if registration.get("waiver_confirmed") else None),
                detail("Registered", registered.strftime("%b %d, %Y %I:%M %p %Z") if registered else None),
            ]
            rows.append([participant, signup])
        table_style = [
            ("SPAN", (0, 0), (1, 0)),
            ("BACKGROUND", (0, 0), (1, 1), colors.HexColor("#ECF0F5")),
            ("FONTNAME", (0, 1), (1, 1), "Helvetica-Bold"),
            ("TEXTCOLOR", (0, 1), (1, 1), navy),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("LINEBELOW", (0, 1), (-1, -1), 0.35, colors.HexColor("#CDD5DF")),
        ]
        if not participants:
            rows.append(["No active registrations for this session.", ""])
            table_style.append(("SPAN", (0, 2), (1, 2)))
        story.append(LongTable(rows, colWidths=[312, 204], repeatRows=2, splitInRow=1, style=table_style))
        story.append(Spacer(1, 14))

    if not by_session:
        story.append(Paragraph("No session dates are listed for this clinic.", styles["Normal"]))

    def page_number(canvas, doc):
        canvas.setFont("Helvetica", 9)
        canvas.setFillColor(navy)
        canvas.drawRightString(letter[0] - doc.rightMargin, 24, f"Page {doc.page}")

    document.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return output.getvalue()
