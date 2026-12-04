"""Quotation PDF for quote and rental requests, attached to their emails.

Layout follows MHE Bazar's quotation sheet: logo and company header, "QUOTATION" with its
number and date, billing and shipping address, the product table with Sub-Total, Transportation,
GST (18%) and Total, the customer's requirements (their message), the seller's details, then
Terms & Conditions (points from the website's Terms & Conditions page, with a link to it).
Every box shares one grid (full width, same border, padding and heading bar). A footer on every
page shows MHE Bazar only: its logo, tagline and sales contact, its offices, the website and the
page number.
The customer and vendor emails are short letters, so this PDF carries the enquiry details.

- Product picture: the product's main image (its first, as on the website) beside its name,
  as a small JPEG copy so the PDF stays light; without a readable image only the name shows.
- Prices: only a product's real price is shown. When the price is hidden on the
  website (hide_price, or no price), the Price/Total columns and the totals are left out.
- Rentals: titled "RENTAL QUOTATION" with the rental period; rental charges depend on
  the period, so they are left to the seller's offer.
- Brochure/offer: `viewed_documents` lists the ones the customer opened for this
  product (tracked downloads plus what the website reports); only those are attached
  to the customer's confirmation email.
"""
import logging
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path
from typing import Iterable, List, Optional, Tuple
from xml.sax.saxutils import escape

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify
from PIL import Image as PILImage
from PIL import ImageOps
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, Image, PageTemplate, Paragraph, Spacer, Table,
                                TableStyle)

from .models import DocumentDownload, Product

logger = logging.getLogger(__name__)

WEBSITE_URL = "https://www.mhebazar.in"
MEDIA_HOST = "https://api.mhebazar.in"  # serves /media/ (brochure/offer links in emails)
COMPANY_NAME = "MHE BAZAR"
COMPANY_ADDRESS = ["E-228, Lower Basement, Lajpat Nagar-1,", "New Delhi, South Delhi-110024"]
THANK_YOU_LINE = "Thank you for your time to visit on MHEBazar.in for MHE Solutions Requirement"
GST_RATE = Decimal("0.18")
# Printed under "Terms & Conditions:", from the website's Terms & Conditions page (/terms-conditions)
TERMS: List[str] = [
    "Product details and availability are subject to change without prior notice.",
    "Product images and technical specifications are for reference only and may vary from brand to brand.",
    "No guarantees are made beyond those expressly stated in individual product agreements or contracts.",
    "These terms are governed by the laws of India. Any disputes shall be resolved under the jurisdiction of Chennai courts.",
]
TERMS_URL = f"{WEBSITE_URL}/terms-conditions"

DOCUMENT_TYPES = ("brochure", "offer")
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # larger brochures/offers are linked instead of attached

ASSETS = Path(__file__).resolve().parent / "assets"
LOGO_PATH = ASSETS / "mhe-logo.png"
PRODUCT_IMAGE_SIZE = 60  # points: the longest side of the product picture in the Product cell
PRODUCT_IMAGE_PIXELS = 240  # its copy in the PDF (4x the size, sharp when printed)

# Footer: MHE Bazar only (no parent company); its offices from the website's Contact page
TAGLINE = "One-Stop Solution for Material Handling Equipment"
OFFICES = [
    ("Registered Office", " ".join(COMPANY_ADDRESS), "+91 92890 94445", "sales.1@mhebazar.com"),
    ("Branch Office", "Plot No. A-61, Next to Spree Hotel, H Block, MIDC, Pimpri-Chinchwad, Pune-411018",
     "+91 73059 50939", "sumedh.ramteke@mhebazar.com"),
]

# Layout: one grid for every box (same width, border, padding and heading bar)
PAGE_MARGIN = 36
TOP_MARGIN = 30
CONTENT_WIDTH = A4[0] - 2 * PAGE_MARGIN
FOOTER_BOTTOM = 14  # the footer sits just above the colour strip at the page's bottom edge
GAP = 14  # between sections
CELL_PAD = 8
BORDER = 0.75

