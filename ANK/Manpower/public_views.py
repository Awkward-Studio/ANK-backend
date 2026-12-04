import uuid
import logging
import base64
import binascii
import io
from datetime import date
from django.utils import timezone
from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from fpdf import FPDF
from .models import MoU, InvoiceWorkflow, ManpowerSettings
from utils.swagger import (
    document_api_view,
    doc_retrieve,
    doc_create,
)

logger = logging.getLogger(__name__)

DEFAULT_INVOICE_SIGNATORY_NAME = "Divya Jain"
DEFAULT_INVOICE_SIGNATORY_TITLE = "Manager People & Strategy"

SENSITIVE_PUBLIC_TEMPLATE_FIELDS = {
    "acceptance_snapshot",
    "id_number",
    "bank_account_name",
    "bank_name",
    "bank_account_number",
    "bank_branch",
    "bank_ifsc",
}


def mask_public_value(value, visible=4):
    value = str(value or "").strip()
    if not value:
        return None
    if len(value) <= visible:
        return "*" * len(value)
    return f"{'*' * (len(value) - visible)}{value[-visible:]}"


def safe_public_template_data(template_data):
    if isinstance(template_data, list):
        return [safe_public_template_data(item) for item in template_data]
    if not isinstance(template_data, dict):
        return template_data
    return {
        key: safe_public_template_data(value)
        for key, value in template_data.items()
        if key not in SENSITIVE_PUBLIC_TEMPLATE_FIELDS
    }


def get_invoice_approval_details(invoice):
    """Return the signature text and date authorized by actuals approval."""
    if invoice.adjustment.admin_approval_status != "approved":
        return "Pending Approval", None

    manpower_settings = ManpowerSettings.get_settings()
    signatory_name = (
        (manpower_settings.invoice_authorised_signatory_name or "").strip()
        or DEFAULT_INVOICE_SIGNATORY_NAME
    )
    signatory_title = (
        (manpower_settings.invoice_authorised_signatory_title or "").strip()
        or DEFAULT_INVOICE_SIGNATORY_TITLE
    )
    approval_text = f"Digitally Signed by {signatory_name}"
    if signatory_title:
        approval_text = f"{approval_text} - {signatory_title}"

    # Older invoices may not have passed through the separate finance approval
    # transition. Actuals approval is the signing authority, so use its update
    # timestamp when no invoice approval timestamp exists.
    approval_at = invoice.approved_at or invoice.adjustment.updated_at
    return approval_text, approval_at


