"""Quote/rental "additional emails": teammates copied on the customer's emails (any number, up to a safety ceiling).

Uses Django's in-memory mail backend (mail.outbox); no real email is sent.
Run: python manage.py test products.test_enquiry_emails
"""
from datetime import date, timedelta

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from products.models import Quote, Rental
from products.serializers import MAX_ADDITIONAL_EMAILS, clean_additional_emails
from products.test_locations import LocationTestBase
from util.email_utils import EmailService


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EnquiryTeamEmailTests(LocationTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        mail.outbox = []

    def _quote(self, **extra):
        data = {
            "product": self.p_chennai.id, "message": "Need a price", "full_name": "Buyer",
            "email": "Buyer@Example.com", "phone": "+911234567890", "company_name": "Acme",
            "gst_number": "29ABCDE1234F1ZW",
        }
        data.update(extra)
        return self.client.post("/api/quotes/", data, format="json")

    def test_new_request_needs_a_gstin(self):
        r = self._quote(gst_number="")
        self.assertEqual(r.status_code, 400)
        self.assertIn("gst_number", r.data)
        self.assertEqual(Quote.objects.count(), 0)

    def test_gstin_with_a_typo_is_rejected(self):
        r = self._quote(gst_number="29ABCDE1234F1ZX")
        self.assertEqual(r.status_code, 400)
        self.assertIn("typo", str(r.data["gst_number"]))

    def test_gstin_is_cleaned_up_and_shown_in_the_emails(self):
        r = self._quote(gst_number=" 29abcde 1234-f1zw ")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Quote.objects.get().gst_number, "29ABCDE1234F1ZW")
        bodies = [m.body + "".join(content for content, _ in getattr(m, "alternatives", [])) for m in mail.outbox]
        self.assertTrue(any("29ABCDE1234F1ZW" in body for body in bodies))

    def _customer_mails(self, prefix):
        return [m for m in mail.outbox if m.subject.startswith(prefix)]

    def test_quote_confirmation_copies_teammates_only(self):
        r = self._quote(additional_emails=["mate1@example.com", " Mate2@Example.com ", "buyer@example.com", "mate1@example.com"])
        self.assertEqual(r.status_code, 201, r.data)
        # trimmed, lower-cased, de-duplicated, and without the customer's own address
        self.assertEqual(r.data["additional_emails"], ["mate1@example.com", "mate2@example.com"])

        confirmation = self._customer_mails("Confirmation: Your Quote Request")
        self.assertEqual(len(confirmation), 1)
        self.assertEqual(confirmation[0].to, ["Buyer@Example.com"])
        self.assertEqual(confirmation[0].cc, ["mate1@example.com", "mate2@example.com"])
        for other in mail.outbox:
            if other is not confirmation[0]:
                self.assertEqual(other.cc, [])  # vendor and admin emails are unchanged

    def test_quote_status_update_copies_teammates(self):
        self._quote(additional_emails=["mate1@example.com"])
        quote = Quote.objects.latest("id")
        mail.outbox = []
        quote.status = "approved"
        quote.save()
        update = self._customer_mails("Update: Your Quote Request")
        self.assertEqual(len(update), 1)
        self.assertEqual(update[0].cc, ["mate1@example.com"])

    def test_without_additional_emails_nothing_changes(self):
        r = self._quote()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["additional_emails"], [])
        self.assertEqual(self._customer_mails("Confirmation: Your Quote Request")[0].cc, [])

    def test_any_number_of_teammates(self):
        teammates = [f"mate{i}@example.com" for i in range(12)]
        r = self._quote(additional_emails=teammates)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self._customer_mails("Confirmation: Your Quote Request")[0].cc, teammates)

    def test_several_addresses_in_one_box(self):
        r = self._quote(additional_emails=["a@example.com, b@example.com; c@example.com", "d@example.com"])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["additional_emails"], ["a@example.com", "b@example.com", "c@example.com", "d@example.com"])

    def test_invalid_or_mass_mailing_rejected(self):
        r = self._quote(additional_emails=[f"m{i}@example.com" for i in range(MAX_ADDITIONAL_EMAILS + 1)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("additional_emails", r.data)
        r = self._quote(additional_emails=["not-an-email"])
        self.assertEqual(r.status_code, 400)
        self.assertIn("additional_emails", r.data)
        self.assertEqual(Quote.objects.count(), 0)

    def test_same_product_twice_explains_instead_of_crashing(self):
        # One quote request per product per account (unique_user_product_quote)
        self.client.force_authenticate(self.buyer)
        self.assertEqual(self._quote().status_code, 201)
        mail.outbox = []
        r = self._quote(message="Asking again")
        self.assertEqual(r.status_code, 400)
        self.assertIn("You already requested a quote for this product on", str(r.data["detail"]))
        self.assertEqual(Quote.objects.filter(user=self.buyer).count(), 1)
        self.assertEqual(mail.outbox, [])
        # Another product is fine
        self.assertEqual(self._quote(product=self.p_pune.id).status_code, 201)

    def test_rental_confirmation_copies_teammates(self):
        start = date.today() + timedelta(days=3)
        r = self.client.post("/api/rentals/", {
            "product": self.p_both.id, "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=10)).isoformat(), "notes": "Company Name: Acme",
            "full_name": "Buyer", "email": "buyer@example.com", "phone": "+911234567890",
            "address": "Chennai", "additional_emails": ["ops@example.com", "lead@example.com"],
            "gst_number": "29ABCDE1234F1ZW",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        confirmation = self._customer_mails("Confirmation: Your Rental Request")
        self.assertEqual(len(confirmation), 1)
        self.assertEqual(confirmation[0].cc, ["ops@example.com", "lead@example.com"])
        self.assertEqual(Rental.objects.get().additional_emails, ["ops@example.com", "lead@example.com"])

    def test_clean_additional_emails_accepts_comma_separated_text(self):
        self.assertEqual(clean_additional_emails("a@example.com, b@example.com"), ["a@example.com", "b@example.com"])
        self.assertEqual(clean_additional_emails(None), [])


class EnquiryMessageCleaningTests(LocationTestBase):
    """The quote form appends "\n\n---\nCompany Address: <address>" to the message; the emails and the
    quotation PDF show the message and the address separately (EmailService._build_enquiry_context)."""

    def _quote_details(self, message):
        quote = Quote(product=self.p_chennai, message=message, full_name="Buyer", email="b@x.com",
                      phone="+911234567890", created_at=timezone.now())
        return EmailService._build_enquiry_context(quote, "quote")["full_details"]

    def test_message_and_address_are_separated_without_leftovers(self):
        details = self._quote_details("testing the pdf format\n\n---\nCompany Address: testing purpose")
        self.assertEqual(details["Message"], "testing the pdf format")  # was "testing the pdf format\n\n---e"
        self.assertEqual(details["Company_Address"], "testing purpose")

    def test_address_without_a_message(self):
        details = self._quote_details("Company Address: Chennai 600001")
        self.assertEqual(details["Message"], "N/A")  # was "1"
        self.assertEqual(details["Company_Address"], "Chennai 600001")

    def test_whatsapp_prefix_and_dashes_inside_the_message_are_kept(self):
        details = self._quote_details("WhatsApp: Need 2 --- urgent\n\n---\nCompany Address: Pune")
        self.assertEqual(details["Message"], "WhatsApp: Need 2 --- urgent")
        self.assertEqual(details["Company_Address"], "Pune")

    def test_message_without_an_address_is_unchanged(self):
        details = self._quote_details("Just a message")
        self.assertEqual(details["Message"], "Just a message")
        self.assertEqual(details["Company_Address"], "N/A")

    def test_rental_notes_are_still_cleaned(self):
        rental = Rental(product=self.p_chennai, notes="Company Name: Acme\nNeed an operator", full_name="Buyer",
                        email="b@x.com", phone="+911234567890", address="Chennai", start_date=date(2026, 11, 5),
                        end_date=date(2026, 11, 20), created_at=timezone.now())
        details = EmailService._build_enquiry_context(rental, "rental")["full_details"]
        self.assertEqual(details["Company_Name"], "Acme")
        self.assertEqual(details["Notes"], "Need an operator")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EnquiryShippingAddressTests(LocationTestBase):
    """`address` is the billing address; `shipping_address` is where it's delivered, empty when it's the same."""

    def setUp(self):
        super().setUp()
        cache.clear()
        mail.outbox = []

    def _quote(self, **extra):
        data = {
            "product": self.p_chennai.id, "full_name": "Buyer", "email": "buyer@example.com",
            "phone": "+911234567890", "company_name": "Acme", "gst_number": "29ABCDE1234F1ZW",
            "address": "12 Anna Salai, Chennai 600002",
            "message": "Need a price\n\n---\nCompany Address: 12 Anna Salai, Chennai 600002",
        }
        data.update(extra)
        return self.client.post("/api/quotes/", data, format="json")

    def _rental(self, **extra):
        start = date.today() + timedelta(days=3)
        data = {
            "product": self.p_both.id, "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=10)).isoformat(), "notes": "Company Name: Acme",
            "full_name": "Buyer", "email": "buyer@example.com", "phone": "+911234567890",
            "address": "12 Anna Salai, Chennai 600002", "gst_number": "29ABCDE1234F1ZW",
        }
        data.update(extra)
        return self.client.post("/api/rentals/", data, format="json")

    def _html(self):
        return "".join(m.body + "".join(c for c, _ in getattr(m, "alternatives", [])) for m in mail.outbox)

    def test_old_request_without_shipping_address_still_works(self):
        r = self._quote()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Quote.objects.get().shipping_address, "")
        html = self._html()
        self.assertIn("Billing Address", html)
        self.assertIn("Same as billing address", html)

    def test_quote_with_a_different_shipping_address(self):
        r = self._quote(shipping_address="  Plot 7, SIPCOT, Hosur 635126 ",
                        message="Need a price\n\n---\nCompany Address: 12 Anna Salai, Chennai 600002"
                                "\nShipping Address: Plot 7, SIPCOT, Hosur 635126")
        self.assertEqual(r.status_code, 201, r.data)
        quote = Quote.objects.get()
        self.assertEqual(quote.shipping_address, "Plot 7, SIPCOT, Hosur 635126")
        details = EmailService._build_enquiry_context(quote, "quote")["full_details"]
        self.assertEqual(details["Company_Address"], "12 Anna Salai, Chennai 600002")
        self.assertEqual(details["Shipping_Address"], "Plot 7, SIPCOT, Hosur 635126")
        self.assertEqual(details["Message"], "Need a price")  # neither address line left in it
        self.assertIn("Plot 7, SIPCOT, Hosur 635126", self._html())

    def test_shipping_address_only_in_the_message(self):
        # Sent while the server didn't store shipping_address yet: read from the message line
        quote = Quote(product=self.p_chennai, full_name="Buyer", email="b@x.com", phone="+911234567890",
                      message="Hi\n\n---\nCompany Address: Chennai\nShipping Address: Hosur", created_at=timezone.now())
        details = EmailService._build_enquiry_context(quote, "quote")["full_details"]
        self.assertEqual(details["Company_Address"], "Chennai")
        self.assertEqual(details["Shipping_Address"], "Hosur")
        self.assertEqual(details["Message"], "Hi")

    def test_copy_of_the_billing_address_is_stored_empty(self):
        r = self._rental(shipping_address="12 anna salai,  Chennai 600002")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Rental.objects.get().shipping_address, "")

    def test_rental_with_a_different_shipping_address(self):
        r = self._rental(shipping_address="Site 4, Oragadam, Chennai 602105")
        self.assertEqual(r.status_code, 201, r.data)
        rental = Rental.objects.get()
        details = EmailService._build_enquiry_context(rental, "rental")["full_details"]
        self.assertEqual(details["Company_Address"], "12 Anna Salai, Chennai 600002")
        self.assertEqual(details["Shipping_Address"], "Site 4, Oragadam, Chennai 602105")
        self.assertIn("Site 4, Oragadam, Chennai 602105", self._html())

    def test_pdf_shipping_box(self):
        from products.quotation_pdf import _customer
        self._rental(shipping_address="Site 4, Oragadam")
        customer = _customer(Rental.objects.get())
        self.assertEqual(customer["address"], "12 Anna Salai, Chennai 600002")
        self.assertEqual(customer["shipping_address"], "Site 4, Oragadam")
        Rental.objects.all().delete()
        self._rental()
        self.assertEqual(_customer(Rental.objects.get())["shipping_address"], "")  # box shows the billing address