# Colours: dark text, a light heading fill, soft lines, and the logo's blue/green/yellow
INK = colors.HexColor("#1F2933")
MUTED = colors.HexColor("#5B6675")
RULE = colors.HexColor("#CDD4DC")
FILL = colors.HexColor("#F1F4F8")
BLUE = colors.HexColor("#0088F8")
GREEN = colors.HexColor("#58A030")
YELLOW = colors.HexColor("#F0B820")
LINK = "#0A6FC2"

_base = ParagraphStyle("base", fontName="Helvetica", fontSize=9, leading=13, textColor=INK)


def _style(name: str, **kwargs) -> ParagraphStyle:
    return ParagraphStyle(name, parent=_base, **kwargs)


STYLES = {
    "body": _base,
    "muted": _style("muted", fontSize=8.5, leading=12, textColor=MUTED),
    "company": _style("company", fontName="Helvetica-Bold", fontSize=18, leading=22, alignment=TA_RIGHT),
    "right_muted": _style("right_muted", fontSize=8.5, leading=12, textColor=MUTED, alignment=TA_RIGHT),
    "website": _style("website", fontName="Helvetica-Bold", fontSize=10, leading=15, alignment=TA_RIGHT),
    "title": _style("title", fontName="Helvetica-Bold", fontSize=20, leading=24),
    "thanks": _style("thanks", fontName="Helvetica-Oblique", fontSize=8.5, leading=12, textColor=MUTED),
    "meta_label": _style("meta_label", fontSize=8, leading=11, textColor=MUTED),
    "meta_value": _style("meta_value", fontName="Helvetica-Bold", fontSize=9, leading=11, alignment=TA_RIGHT),
    "th": _style("th", fontName="Helvetica-Bold", fontSize=8.5, leading=11),
    "th_center": _style("th_center", fontName="Helvetica-Bold", fontSize=8.5, leading=11, alignment=TA_CENTER),
    "th_right": _style("th_right", fontName="Helvetica-Bold", fontSize=8.5, leading=11, alignment=TA_RIGHT),
    "product": _style("product", fontSize=9.5, leading=13),
    "center": _style("center", alignment=TA_CENTER),
    "num": _style("num", alignment=TA_RIGHT),
    "total_label": _style("total_label", fontSize=8.5, leading=11, textColor=MUTED, alignment=TA_RIGHT),
    "total_value": _style("total_value", leading=11, alignment=TA_RIGHT),
    "grand_label": _style("grand_label", fontName="Helvetica-Bold", fontSize=9.5, leading=12, alignment=TA_RIGHT),
    "grand_value": _style("grand_value", fontName="Helvetica-Bold", fontSize=9.5, leading=12, alignment=TA_RIGHT),
    "seller": _style("seller", fontName="Helvetica-Bold", fontSize=9.5, leading=13),
    # Numbered terms: wrapped lines line up after the number
    "term": _style("term", fontSize=8.5, leading=12, leftIndent=14, bulletIndent=0, bulletFontSize=8.5),
    "term_link": _style("term_link", fontSize=8.5, leading=12, textColor=MUTED),
    "footer_lead": _style("footer_lead", fontName="Helvetica-Bold", fontSize=10.5, leading=14, alignment=TA_CENTER),
    "footer_tagline": _style("footer_tagline", fontName="Helvetica-Oblique", fontSize=7.5, leading=10, textColor=MUTED, alignment=TA_CENTER),
    "footer": _style("footer", fontSize=6.8, leading=9, textColor=MUTED),
    "footer_right": _style("footer_right", fontSize=6.8, leading=9, textColor=MUTED, alignment=TA_RIGHT),
    "footer_small": _style("footer_small", fontSize=7, leading=9, textColor=MUTED),
    "footer_small_right": _style("footer_small_right", fontSize=7, leading=9, textColor=MUTED, alignment=TA_RIGHT),
}


# --- Values ---

def inr(amount: Decimal) -> str:
    """Indian digit grouping with paise: 2076208.82 -> "20,76,208.82"."""
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, paise = f"{abs(amount):.2f}".split(".")
    if len(whole) > 3:
        head, groups = whole[:-3], []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(([head] if head else []) + groups + [whole[-3:]])
    return f"{'-' if amount < 0 else ''}{whole}.{paise}"


