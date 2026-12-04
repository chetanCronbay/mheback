"""Quotation PDF on quote/rental emails, plus the brochure/offer the customer opened.

Uses Django's in-memory mail backend (mail.outbox); no real email is sent. PDFs are
built uncompressed in these tests so their text can be checked.
Run: python manage.py test products.test_quotation_pdf
"""
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image as PILImage

from products import quotation_pdf
from products.models import DocumentDownload, Product, ProductImage, Quote, Rental
from products.quotation_pdf import inr
from products.test_locations import LocationTestBase
from users.models import Vendor

MEDIA_ROOT = tempfile.mkdtemp(prefix="mhe-test-media-")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", MEDIA_ROOT=MEDIA_ROOT)
@mock.patch("reportlab.rl_config.pageCompression", 0)
class QuotationPdfTests(LocationTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Vendor.objects.create(
            user=cls.vendor, brand="Greentech India", company_name="Greentech India Material Handling LLP",
            company_address="Poonamallee High Road, Chennai-600077", company_email="sales@greentech.example",
            company_phone="+91 73059 50932",
        )
        Product.objects.filter(id=cls.p_chennai.id).update(price=Decimal("60499.00"), hide_price=False, model="AE XPT 15 540")
        Product.objects.filter(id=cls.p_both.id).update(hide_price=True)

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        super().setUp()
        cache.clear()
        mail.outbox = []

    def _quote(self, product=None, **extra):
        data = {
            "product": (product or self.p_chennai).id, "message": "Need a price", "full_name": "Rakesh",
            "company_name": "Acme Material Handling LLP", "email": "buyer@example.com", "phone": "+91 73059 50939",
            "address": "Plot No A-61, MIDC, Pimpri, Pune 411018", "quantity": 2, "gst_number": "29ABCDE1234F1ZW",
        }
        data.update(extra)
        r = self.client.post("/api/quotes/", data, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return Quote.objects.get(id=r.data["id"])

    def _rental(self, **extra):
        start = date(2026, 11, 5)
        data = {
            "product": self.p_chennai.id, "start_date": start.isoformat(), "end_date": (start + timedelta(days=15)).isoformat(),
            "notes": "Company Name: Acme", "full_name": "Rakesh", "email": "buyer@example.com",
            "phone": "+911234567890", "address": "Chennai", "quantity": 3, "gst_number": "29ABCDE1234F1ZW",
        }
        data.update(extra)
        r = self.client.post("/api/rentals/", data, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return Rental.objects.get(id=r.data["id"])

    def _mail(self, subject_prefix):
        found = [m for m in mail.outbox if m.subject.startswith(subject_prefix)]
        self.assertEqual(len(found), 1, [m.subject for m in mail.outbox])
        return found[0]

    def _names(self, message):
        return [name for name, _, _ in message.attachments]

    def _pdf(self, message):
        return next(content for name, content, mimetype in message.attachments if mimetype == "application/pdf")

    def _stored_name(self, kind):
        """The attachment name: the file's name in storage (storage may add a suffix)."""
        return Path(getattr(Product.objects.get(id=self.p_chennai.id), kind).name).name

    def _add_documents(self, product):
        product.brochure = SimpleUploadedFile("forklift-brochure.pdf", b"%PDF-1.4 brochure", content_type="application/pdf")
        product.offer = SimpleUploadedFile("diwali-offer.pdf", b"%PDF-1.4 offer", content_type="application/pdf")
        product.save(update_fields=["brochure", "offer"])

    # --- The PDF ---

    def test_indian_number_format(self):
        self.assertEqual(inr(Decimal("2076208.82")), "20,76,208.82")
        self.assertEqual(inr(Decimal("1660000")), "16,60,000.00")
        self.assertEqual(inr(Decimal("60499")), "60,499.00")
        self.assertEqual(inr(Decimal("999.5")), "999.50")

    def test_quote_pdf_with_real_price(self):
        quote = self._quote()
        pdf = self._pdf(self._mail("Confirmation: Your Quote Request"))
        self.assertTrue(pdf.startswith(b"%PDF"))
        for text in (b"QUOTATION", b"Billing Address", b"Shipping Address", b"Acme Material Handling LLP",
                     b"Pimpri, Pune 411018", b"Mobile: +91 73059 50939", b"Greentech India E1 AE XPT 15 540",
                     b"60,499.00", b"1,20,998.00", b"21,779.64", b"1,42,777.64", b"GST \\(18%\\)",
                     b"Greentech India \\(Greentech India Material Handling LLP\\)", b"sales@greentech.example",
                     b"(Customer Requirements)", b"Need a price",
                     b"(Terms & Conditions)", b"jurisdiction of Chennai courts", b"www.mhebazar.in/terms-conditions",
                     quotation_pdf.quotation_number(quote).encode()):
            self.assertIn(text, pdf, text)
        self.assertEqual(quote.quantity, 2)
        self.assertEqual(quote.address, "Plot No A-61, MIDC, Pimpri, Pune 411018")

    def test_requirements_leave_out_the_address_the_quote_form_appends(self):
        self._quote(message="testing the pdf format\n\n---\nCompany Address: testing purpose")
        pdf = self._pdf(self._mail("Confirmation: Your Quote Request"))
        self.assertIn(b"(testing the pdf format)", pdf)
        self.assertNotIn(b"(---e)", pdf)

    def test_hidden_price_leaves_out_price_fields(self):
        self._quote(product=self.p_both)
        pdf = self._pdf(self._mail("Confirmation: Your Quote Request"))
        self.assertIn(b"Quantity", pdf)
        # The GST tax line (not the customer's "GSTIN:", which is always shown)
        for text in (b"Price", b"Sub-Total", b"GST (18%)", b"Total :"):
            self.assertNotIn(text, pdf, text)

    def test_rental_pdf(self):
        rental = self._rental(notes="Company Name: Acme\nNeed it with an operator")
        pdf = self._pdf(self._mail("Confirmation: Your Rental Request"))
        for text in (b"RENTAL QUOTATION", b"05 Nov 2026 to 20 Nov 2026 \\(15 days\\)", b"Rental Charges :",
                     b"As per Seller offer", b"(Customer Requirements)", b"Need it with an operator",
                     quotation_pdf.quotation_number(rental).encode()):
            self.assertIn(text, pdf, text)
        self.assertNotIn(b"60,499.00", pdf)
        self.assertEqual(rental.quantity, 3)

    def _add_image(self, product, size=(1200, 800), fmt="PNG", mode="RGBA"):
        buffer = BytesIO()
        PILImage.new(mode, size, (30, 120, 200, 128) if mode == "RGBA" else (30, 120, 200)).save(buffer, format=fmt)
        return ProductImage.objects.create(product=product, image=SimpleUploadedFile(
            f"forklift.{fmt.lower()}", buffer.getvalue(), content_type=f"image/{fmt.lower()}"))

    def test_product_image_beside_the_name(self):
        quote = self._quote()
        without = quotation_pdf.build_quotation_pdf(quote)
        self._add_image(self.p_chennai)  # transparent PNG, 1200x800
        self._add_image(self.p_chennai, fmt="JPEG", mode="RGB")  # a second image: only the first is used
        pdf = quotation_pdf.build_quotation_pdf(quote)
        self.assertEqual(pdf.count(b"/Subtype /Image"), without.count(b"/Subtype /Image") + 1)
        self.assertIn(b"/Width 240", pdf)  # a small copy, not the 1200px original
        self.assertIn(b"/Height 160", pdf)
        for text in (b"Greentech India E1 AE XPT 15 540", b"60,499.00", b"1,42,777.64", b"Need a price"):
            self.assertIn(text, pdf, text)  # the rest of the quotation is unchanged

    def test_unreadable_product_image_is_left_out(self):
        quote = self._quote()
        without = quotation_pdf.build_quotation_pdf(quote)
        ProductImage.objects.create(product=self.p_chennai, image="product_images/missing.jpg")
        with self.assertLogs("products.quotation_pdf", "WARNING"):
            pdf = quotation_pdf.build_quotation_pdf(quote)
        self.assertEqual(pdf.count(b"/Subtype /Image"), without.count(b"/Subtype /Image"))
        self.assertIn(b"Greentech India E1 AE XPT 15 540", pdf)

    def test_mhe_bazar_footer_on_every_page(self):
        one_page = quotation_pdf.build_quotation_pdf(self._quote())
        long_message = "\n".join(f"Requirement line {n}: lithium battery, AMC" for n in range(1, 31))  # max 2000 chars
        two_pages = quotation_pdf.build_quotation_pdf(self._quote(product=self.p_pune, message=long_message))
        footer = (b"One-Stop Solution for Material Handling Equipment", b"Sales Enquiries", b"Registered Office",
                  b"Branch Office", b"sumedh.ramteke@mhebazar.com")
        for text in footer:
            self.assertEqual(one_page.count(text), 1, text)
            self.assertEqual(two_pages.count(text), 2, text)  # repeated on page 2
        # MHE Bazar only: no parent company line, logo or its (Chennai) office
        for text in (b"part of Greentech", b"Corporate Office", b"Velappanchavadi"):
            self.assertNotIn(text, one_page, text)
        self.assertIn(b"Page 1", one_page)
        self.assertNotIn(b"Page 2", one_page)
        self.assertIn(b"Page 2", two_pages)
        self.assertIn(b"Requirement line 30:", two_pages)  # the message flows on, nothing is cut off

    # --- Who gets it ---

    def test_customer_vendor_and_admin_all_get_the_pdf(self):
        quote = self._quote(additional_emails=["mate@example.com"])
        filename = quotation_pdf.quotation_filename(quote)
        customer = self._mail("Confirmation: Your Quote Request")
        vendor = self._mail("Action Required: New Quote Request")
        admin = self._mail("ALERT: New Quote Request")
        self.assertEqual(customer.cc, ["mate@example.com"])
        self.assertEqual(vendor.to, ["sales@greentech.example"])
        for message in (customer, vendor, admin):
            self.assertEqual(self._names(message), [filename])
        self.assertIn(filename, customer.alternatives[0][0])  # "Please find attached your quotation (...)"
        self.assertIn(filename, admin.alternatives[0][0])  # "Attached to this email" note
        self.assertTrue(filename.startswith("MHE-Bazar-Quotation-MHE-Q-"))

        self._rental()
        for subject in ("Confirmation: Your Rental Request", "Action Required: New Rental Request", "ALERT: New Rental Request"):
            self.assertEqual(len(self._names(self._mail(subject))), 1)

    def test_customer_and_vendor_get_letters_with_details_only_in_the_pdf(self):
        self._quote()
        vendor = self._mail("Action Required: New Quote Request")
        html = vendor.alternatives[0][0]
        for text in ("Dear Greentech India Material Handling LLP Team,", "Greetings from MHE Bazar!",
                     "We are reaching out to explore a potential business opportunity with your organisation.",
                     "Please find the attached PDF containing our enquiry details and specific requirements.",
                     "Best possible pricing and quotation", "Best Regards,", "Team MHE Bazar",
                     "sales.1@mhebazar.com", "+91 73059 50939"):
            self.assertIn(text, html)
        self.assertEqual(vendor.reply_to, ["sales.1@mhebazar.com"])  # vendors' quotations reach the sales inbox
        for text in ("buyer@example.com", "Need a price"):  # the customer's details are in the PDF only
            self.assertNotIn(text, html)

        customer = self._mail("Confirmation: Your Quote Request")
        self.assertIn("Dear Rakesh,", customer.alternatives[0][0])
        self.assertNotIn("Plot No A-61", customer.alternatives[0][0])
        self.assertEqual(customer.reply_to, [])

    def test_generic_vendor_lead_has_no_quotation(self):
        quote = self._quote(message="[GENERIC VENDOR LEAD] call me")
        self.assertEqual(len(mail.outbox), 3)
        for message in mail.outbox:
            self.assertEqual(message.attachments, [])
        # No PDF, so the vendor letter carries the details itself
        vendor = self._mail("Action Required: New Quote Request")
        self.assertIn("Please find our enquiry details and specific requirements below", vendor.alternatives[0][0])
        self.assertIn("buyer@example.com", vendor.alternatives[0][0])
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(f"/api/quotes/{quote.id}/pdf/").status_code, 404)

    def test_email_still_sent_if_the_pdf_fails(self):
        with mock.patch("products.quotation_pdf.build_quotation_pdf", side_effect=RuntimeError("boom")):
            self._quote()
        customer = self._mail("Confirmation: Your Quote Request")
        self.assertEqual(customer.attachments, [])
        self.assertIn("Your enquiry details:", customer.alternatives[0][0])
        self.assertIn("Need a price", customer.alternatives[0][0])
        self.assertEqual(len(mail.outbox), 3)

    # --- Brochure / offer the customer opened ---

    def test_only_the_documents_the_customer_opened_are_attached(self):
        self._add_documents(self.p_chennai)
        quote = self._quote(viewed_documents=["offer", "something-else"])
        self.assertEqual(quote.viewed_documents, ["offer"])
        customer = self._mail("Confirmation: Your Quote Request")
        self.assertEqual(self._names(customer)[1:], [self._stored_name("offer")])
        self.assertIn("offer you viewed", customer.alternatives[0][0])
        # Vendor and admin get the quotation only
        self.assertEqual(len(self._mail("Action Required: New Quote Request").attachments), 1)

        # Someone who didn't open them gets the quotation only
        mail.outbox = []
        self._quote(email="other@example.com")
        self.assertEqual(len(self._mail("Confirmation: Your Quote Request").attachments), 1)

    def test_logged_downloads_count_for_logged_in_customers(self):
        self._add_documents(self.p_chennai)
        self.buyer.email = "buyer@example.com"
        self.buyer.save(update_fields=["email"])
        DocumentDownload.objects.create(user=self.buyer, vendor=self.vendor, product=self.p_chennai,
                                        document_type="brochure", file_name="forklift-brochure.pdf")
        self.client.force_authenticate(self.buyer)
        quote = self._quote()
        self.assertEqual(quote.viewed_documents, ["brochure"])
        self.assertEqual(self._names(self._mail("Confirmation: Your Quote Request"))[1:], [self._stored_name("brochure")])

        # Same customer by email, not logged in: the download still counts
        self.client.force_authenticate(None)
        mail.outbox = []
        rental = self._rental(viewed_documents=["offer"])
        self.assertEqual(rental.viewed_documents, ["brochure", "offer"])

    def test_large_documents_are_linked_instead(self):
        self._add_documents(self.p_chennai)
        with mock.patch("products.quotation_pdf.MAX_ATTACHMENT_BYTES", 5):
            self._quote(viewed_documents=["brochure"])
        customer = self._mail("Confirmation: Your Quote Request")
        self.assertEqual(len(customer.attachments), 1)
        self.assertIn("too large to attach", customer.alternatives[0][0])
        self.assertIn("https://api.mhebazar.in/media/", customer.alternatives[0][0])

    # --- Download ---

    def test_pdf_download_for_customer_vendor_and_admin_only(self):
        self.client.force_authenticate(self.buyer)
        quote = self._quote()
        url = f"/api/quotes/{quote.id}/pdf/"
        for user in (self.buyer, self.vendor, self.admin):
            self.client.force_authenticate(user)
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, user.username)
            self.assertEqual(r["Content-Type"], "application/pdf")
            self.assertIn(quotation_pdf.quotation_filename(quote), r["Content-Disposition"])
        for user in (self.other_vendor, None):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(url).status_code, 404)

        self.client.force_authenticate(self.admin)
        rental = self._rental()
        r = self.client.get(f"/api/rentals/{rental.id}/pdf/")
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "application/pdf"))
