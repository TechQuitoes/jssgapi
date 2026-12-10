"""PDF Receipt Generation Service using ReportLab.

Generates professional, publication-quality A4 PDF receipts for:
1. Annual Group Membership / Federation Fees (FEE)
2. Voluntary Contributions / Donations / Sahayog (DONATION)
3. Advertisement Subscriptions (ADVERTISEMENT)
"""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from reportlab.lib.colors import HexColor, white
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

try:
    _IST = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST = timezone(timedelta(hours=5, minutes=30))


def _format_ist_datetime(dt: datetime | None) -> str:
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(_IST).strftime("%d-%b-%Y, %I:%M %p")


def _number_to_words_indian(num: int) -> str:
    """Convert an integer to Indian numbering format words (Lakh, Crore, Thousand)."""
    if num == 0:
        return "Zero"

    units = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
        "Seventeen", "Eighteen", "Nineteen",
    ]
    tens = [
        "", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety",
    ]

    def _two_digits(n: int) -> str:
        if n < 20:
            return units[n]
        rem = n % 10
        return tens[n // 10] + (" " + units[rem] if rem > 0 else "")

    def _three_digits(n: int) -> str:
        hundred = n // 100
        rest = n % 100
        res = ""
        if hundred > 0:
            res += units[hundred] + " Hundred"
            if rest > 0:
                res += " and "
        if rest > 0:
            res += _two_digits(rest)
        return res

    parts = []
    crore = num // 10000000
    num %= 10000000

    lakh = num // 100000
    num %= 100000

    thousand = num // 1000
    num %= 1000

    hundreds = num

    if crore > 0:
        parts.append(_three_digits(crore) + " Crore")
    if lakh > 0:
        parts.append(_two_digits(lakh) + " Lakh")
    if thousand > 0:
        parts.append(_two_digits(thousand) + " Thousand")
    if hundreds > 0:
        parts.append(_three_digits(hundreds))

    return " ".join(parts).strip()


def format_amount_in_words(amount: Decimal | float | int) -> str:
    """Return amount formatted as 'Rupees [Words] Only'."""
    val = Decimal(str(amount))
    rupees = int(val)
    paise = int(round((val - rupees) * 100))

    words = _number_to_words_indian(rupees) + " Rupees"
    if paise > 0:
        words += f" and {_number_to_words_indian(paise)} Paise"
    return words + " Only"


class PDFReceiptGenerator:
    """Generates PDF receipts for payments."""

    @classmethod
    def generate_receipt_pdf(
        cls,
        *,
        receipt_type: str,  # "FEE" or "DONATION"
        receipt_number: str,
        financial_year: str,
        amount: Decimal | float,
        currency: str = "INR",
        paid_at: datetime | None = None,
        payer_name: str | None = None,
        payer_phone: str | None = None,
        group_name: str | None = None,
        purpose: str | None = None,
        payment_method: str | None = None,
        order_id: str | None = None,
        transaction_id: str | None = None,
        member_count: int | None = None,
        rate_per_member: float | None = None,
        notes: str | None = None,
    ) -> bytes:
        """Create and return receipt PDF as raw bytes."""
        buffer = io.BytesIO()

        # Page setup: A4 with 14mm margins
        doc = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=14 * mm,
            rightMargin=14 * mm,
            topMargin=14 * mm,
            bottomMargin=14 * mm,
        )

        content_width = A4[0] - 28 * mm
        styles = getSampleStyleSheet()
        rtype = receipt_type.upper()

        from xml.sax.saxutils import escape as _xml_escape

        def _esc(val: Any, default: str = "") -> str:
            text = str(val).strip() if val is not None else ""
            return _xml_escape(text or default)

        # Custom Palette & Type Configuration (strictly isolated per receipt_type)
        if rtype == "DONATION":
            primary = HexColor("#7C2D12")       # Warm Maroon/Amber-Rust
            primary_dark = HexColor("#431407")
            accent_bg = HexColor("#FEF3C7")      # Warm Amber Light
            title_text = "VOLUNTARY CONTRIBUTION RECEIPT"
            sub_title = "Charitable & Community Service Sahayog"
            sec_header = "DONOR DETAILS"
            ack_msg = (
                "Thank you for your generous voluntary contribution. "
                "Your support strengthens community welfare and charitable initiatives."
            )
        elif rtype == "ADVERTISEMENT":
            primary = HexColor("#0F766E")       # Deep Teal
            primary_dark = HexColor("#134E4A")
            accent_bg = HexColor("#F0FDFA")      # Soft Teal Tint
            title_text = "ADVERTISEMENT RECEIPT"
            sub_title = "Promotional & Campaign Subscription"
            sec_header = "ADVERTISER DETAILS"
            ack_msg = (
                "Thank you for your advertisement subscription payment with "
                "Jain Social Groups Int. Federation."
            )
        else:
            primary = HexColor("#1E3A8A")       # Deep Royal Navy
            primary_dark = HexColor("#172554")
            accent_bg = HexColor("#EFF6FF")      # Cool Blue Light
            title_text = "ANNUAL GROUP FEE RECEIPT"
            sub_title = "Central Federation Group Affiliation Fee"
            sec_header = "GROUP DETAILS"
            ack_msg = (
                "Thank you for the timely payment of the Annual Federation Membership Fee. "
                "This official receipt confirms payment for the specified financial year."
            )

        gray_border = HexColor("#CBD5E1")
        gray_text = HexColor("#475569")
        dark_text = HexColor("#0F172A")
        green_badge = HexColor("#15803D")

        # Typography Styles
        title_style = ParagraphStyle(
            "TitleStyle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=15,
            leading=19,
            alignment=TA_CENTER,
            textColor=primary,
        )
        sub_title_style = ParagraphStyle(
            "SubTitleStyle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12,
            alignment=TA_CENTER,
            textColor=gray_text,
        )
        org_title_style = ParagraphStyle(
            "OrgTitle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=18,
            leading=22,
            alignment=TA_CENTER,
            textColor=primary_dark,
        )
        org_tagline_style = ParagraphStyle(
            "OrgTagline",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            alignment=TA_CENTER,
            textColor=HexColor("#D97706"),
        )
        badge_style = ParagraphStyle(
            "BadgeStyle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=10,
            leading=12,
            alignment=TA_CENTER,
            textColor=white,
        )
        label_style = ParagraphStyle(
            "LabelStyle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=gray_text,
        )
        val_style = ParagraphStyle(
            "ValStyle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12,
            textColor=dark_text,
        )
        val_bold_style = ParagraphStyle(
            "ValBoldStyle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9.5,
            leading=12,
            textColor=dark_text,
        )
        table_header_style = ParagraphStyle(
            "TableHeaderStyle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=white,
            alignment=TA_LEFT,
        )
        table_cell_style = ParagraphStyle(
            "TableCellStyle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=8.5,
            leading=11,
            textColor=dark_text,
        )
        table_cell_bold = ParagraphStyle(
            "TableCellBold",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=dark_text,
        )
        table_cell_right = ParagraphStyle(
            "TableCellRight",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=8.5,
            leading=11,
            textColor=dark_text,
            alignment=TA_RIGHT,
        )
        table_cell_right_bold = ParagraphStyle(
            "TableCellRightBold",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9.5,
            leading=12,
            textColor=dark_text,
            alignment=TA_RIGHT,
        )

        elements: list[Any] = []

        # ── 1. Header Banner ────────────────────────────────────────────────
        header_table_data = [
            [
                Paragraph("JAIN SOCIAL GROUPS INT. FEDERATION", org_title_style),
            ],
            [
                Paragraph("BANDHUTVA SE SEVA  •  SERVICE THROUGH BROTHERHOOD", org_tagline_style),
            ],
            [
                Paragraph("Regd. Office: Federation House  |  www.jainsocialgroups.org", sub_title_style),
            ],
        ]
        header_table = Table(header_table_data, colWidths=[content_width])
        header_table.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                    ("TOPPADDING", (0, 0), (-1, -1), 1),
                ]
            )
        )
        elements.append(header_table)
        elements.append(Spacer(1, 4 * mm))
        elements.append(HRFlowable(width="100%", thickness=1.5, color=primary, spaceAfter=4 * mm))

        # ── 2. Receipt Title Box ────────────────────────────────────────────
        title_box_data = [
            [
                Paragraph(title_text, title_style),
                Paragraph("STATUS: PAID", badge_style),
            ],
            [
                Paragraph(sub_title, sub_title_style),
                Paragraph(f"FY: {_esc(financial_year)}", label_style),
            ],
        ]
        title_box = Table(title_box_data, colWidths=[content_width * 0.75, content_width * 0.25])
        title_box.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), accent_bg),
                    ("BACKGROUND", (1, 0), (1, 0), green_badge),
                    ("ALIGN", (1, 0), (1, 0), "CENTER"),
                    ("ALIGN", (1, 1), (1, 1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("BOX", (0, 0), (-1, -1), 1, gray_border),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        elements.append(title_box)
        elements.append(Spacer(1, 4 * mm))

        # ── 3. Essential Meta Grid: Receipt No, Date, Transaction ID, Mode ──
        formatted_date = _format_ist_datetime(paid_at)
        tx_ref = _esc(transaction_id or order_id, "N/A")
        meta_data = [
            [
                Paragraph("Receipt Number", label_style),
                Paragraph(_esc(receipt_number), val_bold_style),
                Paragraph("Payment Date", label_style),
                Paragraph(formatted_date, val_style),
            ],
            [
                Paragraph("Transaction ID", label_style),
                Paragraph(tx_ref, val_style),
                Paragraph("Payment Mode", label_style),
                Paragraph(_esc(payment_method, "ONLINE"), val_style),
            ],
        ]
        col_w = [content_width * 0.20, content_width * 0.30, content_width * 0.20, content_width * 0.30]
        meta_table = Table(meta_data, colWidths=col_w)
        meta_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.5, gray_border),
                    ("INNERGRID", (0, 0), (-1, -1), 0.5, HexColor("#E2E8F0")),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("BACKGROUND", (0, 0), (0, -1), HexColor("#F8FAFC")),
                    ("BACKGROUND", (2, 0), (2, -1), HexColor("#F8FAFC")),
                ]
            )
        )
        elements.append(meta_table)
        elements.append(Spacer(1, 4 * mm))

        # ── 4. Entity Details (Strictly Relevant Per Receipt Type) ──────────
        elements.append(
            Paragraph(
                f"<b>{sec_header}</b>",
                ParagraphStyle("SecH", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9.5, textColor=primary),
            )
        )
        elements.append(Spacer(1, 1.5 * mm))

        if rtype == "DONATION":
            entity_data = [
                [
                    Paragraph("Donor Name", label_style),
                    Paragraph(_esc(payer_name, "Valued Contributor"), val_bold_style),
                    Paragraph("Contact Phone", label_style),
                    Paragraph(_esc(payer_phone, "N/A"), val_style),
                ],
                [
                    Paragraph("Purpose", label_style),
                    Paragraph(_esc(purpose, "General Contribution"), val_style),
                    Paragraph("Group" if group_name else "Category", label_style),
                    Paragraph(_esc(group_name, "Voluntary Sahayog"), val_style),
                ],
            ]
        elif rtype == "ADVERTISEMENT":
            entity_data = [
                [
                    Paragraph("Advertiser Name", label_style),
                    Paragraph(_esc(payer_name, "Advertiser"), val_bold_style),
                    Paragraph("Contact Phone", label_style),
                    Paragraph(_esc(payer_phone, "N/A"), val_style),
                ],
                [
                    Paragraph("Campaign / Title", label_style),
                    Paragraph(_esc(purpose, "Advertisement Subscription"), val_style),
                    Paragraph("Group" if group_name else "Category", label_style),
                    Paragraph(_esc(group_name, "Advertisement"), val_style),
                ],
            ]
        else:
            entity_data = [
                [
                    Paragraph("Group Name", label_style),
                    Paragraph(_esc(group_name, "Social Group"), val_bold_style),
                    Paragraph("Paid By", label_style),
                    Paragraph(_esc(payer_name, "Authorized Representative"), val_style),
                ],
                [
                    Paragraph("Contact Phone", label_style),
                    Paragraph(_esc(payer_phone, "N/A"), val_style),
                    Paragraph("Financial Year", label_style),
                    Paragraph(_esc(financial_year), val_style),
                ],
            ]

        entity_table = Table(entity_data, colWidths=col_w)
        entity_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.5, gray_border),
                    ("INNERGRID", (0, 0), (-1, -1), 0.5, HexColor("#E2E8F0")),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("BACKGROUND", (0, 0), (0, -1), HexColor("#F8FAFC")),
                    ("BACKGROUND", (2, 0), (2, -1), HexColor("#F8FAFC")),
                ]
            )
        )
        elements.append(entity_table)
        elements.append(Spacer(1, 5 * mm))

        # ── 5. Payment Breakdown Table ──────────────────────────────────────
        elements.append(
            Paragraph(
                "<b>PAYMENT BREAKDOWN</b>",
                ParagraphStyle("BreakdownH", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9.5, textColor=primary),
            )
        )
        elements.append(Spacer(1, 1.5 * mm))

        amt_decimal = Decimal(str(amount))
        amt_formatted = f"₹ {amt_decimal:,.2f}"

        if rtype == "FEE":
            rate_val = rate_per_member or 100.0
            members_val = member_count or (int(amt_decimal / Decimal(str(rate_val))) if rate_val else 0)
            items_table_data = [
                [
                    Paragraph("Description", table_header_style),
                    Paragraph("Rate / Member", table_header_style),
                    Paragraph("Members", table_header_style),
                    Paragraph("Amount (INR)", table_header_style),
                ],
                [
                    Paragraph(
                        f"Annual Central Federation Fee (FY {_esc(financial_year)})<br/>"
                        f"<font size=7.5 color='#64748B'>{_esc(group_name, 'Social Group')}</font>",
                        table_cell_style,
                    ),
                    Paragraph(f"₹ {rate_val:,.2f}", table_cell_right),
                    Paragraph(str(members_val), table_cell_right),
                    Paragraph(amt_formatted, table_cell_right_bold),
                ],
                [
                    Paragraph("<b>TOTAL RECEIVED AMOUNT</b>", table_cell_bold),
                    "",
                    "",
                    Paragraph(f"<b>{amt_formatted}</b>", table_cell_right_bold),
                ],
            ]
            item_cols = [content_width * 0.45, content_width * 0.18, content_width * 0.15, content_width * 0.22]
        elif rtype == "ADVERTISEMENT":
            items_table_data = [
                [
                    Paragraph("Description", table_header_style),
                    Paragraph("Amount (INR)", table_header_style),
                ],
                [
                    Paragraph(_esc(purpose, "Advertisement Subscription"), table_cell_style),
                    Paragraph(amt_formatted, table_cell_right_bold),
                ],
                [
                    Paragraph("<b>TOTAL RECEIVED AMOUNT</b>", table_cell_bold),
                    Paragraph(f"<b>{amt_formatted}</b>", table_cell_right_bold),
                ],
            ]
            item_cols = [content_width * 0.75, content_width * 0.25]
        else:
            items_table_data = [
                [
                    Paragraph("Description / Purpose", table_header_style),
                    Paragraph("Amount (INR)", table_header_style),
                ],
                [
                    Paragraph(f"Voluntary Contribution — {_esc(purpose, 'General Contribution')}", table_cell_style),
                    Paragraph(amt_formatted, table_cell_right_bold),
                ],
                [
                    Paragraph("<b>TOTAL RECEIVED AMOUNT</b>", table_cell_bold),
                    Paragraph(f"<b>{amt_formatted}</b>", table_cell_right_bold),
                ],
            ]
            item_cols = [content_width * 0.75, content_width * 0.25]

        items_table = Table(items_table_data, colWidths=item_cols)
        items_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), primary),
                    ("BOX", (0, 0), (-1, -1), 0.5, gray_border),
                    ("INNERGRID", (0, 0), (-1, -1), 0.5, HexColor("#E2E8F0")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("BACKGROUND", (0, -1), (-1, -1), HexColor("#F1F5F9")),
                    ("SPAN", (0, -1), (-2, -1)),  # Merge labels in total row
                ]
            )
        )
        elements.append(items_table)
        elements.append(Spacer(1, 3 * mm))

        # ── 6. Amount in Words Box ──────────────────────────────────────────
        words_text = format_amount_in_words(amt_decimal)
        words_box_data = [
            [
                Paragraph("<b>Amount in Words:</b>", label_style),
                Paragraph(f"<b>{words_text}</b>", val_bold_style),
            ]
        ]
        words_table = Table(words_box_data, colWidths=[content_width * 0.25, content_width * 0.75])
        words_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), accent_bg),
                    ("BOX", (0, 0), (-1, -1), 0.5, gray_border),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        elements.append(words_table)
        elements.append(Spacer(1, 6 * mm))

        # ── 7. Acknowledgement & Digital Stamp ──────────────────────────────
        footer_box_data = [
            [
                Paragraph(
                    f"<b>Note:</b><br/>{ack_msg}",
                    ParagraphStyle("NoteP", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=11, textColor=gray_text),
                ),
                Paragraph(
                    "<b>JAIN SOCIAL GROUPS INT. FEDERATION</b><br/>"
                    "<font size=7 color='#15803D'>[ DIGITALLY VERIFIED RECEIPT ]</font><br/>"
                    "<font size=6 color='#64748B'>Central Accounts Division<br/>Generated via JSSG Platform</font>",
                    ParagraphStyle("SignP", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10, alignment=TA_CENTER, textColor=primary_dark),
                ),
            ]
        ]
        footer_table = Table(footer_box_data, colWidths=[content_width * 0.65, content_width * 0.35])
        footer_table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.5, gray_border),
                    ("BOX", (1, 0), (1, 0), 1, primary),
                    ("BACKGROUND", (1, 0), (1, 0), HexColor("#F8FAFC")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]
            )
        )
        elements.append(KeepTogether(footer_table))
        elements.append(Spacer(1, 4 * mm))

        # Bottom fineprint
        elements.append(
            Paragraph(
                "This is an electronically generated receipt and does not require a physical signature. "
                "Generated on: " + _format_ist_datetime(None),
                ParagraphStyle("Fineprint", parent=styles["Normal"], fontName="Helvetica-Oblique", fontSize=7, leading=9, alignment=TA_CENTER, textColor=HexColor("#94A3B8")),
            )
        )

        doc.build(elements)
        buffer.seek(0)
        return buffer.getvalue()