def visible_price(product: Product) -> Optional[Decimal]:
    """The product's price as the website shows it, or None when it's hidden (₹*******)."""
    if product.hide_price or not product.price or product.price <= 0:
        return None
    return Decimal(str(product.price))


def seller_of(product: Product):
    vendor_user = product.user
    return vendor_user.vendor.first() if vendor_user and hasattr(vendor_user, "vendor") else None


def product_title(product: Product) -> str:
    """The name shown on the website's product cards: brand, name and model."""
    vendor = seller_of(product)
    brand = (vendor.brand or "").strip() if vendor else ""
    name = product.name.strip()
    parts = [] if not brand or name.lower().startswith(brand.lower()) else [brand]
    parts.append(name)
    if product.model and product.model.strip().lower() not in name.lower():
        parts.append(product.model.strip())
    return " ".join(parts)


def product_url(product: Product) -> str:
    return f"{WEBSITE_URL}/product/{slugify(product.name)}-{product.id}"


def quotation_number(enquiry) -> str:
    return f"MHE-{'R' if is_rental(enquiry) else 'Q'}-{enquiry.id:05d}"


def quotation_filename(enquiry) -> str:
    return f"MHE-Bazar-{'Rental-' if is_rental(enquiry) else ''}Quotation-{quotation_number(enquiry)}.pdf"


def is_rental(enquiry) -> bool:
    return hasattr(enquiry, "start_date")


def is_generic_lead(enquiry) -> bool:
    """Offline enquiries logged against a vendor, not a real product request: no quotation."""
    text = (enquiry.notes if is_rental(enquiry) else enquiry.message) or ""
    return "[GENERIC VENDOR LEAD]" in text


# --- Brochure / offer the customer opened ---

def viewed_documents(product: Product, user=None, email: str = "", reported: Iterable[str] = ()) -> List[str]:
    """The product's brochure/offer this customer opened, in a fixed order.

    Logged-in opens are tracked server-side (DocumentDownload, matched by account or email);
    the website also reports what the visitor opened in this browser. Only documents the
    product still has count.
    """
    kinds = {kind for kind in reported or () if kind in DOCUMENT_TYPES}
    who = Q()
    if user is not None and getattr(user, "is_authenticated", False):
        who |= Q(user=user)
    if email:
        who |= Q(user__email__iexact=email)
    if who:
        kinds |= set(DocumentDownload.objects.filter(who, product=product).values_list("document_type", flat=True))
    return [kind for kind in DOCUMENT_TYPES if kind in kinds and getattr(product, kind)]


def document_attachments(enquiry) -> Tuple[List[tuple], List[str], List[dict]]:
    """(attachments, attached labels, links) for the brochure/offer the customer opened.

    Files up to 10 MB are attached as (filename, bytes, mimetype); bigger or unreadable
    ones come back as {"label", "url"} links for the email body.
    """
    attachments, labels, links = [], [], []
    for kind in enquiry.viewed_documents or []:
        field = getattr(enquiry.product, kind, None) if kind in DOCUMENT_TYPES else None
        if not field:
            continue
        label = kind.capitalize()
        name = Path(field.name).name
        try:
            if field.size <= MAX_ATTACHMENT_BYTES:
                with field.open("rb") as handle:
                    attachments.append((name, handle.read(), _mimetype(name)))
                labels.append(label)
                continue
        except (OSError, ValueError):
            pass
        links.append({"label": label, "url": field.url if field.url.startswith("http") else f"{MEDIA_HOST}{field.url}"})
    return attachments, labels, links


def _mimetype(filename: str) -> str:
    import mimetypes
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


# --- PDF ---

def _p(text: str, style: str = "body") -> Paragraph:
    return Paragraph(text, STYLES[style])


def _link(text: str, url: str, style: str = "body") -> Paragraph:
    return _p(f'<a href="{escape(url)}" color="{LINK}">{escape(text)}</a>', style)


