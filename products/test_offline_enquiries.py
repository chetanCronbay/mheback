"""Offline enquiries: an admin logs one customer's quotes and rentals for several products/vendors at once.

Background emails run inline here, with Django's in-memory mail backend (no real email).
Run: python manage.py test products.test_offline_enquiries
"""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.test import override_settings
from rest_framework.test import APITestCase

from products.models import Category, Product, Quote, Rental
from users.models import Role, User, Vendor

URL = "/api/enquiries/offline/"


def run_inline(target, *args):
    target(*args)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", ADMIN_EMAIL="contact@mhebazar.com")
@mock.patch("products.offline_enquiries.run_in_background", run_inline)
class OfflineEnquiryTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        admin_role = Role.objects.create(id=Role.ADMIN, name="Admin")
        vendor_role = Role.objects.create(id=Role.VENDOR, name="Vendor")
        user_role = Role.objects.create(id=Role.USER, name="User")
        cls.admin = User.objects.create(username="admin", email="staff@mhebazar.com", role=admin_role)
        cls.buyer = User.objects.create(username="buyer", email="b@x.com", role=user_role)
        forklift = Category.objects.create(name="Forklift")

        def vendor(name, email):
            user = User.objects.create(username=name.lower(), email=f"{name.lower()}@x.com", role=vendor_role)
            Vendor.objects.create(user=user, company_name=name, company_email=email,
                                  company_phone="+919876543210", company_address="Chennai")
            return user

        cls.vendor_a = vendor("Alpha", "alpha@vendor.com")
        cls.vendor_b = vendor("Beta", "beta@vendor.com")
        cls.vendor_empty = vendor("Empty", "empty@vendor.com")  # no products

        def product(user, name):
            return Product.objects.create(user=user, category=forklift, name=name, status="approved",
                                          is_active=True, price=Decimal("100000.00"), type=["new"])

        cls.a1 = product(cls.vendor_a, "Alpha Forklift")
        cls.a2 = product(cls.vendor_a, "Alpha Stacker")
        cls.b1 = product(cls.vendor_b, "Beta Reach Truck")

    def setUp(self):
        mail.outbox = []
        self.client.force_authenticate(self.admin)

    def payload(self, items, **extra):
        data = {
            "source": "phone", "full_name": "Ravi Kumar", "phone": "+919000000001", "email": "ravi@acme.com",
            "company_name": "Acme Ltd", "address": "Guindy, Chennai", "message": "Need delivery this month",
            "items": items,
        }
        data.update(extra)
        return data

    def post(self, items, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, self.payload(items, **extra), format="json")

    def mails_to(self, address):
        return [m for m in mail.outbox if address in m.to]

    # --- saving ---

    def test_saves_quotes_and_rentals_as_one_enquiry(self):
        r = self.post([
            {"type": "quote", "product": self.a1.id, "quantity": 2},
            {"type": "quote", "product": self.b1.id},
            {"type": "rental", "product": self.a2.id, "start_date": "2026-11-10", "end_date": "2026-11-20"},
        ])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual([i["type"] for i in r.data["items"]], ["quote", "quote", "rental"])

        quotes, rental = Quote.objects.order_by("id"), Rental.objects.get()
        self.assertEqual(quotes.count(), 2)
        group = quotes[0].enquiry_group
        self.assertIsNotNone(group)
        for enquiry in [*quotes, rental]:
            self.assertEqual(enquiry.enquiry_group, group)
            self.assertIsNone(enquiry.user)  # the customer's enquiry, not the admin's
            self.assertEqual(enquiry.logged_by, self.admin)
            self.assertEqual(enquiry.source, "phone")
        self.assertEqual(quotes[0].quantity, 2)
        self.assertEqual(quotes[0].company_name, "Acme Ltd")
        self.assertEqual(quotes[0].message, "Need delivery this month")
        self.assertEqual((rental.start_date, rental.end_date), (date(2026, 11, 10), date(2026, 11, 20)))
        self.assertIn("Company Name: Acme Ltd", rental.notes)

    def test_generic_vendor_lead_uses_the_vendors_product(self):
        r = self.post([{"type": "quote", "vendor": self.vendor_b.id}])
        self.assertEqual(r.status_code, 201, r.data)
        quote = Quote.objects.get()
        self.assertEqual(quote.product, self.b1)
        self.assertTrue(quote.message.startswith("[GENERIC VENDOR LEAD]"))
        self.assertTrue(r.data["items"][0]["generic"])
        self.assertEqual(r.data["items"][0]["vendor"], "Beta")

    def test_same_product_can_be_logged_again_for_another_customer(self):
        # Offline quotes used to be saved under the admin: the second one for a product failed (500)
        self.assertEqual(self.post([{"type": "quote", "product": self.a1.id}]).status_code, 201)
        r = self.post([{"type": "quote", "product": self.a1.id}], full_name="Someone Else")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Quote.objects.filter(product=self.a1).count(), 2)

    def test_no_hourly_limit_for_admins(self):
        for _ in range(3):
            items = [{"type": "quote", "product": p.id} for p in (self.a1, self.a2, self.b1)]
            self.assertEqual(self.post(items).status_code, 201)
        self.assertEqual(Quote.objects.count(), 9)

    def test_nothing_is_saved_when_a_row_is_wrong(self):
        r = self.post([
            {"type": "quote", "product": self.a1.id},
            {"type": "quote", "product": 999999},
            {"type": "rental", "product": self.b1.id, "start_date": "2026-11-20", "end_date": "2026-11-10"},
            {"type": "quote", "vendor": self.vendor_empty.id},
        ])
        self.assertEqual(r.status_code, 400)
        errors = r.data["items"]
        self.assertEqual(errors[0], {})
        self.assertIn("product", errors[1])
        self.assertIn("end_date", errors[2])
        self.assertIn("vendor", errors[3])
        self.assertEqual((Quote.objects.count(), Rental.objects.count()), (0, 0))
        self.assertEqual(mail.outbox, [])

    def test_rows_must_not_repeat(self):
        r = self.post([{"type": "quote", "product": self.a1.id}, {"type": "quote", "product": self.a1.id}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("Row 2 repeats row 1", str(r.data["items"]))
        # the same product as a quote and as a rental is fine
        r = self.post([{"type": "quote", "product": self.a1.id},
                       {"type": "rental", "product": self.a1.id, "start_date": "2026-11-10", "end_date": "2026-11-12"}])
        self.assertEqual(r.status_code, 201, r.data)

    def test_a_row_needs_a_product_or_a_vendor(self):
        r = self.post([{"type": "quote"}])
        self.assertEqual(r.status_code, 400)
        r = self.post([])
        self.assertEqual(r.status_code, 400)

    def test_admins_only(self):
        self.client.force_authenticate(self.buyer)
        self.assertEqual(self.post([{"type": "quote", "product": self.a1.id}]).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.post([{"type": "quote", "product": self.a1.id}]).status_code, 401)
        self.assertEqual(Quote.objects.count(), 0)

    # --- emails ---

    def test_one_item_gets_the_website_emails(self):
        self.post([{"type": "quote", "product": self.a1.id}])
        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(self.mails_to("ravi@acme.com")[0].subject.startswith("Confirmation: Your Quote Request"))
        self.assertTrue(self.mails_to("alpha@vendor.com")[0].subject.startswith("Action Required: New Quote Request"))
        self.assertTrue(self.mails_to("contact@mhebazar.com")[0].subject.startswith("ALERT: New Quote Request"))

    @mock.patch("reportlab.rl_config.pageCompression", 0)  # PDFs uncompressed, so their text can be checked
    def test_several_items_are_emailed_together(self):
        self.post([
            {"type": "quote", "product": self.a1.id},
            {"type": "rental", "product": self.a2.id, "start_date": "2026-11-10", "end_date": "2026-11-20"},
            {"type": "quote", "product": self.b1.id},
        ])
        # customer, Alpha (2 items), Beta (1 item: the website's vendor email), admin
        self.assertEqual(len(mail.outbox), 4)

        def pdf_text(message):
            return b"".join(content for _, content, _ in message.attachments)

        # Customer and vendors get a short letter; each item's quotation PDF carries its details
        [customer] = self.mails_to("ravi@acme.com")
        self.assertEqual(customer.subject, "Confirmation: Your Enquiry for 3 Items - MHE Bazar")
        html = customer.alternatives[0][0]
        self.assertIn("Please find attached your quotations", html)
        self.assertNotIn("Alpha Forklift", html)
        self.assertEqual(len(customer.attachments), 3)  # a quotation PDF per item
        for text in (b"Alpha Forklift", b"Alpha Stacker", b"Beta Reach Truck", b"Need delivery this month"):
            self.assertIn(text, pdf_text(customer))

        [alpha] = self.mails_to("alpha@vendor.com")
        self.assertEqual(alpha.subject, "Action Required: New Enquiry for 2 of Your Products")
        self.assertIn("Please find the attached PDFs containing our enquiry details", alpha.alternatives[0][0])
        self.assertEqual(alpha.reply_to, ["sales.1@mhebazar.com"])
        self.assertEqual(len(alpha.attachments), 2)
        self.assertIn(b"Alpha Stacker", pdf_text(alpha))
        self.assertNotIn(b"Beta Reach Truck", pdf_text(alpha))  # a vendor never sees another vendor's items

        [beta] = self.mails_to("beta@vendor.com")
        self.assertTrue(beta.subject.startswith("Action Required: New Quote Request"))
        self.assertNotIn("Alpha", beta.alternatives[0][0])

        [admin] = self.mails_to("contact@mhebazar.com")
        self.assertEqual(admin.subject, "ALERT: New Offline Enquiry - 3 Items - Ravi Kumar")
        self.assertIn("alpha@vendor.com", admin.alternatives[0][0])
        self.assertIn("admin", admin.alternatives[0][0])  # logged by

    def test_no_customer_email_means_no_confirmation(self):
        self.post([{"type": "quote", "product": self.a1.id}, {"type": "quote", "product": self.b1.id}], email="")
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["alpha@vendor.com", "beta@vendor.com", "contact@mhebazar.com"])

    def test_generic_leads_have_no_quotation_pdf(self):
        self.post([{"type": "quote", "vendor": self.vendor_a.id}, {"type": "quote", "product": self.b1.id}])
        [customer] = self.mails_to("ravi@acme.com")
        self.assertIn("General enquiry", customer.alternatives[0][0])
        self.assertEqual(len(customer.attachments), 1)  # only Beta's product quotation

    def test_website_quotes_are_unchanged(self):
        # A normal website quote still sends its own three emails
        self.client.force_authenticate(None)
        r = self.client.post("/api/quotes/", {
            "product": self.a1.id, "message": "Price?", "full_name": "Web Buyer", "email": "web@x.com",
            "phone": "+911234567890", "company_name": "Web Co", "gst_number": "29ABCDE1234F1ZW",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(len(mail.outbox), 3)
        quote = Quote.objects.get()
        self.assertIsNone(quote.enquiry_group)
        self.assertIsNone(quote.logged_by)