def num2words_indian(number):
    """
    Convert a number to Indian system words (Lakhs, Crores)
    """
    units = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine']
    teens = ['Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
    tens = ['', 'Ten', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

    def format_hundreds(n):
        res = ""
        if n >= 100:
            res += units[n // 100] + " Hundred "
            n %= 100
        if n >= 10 and n <= 19:
            res += teens[n - 10]
        elif n >= 20 or n == 10:
            res += tens[n // 10] + " " + units[n % 10]
        else:
            res += units[n]
        return res.strip()

    if number == 0: return "Zero"

    number = int(number)
    parts = []

    if number >= 10000000:
        parts.append(format_hundreds(number // 10000000) + " Crore")
        number %= 10000000
    if number >= 100000:
        parts.append(format_hundreds(number // 100000) + " Lakh")
        number %= 100000
    if number >= 1000:
        parts.append(format_hundreds(number // 1000) + " Thousand")
        number %= 1000
    if number > 0:
        parts.append(format_hundreds(number))

    return " ".join(parts).strip() + " Only"


class INVOICE_PDF(FPDF):
    def header(self):
        self.set_font("helvetica", "B", 10)
        self.set_text_color(150)
        self.set_x(self.l_margin)
        self.cell(w=self.epw, h=10, txt="TAX INVOICE", align="R")
        self.ln(15)

    def footer(self):
        self.set_y(-15)
        self.set_font("helvetica", "I", 8)
        self.set_text_color(150)
        self.set_x(self.l_margin)
        self.cell(w=self.epw, h=10, txt=f"Page {self.page_no()}", align="C")


def generate_invoice_pdf(invoice):
    pdf = INVOICE_PDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(20, 20, 20)
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()
    pdf.set_text_color(0)
    epw = pdf.epw

    def wrapped_text(width, text, align="L", line_height=5):
        pdf.multi_cell(
            w=width, h=line_height, text=clean_text(text), align=align,
            new_x="LMARGIN", new_y="NEXT",
        )

    def columns(texts, widths, aligns, gap=0):
        """Advance below the tallest column, with each block kept on one page."""
        heights = [
            pdf.multi_cell(
                w=width, h=5, text=clean_text(text), align=align,
                dry_run=True, output="HEIGHT",
            )
            for text, width, align in zip(texts, widths, aligns)
        ]
        height = max(heights)
        if pdf.will_page_break(height):
            pdf.add_page()
            pdf.set_text_color(0)
        y = pdf.get_y()
        x = pdf.l_margin
        for text, width, align in zip(texts, widths, aligns):
            pdf.set_xy(x, y)
            wrapped_text(width, text, align)
            x += width + gap
        pdf.set_xy(pdf.l_margin, y + height)

    def table_row(texts, widths, aligns, min_height=8, fill=False):
        height = max(
            min_height,
            max(pdf.multi_cell(
                w=width, h=5, text=clean_text(text), align=align,
                dry_run=True, output="HEIGHT",
            ) for text, width, align in zip(texts, widths, aligns)) + 2,
        )
        if pdf.will_page_break(height):
            pdf.add_page()
            pdf.set_text_color(0)
        y = pdf.get_y()
        x = pdf.l_margin
        for text, width, align in zip(texts, widths, aligns):
            pdf.rect(x, y, width, height, style="DF" if fill else "D")
            pdf.set_xy(x, y + 1)
            wrapped_text(width, text, align)
            x += width
        pdf.set_xy(pdf.l_margin, y + height)

    f = invoice.freelancer
    adj = invoice.adjustment
    cost = invoice.adjustment.allocation.cost_sheet

    # 1. Parties Section
    pdf.set_font("helvetica", "B", 10)
    pan_number = getattr(f, "pan_number", "") or (f.id_number if f.id_type == "PAN" else "")
    aadhaar_number = getattr(f, "aadhaar_number", "") or (f.id_number if f.id_type == "AADHAR" else "")
    provider = (f"NAME: {f.name}\nADDRESS: {f.address or 'N/A'}\n"
                f"MOBILE: {f.contact_phone or 'N/A'}\nE-MAIL: {f.email or 'N/A'}\n"
                f"PAN.NO: {pan_number or 'N/A'}\nAADHAAR.NO: {aadhaar_number or 'N/A'}")
    receiver = ("ANK ENTERTAINMENT LLP\n802, Sun Paradise Business Plaza,\n"
                "Senapati Bapat Marg, Opp. Kamla Mills,\n"
                "Railway Colony, Lower Parel, Mumbai - 400013")
    columns([provider, receiver], [epw / 2 - 5] * 2, ["L", "R"], gap=10)
    pdf.ln(8)

    # 2. Metadata Section
    pdf.set_font("helvetica", "B", 9)
    columns(
        [f"INV.NO.: {invoice.invoice_number}", f"DATE: {invoice.created_at.strftime('%d-%m-%Y')}"],
        [epw * 0.65, epw * 0.35], ["L", "R"],
    )
    pdf.set_font("helvetica", "", 9)
    wrapped_text(epw, f"NAME OF DEPARTMENT: {invoice.event_department.department.name.upper()}")
    periods_str = ", ".join([f"{p['start']} to {p['end']}" for p in adj.engagement_periods]) if adj.engagement_periods else "N/A"
    wrapped_text(epw, f"PERIOD OF SERVICE (DATES): {periods_str}")
    wrapped_text(epw, f"NO. OF WORKING DAYS: {adj.total_engagement_days}")
    rate = adj.override_negotiated_rate if adj.override_negotiated_rate else cost.negotiated_rate
    wrapped_text(epw, f"Rs.{float(rate):,.2f}/- per day")
    pdf.ln(4)

    # 3. Main Service Table. Wrap descriptions without crossing numeric columns.
    pdf.set_font("helvetica", "B", 9)
    pdf.set_fill_color(245, 245, 245)
    table_row(["NATURE OF SERVICE", "DAYS", "RATE", "TOTAL"],
              [epw * 0.5, epw * 0.15, epw * 0.15, epw * 0.2],
              ["L", "C", "C", "R"], fill=True)
    pdf.set_font("helvetica", "", 9)
    fees_total = float(adj.total_engagement_days * rate)
    table_row([f"{invoice.event.name} @ {invoice.event.venue or 'Venue TBD'}",
               str(adj.total_engagement_days), f"{float(rate):,.2f}", f"{fees_total:,.2f}"],
              [epw * 0.5, epw * 0.15, epw * 0.15, epw * 0.2], ["L", "C", "C", "R"])
    pdf.set_font("helvetica", "B", 9)
    table_row(["SUB TOTAL", f"{fees_total:,.2f}"], [epw * 0.8, epw * 0.2], ["R", "R"])
    pdf.set_font("helvetica", "", 9)
    total_travel = float(cost.travel_costs) + float(adj.travel_adjustments)
    table_row(["TRAVELLING - Reimbursements & Adjustments (Supporting must)", f"{total_travel:,.2f}"],
              [epw * 0.8, epw * 0.2], ["L", "R"])
    table_row(["F & B - Meal Logistics & Per Diem (Supporting must)", f"{float(adj.actual_meal_allowance):,.2f}"],
              [epw * 0.8, epw * 0.2], ["L", "R"])
    if float(adj.other_adjustments) != 0:
        table_row(["MISCELLANEOUS / PENALTIES", f"{float(adj.other_adjustments):,.2f}"],
                  [epw * 0.8, epw * 0.2], ["L", "R"])
    pdf.set_font("helvetica", "B", 10)
    table_row(["GRAND TOTAL", f"{float(invoice.payable_amount):,.2f}"],
              [epw * 0.8, epw * 0.2], ["R", "R"], min_height=10)
    # Amount in words
    pdf.ln(2)
    pdf.set_font("helvetica", "B", 9)
    words = num2words_indian(invoice.payable_amount)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text(f"AMOUNT IN WORDS: {words}"), align="L")
    pdf.ln(10)

    # 4. Bank Details & Signature
    pdf.set_font("helvetica", "", 9)
    bank_text = (f"A/C. NAME: {f.bank_account_name or 'N/A'}\n"
                 f"NAME OF BANK: {f.bank_name or 'N/A'}\n"
                 f"A/C. NO.: {f.bank_account_number or 'N/A'}\n"
                 f"BRANCH: {f.bank_branch or 'N/A'}\n"
                 f"IFSC CODE: {f.bank_ifsc or 'N/A'}")
    freelancer_signature = (adj.freelancer_digital_signature or "").strip()
    if freelancer_signature:
        freelancer_signature_text = (
            "SIGNATURE OF FREELANCER\n"
            f"Digitally Signed by {freelancer_signature}\n"
            f"Date: {adj.freelancer_submitted_at.strftime('%d-%m-%Y') if adj.freelancer_submitted_at else 'N/A'}"
        )
    else:
        freelancer_signature_text = "SIGNATURE OF FREELANCER\n\nMANDATORY"
    columns([bank_text, freelancer_signature_text], [epw / 2 - 4] * 2, ["L", "R"], gap=8)
    pdf.ln(15)

    # 5. Approvals Footer. Keep the signature within its third of the page.
    approval_text, approval_at = get_invoice_approval_details(invoice)
    approval_details = approval_text
    if approval_at:
        approval_details += f"\nApproval Date: {approval_at.strftime('%d-%m-%Y %H:%M')}"
    pdf.set_font("helvetica", "", 8)
    approval_height = pdf.multi_cell(w=epw / 3, h=5, text=clean_text(approval_details),
                                    dry_run=True, output="HEIGHT")
    if pdf.will_page_break(6 + 8 + approval_height + 6 + 6):
        pdf.add_page()
        pdf.set_text_color(0)
    pdf.set_font("helvetica", "B", 8)
    pdf.set_x(pdf.l_margin)
    pdf.cell(w=epw/3, h=6, txt="Hired By", border="T", align="C")
    pdf.cell(w=epw/3, h=6, txt="Sanctioned By", border="T", align="C")
    pdf.cell(w=epw/3, h=6, txt="Approved By", border="T", align="C", ln=1)
    pdf.ln(8)
    pdf.set_font("helvetica", "", 8)
    columns(["", "", approval_details], [epw / 3] * 3, ["C"] * 3)

    pdf.ln(6)
    pdf.set_font("helvetica", "B", 8)
    pdf.cell(w=epw/2, h=6, txt="A/C. MANAGER", border="T", align="C")
    pdf.cell(w=epw/2, h=6, txt="SR.A/C MANAGER", border="T", align="C", ln=1)

    return bytes(pdf.output())



@api_view(["GET"])
@permission_classes([AllowAny])
def public_invoice_pdf_download(request, token):
    try:
        invoice = InvoiceWorkflow.objects.select_related(
            "freelancer", 
            "event", 
            "adjustment__allocation__cost_sheet"
        ).get(secure_token=token)
    except (InvoiceWorkflow.DoesNotExist, ValueError):
        return HttpResponse("Invalid or expired token", status=404)
    
    try:
        pdf_content = generate_invoice_pdf(invoice)
        filename = f"Invoice_{invoice.invoice_number}.pdf"
        response = HttpResponse(pdf_content, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    except Exception as e:
        logger.exception("Error generating invoice PDF")
        return HttpResponse(f"Error generating PDF: {str(e)}", status=500)


class MOU_PDF(FPDF):
    def header(self):
        self.set_font("helvetica", "B", 10)
        self.set_text_color(150)
        self.set_x(self.l_margin)
        self.cell(w=self.epw, h=10, txt="ANK ENTERTAINMENT LLP - CONFIDENTIAL", align="R")
        self.ln(10)

    def footer(self):
        self.set_y(-15)
        self.set_font("helvetica", "I", 8)
        self.set_text_color(150)
        self.set_x(self.l_margin)
        self.cell(w=self.epw, h=10, txt=f"Page {self.page_no()}", align="C")


def clean_text(text):
    if not text:
        return ""
    replacements = {
        "\u2013": "-", "\u2014": "--", "\u2018": "'", "\u2019": "'",
        "\u201c": '"', "\u201d": '"', "\u2022": "*", "\u2026": "...",
        "\u00a0": " ",
    }
    for unicode_char, replacement in replacements.items():
        text = text.replace(unicode_char, replacement)
    return str(text).encode("latin-1", "replace").decode("latin-1")


def generate_mou_pdf(mou):
    pdf = MOU_PDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(20, 20, 20)
    pdf.add_page()
    epw = pdf.epw
    
    snapshot = (mou.template_data or {}).get("acceptance_snapshot", {})

    # Accepted MoUs render the exact terms that were signed, not mutable profile data.
    start_date = date.fromisoformat(snapshot["start_date"]) if snapshot.get("start_date") else mou.allocation.start_date
    end_date = date.fromisoformat(snapshot["end_date"]) if snapshot.get("end_date") else mou.allocation.end_date
    if (not start_date or not end_date) and mou.allocation.requirement:
        req = mou.allocation.requirement
        start_date = start_date or getattr(req, 'start_date', None)
        end_date = end_date or getattr(req, 'end_date', None)
    
    date_range_str = "TBD"
    if start_date and end_date:
        date_range_str = f"{start_date.strftime('%d %b %Y')} to {end_date.strftime('%d %b %Y')}"
    
    duration = str(snapshot.get("days_planned") or mou.allocation.cost_sheet.days_planned)

    pdf.set_font("helvetica", "B", 16)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=10, txt=clean_text("MEMORANDUM OF UNDERSTANDING (MOU) & CONFIDENTIALITY AGREEMENT"), align="C")
    pdf.ln(5)
    
    pdf.set_font("helvetica", "B", 11)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text("Between ANK ENTERTAINMENT LLP (A New Knot) and The Freelancer / Consultant"), align="C")
    pdf.ln(10)
    
    pdf.set_font("helvetica", "", 10)
    date_str = mou.created_at.strftime("%d %B %Y")
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text(f"This Memorandum of Understanding (\"MOU\") is executed on this {date_str} (\"Effective Date\") by and between:"))
    pdf.ln(4)
    
    pdf.set_font("helvetica", "B", 10)
    pdf.set_x(pdf.l_margin)
    company_text = ("ANK ENTERTAINMENT LLP (A New Knot), a limited liability partnership registered under the LLP Act, "
                    "having its principal office at 802, Sun Paradise Plaza, Opp. Kamla Mills, Senapati Bapat Marg, Lower Parel, Mumbai - 400013, "
                    "and registered address at GA/1, Tarang Society, Mogal Lane, Mahim, Mumbai - 400016, (hereinafter referred to as the \"Company\"),")
    pdf.multi_cell(w=epw, h=6, txt=clean_text(company_text))
    pdf.ln(4)
    
    pdf.set_font("helvetica", "", 10)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text("AND"), align="C")
    pdf.ln(4)
    
    f = mou.allocation.freelancer
    pdf.set_font("helvetica", "B", 10)
    freelancer_name = snapshot.get("freelancer_name") or f.name
    f_info = (f"{freelancer_name},\n"
              f"S/o / D/o {snapshot.get('parent_name') or f.parent_name or '____________________'}\n"
              f"Residing at {snapshot.get('address') or f.address or '____________________'}\n"
              f"Bearing PAN / Aadhar No. {snapshot.get('id_number') or f.id_number or '____________________'} (hereinafter referred to as the \"Freelancer\").")
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text(f_info))
    pdf.ln(6)
    
    pdf.set_font("helvetica", "", 10)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=6, txt=clean_text("The Company and the Freelancer shall collectively be referred to as the \"Parties.\""))
    pdf.ln(8)
    
    sections = [
        ("1. Purpose, Scope & Applicability", f"1.1 This MOU outlines the understanding between the Company and the Freelancer for services to be rendered for the event '{snapshot.get('event_name') or mou.allocation.event_department.event.name}' during the period of {date_range_str} (Total Duration: {duration} days).\n1.2 Each confirmed event engagement shall be deemed an individual assignment under the framework of this MOU.\n1.3 This MOU establishes the professional expectations, confidentiality obligations, and conduct standards applicable to all assignments mutually decided and accepted during the period of engagement.\n1.4 The Company reserves the right to discontinue the engagement if the Freelancer fails to adhere to the terms of this MOU, breaches confidentiality, or conducts themselves in a manner inconsistent with the Company's values."),
        ("2. Payment Terms", "The Freelancer shall be compensated at a pre-agreed rate for each confirmed event. Payment shall be processed within 30 days of invoice submission post-event completion, subject to satisfactory performance. Travel Days will be compensated only if active work is assigned. Non-working travel days will not be billable."),
        ("3. Confidentiality & Non-Disclosure Agreement (NDA)", "3.1 The Freelancer acknowledges that they may have access to confidential information, including event concepts, client data, guest lists, creative plans, and budgets.\n3.2 The Freelancer agrees to maintain complete confidentiality, refrain from unauthorized recording or sharing of event content, and handle client property responsibly."),
        ("4. Professional Conduct During Events", "No unauthorized photography or videography. No sharing of event material on social media. Maintain strict confidentiality. Focus on assigned responsibilities. Maintain professional grooming and body language. Mobile phones must be on silent mode. Consumption of alcohol or tobacco in guest areas is strictly prohibited."),
        ("5. Ownership of Work", "All creative outputs, operational documentation, and intellectual materials produced during the engagement shall remain the exclusive property of ANK ENTERTAINMENT LLP."),
        ("6. General Terms", "Severability: If any clause is deemed invalid, the rest remain in effect.\nWaiver: Failure to enforce any clause is not a waiver of rights.\nJurisdiction: This MOU shall be governed by the laws of India, and the courts of Mumbai shall have exclusive jurisdiction.")
    ]
    
    for title, text in sections:
        pdf.set_font("helvetica", "B", 10)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(w=epw, h=6, txt=clean_text(title))
        pdf.set_font("helvetica", "", 10)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(w=epw, h=5, txt=clean_text(text))
        pdf.ln(4)
        
    pdf.ln(10)
    pdf.set_font("helvetica", "I", 10)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw, h=5, txt=clean_text("By signing this MOU, the Freelancer confirms having read, understood, and agreed to the terms herein, applicable only to the events and dates officially confirmed by ANK Entertainment LLP via digital communication."))
    pdf.ln(15)
    
    pdf.set_font("helvetica", "B", 10)
    y_before = pdf.get_y()
    
    # Left Column
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w=epw/2 - 5, h=5, txt=clean_text("For ANK ENTERTAINMENT LLP\nName: Divya Jain - Manager\nDesignation: Assistant Manager - HR\nSignature: [Digitally Signed]\nDate: " + mou.created_at.strftime("%d/%m/%Y")))
    
    # Right Column
    pdf.set_xy(pdf.l_margin + epw/2 + 5, y_before)
    if mou.freelancer_digital_signature:
        try:
            encoded_signature = mou.freelancer_digital_signature.split(",", 1)[1]
            signature_bytes = base64.b64decode(encoded_signature, validate=True)
            pdf.image(io.BytesIO(signature_bytes), x=pdf.l_margin + epw/2 + 18, y=y_before + 14, w=45, h=16)
        except (IndexError, ValueError, binascii.Error, OSError):
            logger.warning("Could not render stored signature for MoU %s", mou.pk)
    accepted_date = mou.accepted_at.strftime("%d/%m/%Y") if mou.accepted_at else "[Pending]"
    sig_text = "[Digitally Accepted]" if mou.accepted_at else "________________________"
    pdf.multi_cell(w=epw/2 - 5, h=5, txt=clean_text(f"For Freelancer / Consultant\nName: {freelancer_name}\nSignature: {sig_text}\nDate: {accepted_date}"))
    
    return bytes(pdf.output())


@api_view(["GET"])
@permission_classes([AllowAny])
def public_mou_pdf_download(request, token):
    try:
        mou = MoU.objects.select_related("allocation__freelancer", "allocation__event_department__event", "allocation__event_department__department", "allocation__cost_sheet", "allocation__requirement").get(secure_token=token)
    except (MoU.DoesNotExist, ValueError):
        return HttpResponse("Invalid or expired token", status=404)
    if mou.allocation.status == "released":
        return HttpResponse("This freelancer assignment has been released.", status=410)
    if mou.expires_at and mou.expires_at < timezone.now():
        return HttpResponse("MoU link has expired", status=410)
    expected_code = (mou.access_code or "").strip()
    provided_code = str(request.query_params.get("code") or "").strip()
    if expected_code and provided_code != expected_code:
        return HttpResponse("Access code required or invalid", status=403)
    try:
        pdf_content = generate_mou_pdf(mou)
        filename = f"MoU_{mou.allocation.freelancer.name.replace(' ', '_')}.pdf"
        response = HttpResponse(pdf_content, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    except Exception as e:
        logger.exception("Error generating download PDF")
        return HttpResponse(f"Error generating PDF: {str(e)}", status=500)


@document_api_view({
    "get": doc_retrieve(response=None, description="Fetch MoU details using secure token", tags=["Manpower: Public MoU"]),
    "post": doc_create(request=None, response=None, description="Accept or reject MoU using secure token", tags=["Manpower: Public MoU"])
})
@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def public_mou_interaction(request, token):
    try:
        mou = MoU.objects.select_related("allocation__freelancer", "allocation__event_department__event", "allocation__event_department__department", "allocation__cost_sheet", "allocation__requirement").get(secure_token=token)
    except (MoU.DoesNotExist, ValueError):
        return Response({"error": "Invalid or expired token"}, status=status.HTTP_404_NOT_FOUND)
    if mou.allocation.status == "released":
        return Response(
            {"error": "This freelancer assignment has been released."},
            status=status.HTTP_410_GONE,
        )
    if mou.expires_at and mou.expires_at < timezone.now():
        return Response({"error": "MoU link has expired"}, status=status.HTTP_410_GONE)
    expected_code = (mou.access_code or "").strip()
    provided_code = str(request.query_params.get("code") or request.data.get("access_code", "")).strip()
    if expected_code and provided_code != expected_code:
        return Response({"error": "Access code required or invalid"}, status=status.HTTP_403_FORBIDDEN)
    if request.method == "GET":
        signed_snapshot = (
            (mou.template_data or {}).get("acceptance_snapshot", {})
            if mou.status == "accepted"
            else {}
        )
        # Fallback to requirement dates if allocation dates are missing
        start_date = mou.allocation.start_date
        end_date = mou.allocation.end_date
        freelancer = mou.allocation.freelancer
        
        if (not start_date or not end_date) and mou.allocation.requirement:
            req = mou.allocation.requirement
            if not start_date:
                start_date = getattr(req, 'start_date', None)
            if not end_date:
                end_date = getattr(req, 'end_date', None)

        data = {
            "id": mou.id, 
            "status": mou.status, 
            "template_data": safe_public_template_data(mou.template_data),
            "freelancer_name": signed_snapshot.get("freelancer_name") or mou.allocation.freelancer.name,
            "id_type": freelancer.id_type,
            "has_id_number": bool((freelancer.id_number or "").strip()),
            "masked_id_number": mask_public_value(freelancer.id_number),
            "banking_details": {
                "has_bank_account_name": bool((freelancer.bank_account_name or "").strip()),
                "has_bank_name": bool((freelancer.bank_name or "").strip()),
                "has_bank_account_number": bool((freelancer.bank_account_number or "").strip()),
                "masked_bank_account_number": mask_public_value(freelancer.bank_account_number),
                "has_bank_branch": bool((freelancer.bank_branch or "").strip()),
                "has_bank_ifsc": bool((freelancer.bank_ifsc or "").strip()),
                "masked_bank_ifsc": mask_public_value(freelancer.bank_ifsc),
            },
            "requirement_name": mou.allocation.requirement.name if mou.allocation.requirement else None,
            "skill_category": mou.allocation.freelancer.skill_category,
            "event_name": signed_snapshot.get("event_name") or mou.allocation.event_department.event.name,
            "department_name": mou.allocation.event_department.department.name,
            "start_date": signed_snapshot.get("start_date") or start_date,
            "end_date": signed_snapshot.get("end_date") or end_date,
            "cost_sheet": {
                "days_planned": signed_snapshot.get("days_planned") or mou.allocation.cost_sheet.days_planned,
                "negotiated_rate": signed_snapshot.get("negotiated_rate") or mou.allocation.cost_sheet.negotiated_rate,
                "total_estimated_cost": signed_snapshot.get("total_estimated_cost") or mou.allocation.cost_sheet.total_estimated_cost,
                "daily_allowance": signed_snapshot.get("daily_allowance") or (
                    mou.allocation.total_meal_allowance / mou.allocation.cost_sheet.days_planned
                    if mou.allocation.cost_sheet.days_planned
                    else 0
                ),
            },
            "expires_at": mou.expires_at, 
            "requires_access_code": bool(expected_code),
            "signed_pdf_url": f"/api/manpower/public/mou/{token}/pdf/" if mou.status == "accepted" else None,
            # The freelancer must be able to read the complete agreement before
            # accepting it. The PDF renderer already shows a pending signature
            # and date until the MoU is accepted.
            "download_url": f"/api/manpower/public/mou/{token}/pdf/",
        }
        return Response(data)
    elif request.method == "POST":
        if mou.status in ["accepted", "rejected"]:
            return Response({"error": "MoU has already been responded to"}, status=status.HTTP_400_BAD_REQUEST)
        action = request.data.get("action")
        if action not in ["accept", "reject"]:
            return Response({"error": "Invalid action. Use 'accept' or 'reject'"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            freelancer = mou.allocation.freelancer
            if action == "accept":
                id_type = request.data.get("id_type")
                id_number = str(request.data.get("id_number") or "").strip()
                digital_signature = str(request.data.get("digital_signature") or "").strip()
                if id_type not in ["PAN", "AADHAR"]:
                    return Response({"error": "Valid ID type is required"}, status=status.HTTP_400_BAD_REQUEST)
                if not id_number:
                    return Response({"error": "ID number is required"}, status=status.HTTP_400_BAD_REQUEST)
                if not digital_signature.startswith("data:image/png;base64,"):
                    return Response({"error": "A valid drawn signature is required"}, status=status.HTTP_400_BAD_REQUEST)
                try:
                    decoded_signature = base64.b64decode(digital_signature.split(",", 1)[1], validate=True)
                except (IndexError, ValueError, binascii.Error):
                    return Response({"error": "A valid drawn signature is required"}, status=status.HTTP_400_BAD_REQUEST)
                if (
                    not decoded_signature.startswith(b"\x89PNG\r\n\x1a\n")
                    or len(decoded_signature) > 1024 * 1024
                ):
                    return Response({"error": "Signature image must be 1 MB or smaller"}, status=status.HTTP_400_BAD_REQUEST)
                update_fields = []
                freelancer.id_type = id_type
                update_fields.append("id_type")
                freelancer.id_number = id_number
                update_fields.append("id_number")
                if update_fields:
                    freelancer.save(update_fields=update_fields)

            if action == "accept":
                start_date = mou.allocation.start_date
                end_date = mou.allocation.end_date
                if (not start_date or not end_date) and mou.allocation.requirement:
                    start_date = start_date or mou.allocation.requirement.start_date
                    end_date = end_date or mou.allocation.requirement.end_date
                template_data = dict(mou.template_data or {})
                template_data["acceptance_snapshot"] = {
                    "freelancer_name": freelancer.name,
                    "parent_name": freelancer.parent_name,
                    "address": freelancer.address,
                    "id_type": id_type,
                    "id_number": id_number,
                    "event_name": mou.allocation.event_department.event.name,
                    "start_date": start_date.isoformat() if start_date else None,
                    "end_date": end_date.isoformat() if end_date else None,
                    "days_planned": str(mou.allocation.cost_sheet.days_planned),
                    "negotiated_rate": str(mou.allocation.cost_sheet.negotiated_rate),
                    "total_estimated_cost": str(mou.allocation.cost_sheet.total_estimated_cost),
                    "daily_allowance": str(
                        mou.allocation.total_meal_allowance / mou.allocation.cost_sheet.days_planned
                        if mou.allocation.cost_sheet.days_planned
                        else 0
                    ),
                }
                mou.status = "accepted"
                mou.accepted_at = timezone.now()
                mou.freelancer_digital_signature = digital_signature
                mou.template_data = template_data
                # Automatically confirm the allocation
                mou.allocation.status = "confirmed"
                mou.allocation.save()
            else:
                mou.status = "rejected"
            mou.save()
            return Response({"status": mou.status, "signed_pdf_url": f"/api/manpower/public/mou/{token}/pdf/" if mou.status == "accepted" else None})
        except Exception as e:
            logger.exception("Error processing MoU response")
            return Response({"error": f"Internal server error: {str(e)}"}, status=500)