def _customer(enquiry) -> dict:
    """Name, company, address, phone and requirements (their message) as the customer entered them."""
    from products.offline_enquiries import DEFAULT_MESSAGE
    from util.email_utils import EmailService  # parses the company/address older requests kept in the message

    details = EmailService._build_enquiry_context(enquiry, "rental" if is_rental(enquiry) else "quote")["full_details"]
    requirements = (details.get("Notes") if is_rental(enquiry) else details.get("Message")) or ""
    # Placeholders for "no message": the emails' defaults and the offline enquiry staff note
    if requirements in ("N/A", "No additional notes provided.", DEFAULT_MESSAGE):
        requirements = ""
    company = (getattr(enquiry, "company_name", None) or details.get("Company_Name") or "").strip()
    address = (enquiry.address or details.get("Company_Address") or "").strip()
    shipping = (details.get("Shipping_Address") or "").strip()
    return {
        "company": "" if company == "N/A" else company,
        "name": (enquiry.full_name or "").strip(),
        "address": "" if address.startswith("N/A") else address,
        # Empty = delivered to the billing address
        "shipping_address": "" if shipping in ("N/A", "Same as billing address") else shipping,
        "phone": (enquiry.phone or "").strip(),
        "gstin": (getattr(enquiry, "gst_number", "") or "").strip(),
        "requirements": requirements.strip(),
    }


def _product_image(product: Product) -> Optional[Image]:
    """The product's main picture (its first image, as on the website) for the Product cell, or None.

    Product images are stored up to 2560px, so a small JPEG copy is embedded. A missing or
    unreadable file leaves the picture out; the quotation itself still goes out.
    """
    picture = product.images.order_by("id").first()
    if not picture or not picture.image:
        return None
    try:
        with picture.image.open("rb") as handle, PILImage.open(handle) as source:
            thumb = ImageOps.exif_transpose(source)
            thumb.thumbnail((PRODUCT_IMAGE_PIXELS, PRODUCT_IMAGE_PIXELS), PILImage.Resampling.LANCZOS)
            if thumb.mode != "RGB":  # transparent PNG/WebP: on white, like the website's cards
                rgba = thumb.convert("RGBA")
                thumb = PILImage.new("RGB", rgba.size, "white")
                thumb.paste(rgba, mask=rgba.getchannel("A"))
            jpeg = BytesIO()
            thumb.save(jpeg, format="JPEG", quality=85, optimize=True)
            pixels = thumb.size
    except Exception:
        logger.warning("Quotation PDF: image of product %s could not be read (%s)", product.id, picture.image.name, exc_info=True)
        return None
    jpeg.seek(0)
    scale = PRODUCT_IMAGE_SIZE / max(pixels)
    return Image(jpeg, width=pixels[0] * scale, height=pixels[1] * scale)


def _with_image(picture: Image, name_cell: Paragraph, col_width: float) -> Table:
    """The Product cell: the picture, then the product's name beside it."""
    image_col = PRODUCT_IMAGE_SIZE + 10
    cell = Table([[picture, name_cell]], colWidths=[image_col, col_width - 2 * CELL_PAD - image_col])
    cell.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    return cell


def _address_block(customer: dict) -> Paragraph:
    lines = [f"<b>{escape(customer['company'] or customer['name'])}</b>"]
    lines += [escape(line.strip()) for line in customer["address"].splitlines() if line.strip()]
    if customer["phone"]:
        lines.append(f"Mobile: {escape(customer['phone'])}")
    if customer.get("gstin"):
        lines.append(f"GSTIN: <b>{escape(customer['gstin'])}</b>")
    return _p("<br/>".join(lines))


def _logo(path: Path, height: float):
    """A logo at the given height (its width follows the image), or an empty cell if the file is missing."""
    if not path.exists():
        return ""
    pixels_wide, pixels_high = ImageReader(str(path)).getSize()
    return Image(str(path), width=height * pixels_wide / pixels_high, height=height)


def _bare(table: Table, *commands) -> Table:
    """A layout-only table: no padding, cells centred vertically."""
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        *commands,
    ]))
    return table


def _panel(title: str, body: list, width: float) -> Table:
    """A titled box (addresses, requirements, seller, terms): the title on a light bar, then the body."""
    table = Table([[_p(escape(title), "th")]] + [[item] for item in body], colWidths=[width])
    table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), BORDER, RULE),
        ("BACKGROUND", (0, 0), (-1, 0), FILL),
        ("LINEBELOW", (0, 0), (-1, 0), BORDER, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), CELL_PAD), ("RIGHTPADDING", (0, 0), (-1, -1), CELL_PAD),
        ("TOPPADDING", (0, 0), (-1, 0), 5), ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 1), (-1, -1), 1.5),
        ("TOPPADDING", (0, 1), (-1, 1), 7), ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
    ]))
    return table


def _totals(totals: List[Tuple[str, str]], col_widths: List[float], grand: bool) -> Table:
    """The totals under the product table: values in line with its last column, and the block starting at one
    of its column lines (the nearest one that fits the labels). `grand`: the last row is the total."""
    last = len(totals) - 1
    styles = [("grand_label", "grand_value") if grand and row == last else ("total_label", "total_value")
              for row in range(len(totals))]
    needed = max(stringWidth(label, STYLES[label_style].fontName, STYLES[label_style].fontSize)
                 for (label, _), (label_style, _) in zip(totals, styles)) + 2 * CELL_PAD
    spans = [sum(col_widths[start:-1]) for start in range(len(col_widths) - 2, -1, -1)]  # narrowest first
    label_width = next((span for span in spans if span >= needed), spans[-1])
    rows = [[_p(escape(label), label_style), _p(escape(value), value_style)]
            for (label, value), (label_style, value_style) in zip(totals, styles)]
    table = Table(rows, colWidths=[label_width, col_widths[-1]], hAlign="RIGHT")
    style = [
        ("BOX", (0, 0), (-1, -1), BORDER, RULE),
        ("LINEBEFORE", (1, 0), (1, -1), 0.5, RULE),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, RULE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), CELL_PAD), ("RIGHTPADDING", (0, 0), (-1, -1), CELL_PAD),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
    ]
    if grand:
        style += [("BACKGROUND", (0, last), (-1, last), FILL), ("LINEABOVE", (0, last), (-1, last), 1, INK),
                  ("TOPPADDING", (0, last), (-1, last), 6), ("BOTTOMPADDING", (0, last), (-1, last), 6)]
    table.setStyle(TableStyle(style))
    return table


def _draw_stripe(canv, x: float, y: float, width: float, height: float) -> None:
    """A thin bar in the logo's colours: blue, green, yellow."""
    for start, end, color in ((0, 0.6, BLUE), (0.6, 0.85, GREEN), (0.85, 1, YELLOW)):
        canv.setFillColor(color)
        canv.rect(x + width * start, y, width * (end - start), height, stroke=0, fill=1)


class _Stripe(Flowable):
    def __init__(self, width: float, height: float = 2.5):
        super().__init__()
        self.width, self.height = width, height

    def draw(self):
        _draw_stripe(self.canv, 0, 0, self.width, self.height)


def _footer(reference: str, page: int) -> Table:
    """On every page: MHE Bazar's logo, tagline and sales contact, its offices, the website and page number."""
    width = CONTENT_WIDTH
    side = 150
    sales_email = getattr(settings, "SALES_EMAIL", "sales.1@mhebazar.com")
    sales_phone = getattr(settings, "SALES_PHONE", "+91 73059 50939")
    brand = _bare(
        Table([[_logo(LOGO_PATH, 34),
                [_p(escape(COMPANY_NAME), "footer_lead"), _p(escape(TAGLINE), "footer_tagline")],
                _p(f'<font color="#1F2933"><b>Sales Enquiries</b></font><br/>{escape(sales_email)}<br/>{escape(sales_phone)}',
                   "footer_right")]],
              colWidths=[side, width - 2 * side, side]),
    )
    offices = _bare(
        Table([[_p(f'<font color="#1F2933"><b>{escape(title)}</b></font><br/>{escape(address)}<br/>'
                   f"{escape(phone)}<br/>{escape(email)}", "footer")
                for title, address, phone, email in OFFICES]],
              colWidths=[width / len(OFFICES)] * len(OFFICES)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (1, 0), (-1, 0), 10), ("RIGHTPADDING", (0, 0), (-2, 0), 10),
        ("LINEAFTER", (0, 0), (-2, 0), 0.5, RULE),
    )
    bottom = _bare(
        Table([[_link("www.mhebazar.in", WEBSITE_URL, "footer_small"),
                _p(f"{escape(reference)} &nbsp;|&nbsp; Page {page}", "footer_small_right")]],
              colWidths=[width / 2] * 2),
    )
    return _bare(
        Table([[brand], [offices], [bottom]], colWidths=[width]),
        ("LINEABOVE", (0, 0), (-1, 0), BORDER, RULE),
        ("TOPPADDING", (0, 0), (-1, 0), 9), ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 7),
        ("LINEABOVE", (0, 2), (-1, 2), 0.5, RULE), ("TOPPADDING", (0, 2), (-1, 2), 5),
    )


def _on_page(reference: str):
    def draw(canv, doc):
        canv.saveState()
        footer = _footer(reference, canv.getPageNumber())
        footer.wrapOn(canv, CONTENT_WIDTH, A4[1])
        footer.drawOn(canv, PAGE_MARGIN, FOOTER_BOTTOM)
        _draw_stripe(canv, 0, 0, A4[0], 4)
        canv.restoreState()
    return draw


def build_quotation_pdf(enquiry) -> bytes:
    """The quotation PDF for a Quote or Rental."""
    rental = is_rental(enquiry)
    product = enquiry.product
    quantity = max(int(enquiry.quantity or 1), 1)
    price = None if rental else visible_price(product)
    customer = _customer(enquiry)
    reference = quotation_number(enquiry)
    width = CONTENT_WIDTH

    # Content stops above the footer, whose height is the same on every page
    _, footer_height = _footer(reference, 1).wrap(width, A4[1])
    buffer = BytesIO()
    doc = BaseDocTemplate(
        buffer, pagesize=A4, leftMargin=PAGE_MARGIN, rightMargin=PAGE_MARGIN, topMargin=TOP_MARGIN,
        bottomMargin=FOOTER_BOTTOM + footer_height + GAP,
        title=f"Quotation {reference}", author="MHE Bazar", subject=product.name,
    )
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0, id="content")
    doc.addPageTemplates([PageTemplate(id="page", frames=[frame], onPage=_on_page(reference))])
    story: list = []

    # Header: logo | company, address, website; then the colour strip
    company = [_p(COMPANY_NAME, "company"), *[_p(escape(line), "right_muted") for line in COMPANY_ADDRESS],
               _link("www.mhebazar.in", WEBSITE_URL, "website")]
    header = _bare(Table([[_logo(LOGO_PATH, 64), company]], colWidths=[width * 0.45, width * 0.55]))
    story += [header, Spacer(1, 10), _Stripe(width), Spacer(1, GAP)]

    # QUOTATION and the thank-you line | quotation number and date
    created = timezone.localtime(enquiry.created_at) if enquiry.created_at else timezone.localtime()
    meta = Table([[_p("Quotation No", "meta_label"), _p(reference, "meta_value")],
                  [_p("Date", "meta_label"), _p(created.strftime("%d %b %Y"), "meta_value")]],
                 colWidths=[72, 98], hAlign="RIGHT")
    meta.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), BORDER, RULE), ("INNERGRID", (0, 0), (-1, -1), 0.5, RULE),
        ("BACKGROUND", (0, 0), (0, -1), FILL), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), CELL_PAD), ("RIGHTPADDING", (0, 0), (-1, -1), CELL_PAD),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    title = [_p("RENTAL QUOTATION" if rental else "QUOTATION", "title"), Spacer(1, 3), _p(escape(THANK_YOU_LINE), "thanks")]
    story += [_bare(Table([[title, meta]], colWidths=[width - 180, 180]), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                    ("VALIGN", (0, 0), (-1, -1), "BOTTOM")),
              Spacer(1, GAP)]

    # Billing | Shipping address (the shipping one is the billing address unless the customer gave another)
    half = (width - GAP) / 2
    billing = _address_block(customer)
    shipping = (_address_block({**customer, "address": customer["shipping_address"]})
                if customer.get("shipping_address") else billing)
    story += [_bare(Table([[_panel("Billing Address", [billing], half), "",
                            _panel("Shipping Address", [shipping], half)]], colWidths=[half, GAP, half]),
                    ("VALIGN", (0, 0), (-1, -1), "TOP")),
              Spacer(1, GAP)]

    # Products, then the totals under the last column
    name_cell = _link(product_title(product), product_url(product), "product")
    qty_cell = _p(str(quantity), "center")
    if rental:
        days = (enquiry.end_date - enquiry.start_date).days
        period = f"{enquiry.start_date.strftime('%d %b %Y')} to {enquiry.end_date.strftime('%d %b %Y')} ({days} day{'s' if days != 1 else ''})"
        rows = [[_p("Product", "th"), _p("Quantity", "th_center"), _p("Rental Period", "th_center")],
                [name_cell, qty_cell, _p(period, "center")]]
        col_widths = [width * 0.52, width * 0.13, width * 0.35]
        totals = [("Rental Charges :", "As per Seller offer"), ("Transportation (Extra As per Seller offer) :", "-")]
    elif price is not None:
        line_total = price * quantity
        gst = (line_total * GST_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        rows = [[_p("Product", "th"), _p("Quantity", "th_center"), _p("Price", "th_right"), _p("Total", "th_right")],
                [name_cell, qty_cell, _p(inr(price), "num"), _p(inr(line_total), "num")]]
        col_widths = [width * 0.45, width * 0.13, width * 0.21, width * 0.21]  # Quantity + Price fit the totals' labels
        totals = [("Sub-Total :", inr(line_total)), ("Transportation (Extra As per Seller offer) :", "-"),
                  ("GST (18%) :", inr(gst)), ("Total :", inr(line_total + gst))]
    else:  # price hidden on the website: no price fields
        rows = [[_p("Product", "th"), _p("Quantity", "th_center")], [name_cell, qty_cell]]
        col_widths = [width * 0.80, width * 0.20]
        totals = []
    picture = _product_image(product)
    if picture is not None:
        rows[1][0] = _with_image(picture, name_cell, col_widths[0])

    products = Table(rows, colWidths=col_widths, repeatRows=1)
    products.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), BORDER, RULE), ("INNERGRID", (0, 0), (-1, -1), 0.5, RULE),
        ("LINEBELOW", (0, 0), (-1, 0), BORDER, RULE), ("BACKGROUND", (0, 0), (-1, 0), FILL),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), CELL_PAD), ("RIGHTPADDING", (0, 0), (-1, -1), CELL_PAD),
        ("TOPPADDING", (0, 0), (-1, 0), 5), ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 7), ("BOTTOMPADDING", (0, 1), (-1, -1), 7),
    ]))
    story.append(products)
    if totals:
        story.append(_totals(totals, col_widths, grand=not rental))

    # The customer's message: their specific requirements
    if customer["requirements"]:
        story += [Spacer(1, GAP), _panel("Customer Requirements", [
            _p(escape(customer["requirements"]).replace("\n", "<br/>"))], width)]

    # Seller details
    vendor = seller_of(product)
    if vendor:
        brand = (vendor.brand or vendor.company_name or "").strip()
        name = f"{brand} ({vendor.company_name.strip()})" if vendor.company_name and vendor.company_name.strip() != brand else brand
        seller = [_link(name, f"{WEBSITE_URL}/vendors/{slugify(brand)}", "seller")]
        if vendor.company_address and vendor.company_address.strip():
            seller.append(_p(escape(vendor.company_address.strip()).replace("\n", "<br/>"), "muted"))
        contact = " &nbsp;|&nbsp; ".join(escape(part.strip()) for part in (vendor.company_email, vendor.company_phone) if part and part.strip())
        if contact:
            seller.append(_p(contact, "muted"))
    else:
        seller = [_p(escape(product.user.get_full_name() or product.user.username) if product.user else "MHE Bazar", "seller")]
    story += [Spacer(1, GAP), _panel("MHE Bazar Registered Vendors / Sellers Details", seller, width)]

    # Terms & Conditions: numbered points, then a link to the full page
    terms = [Paragraph(escape(term), STYLES["term"], bulletText=f"{number}.") for number, term in enumerate(TERMS, 1)]
    terms.append(_p(f'Full Terms &amp; Conditions: <a href="{TERMS_URL}" color="{LINK}">www.mhebazar.in/terms-conditions</a>',
                    "term_link"))
    story += [Spacer(1, GAP), _panel("Terms & Conditions", terms, width)]

    doc.build(story)
    return buffer.getvalue()
