"""Email utilities for MHE Backend.

Apply Rules: Implement email templates with proper HTML and plain text versions.
Apply Rules: Use Django signals for automated email notifications.
Apply Rules: Test email delivery in staging environments.
"""
import re
from typing import List, Dict, Any, Optional
from django.core.mail import send_mail, EmailMultiAlternatives
from django.template.loader import render_to_string
from django.conf import settings
from django.utils.html import strip_tags
import logging
from django.template.defaultfilters import slugify
from django.utils import timezone

logger = logging.getLogger(__name__)

# --- STATIC ASSETS ---
MHE_WEBSITE_URL = "https://www.mhebazar.in"
MHE_LOGO_URL = "https://www.mhebazar.in/mhe-logo.png"
# ---------------------


def get_product_url(product) -> str:
    """Generate the full, user-facing URL for the product."""
    product_slug = slugify(product.name)
    # URL format: https://www.mhebazar.in/product/[product-name-in-slug]-[id]
    return f"{MHE_WEBSITE_URL}/product/{product_slug}-{product.id}"


class EmailService:
    """Centralized email service for consistent email handling."""
    
    @staticmethod
    def send_template_email(
        template_name: str,
        context: Dict[str, Any],
        subject: str,
        to_emails: List[str],
        from_email: Optional[str] = None,
        cc_emails: Optional[List[str]] = None,
        attachments: Optional[List[tuple]] = None,
        reply_to: Optional[List[str]] = None,
    ) -> bool:
        """
        Send email using HTML template with automatic plain text fallback.
        `attachments`: (filename, content bytes, mimetype) tuples.
        """
        try:
            from_email = from_email or settings.DEFAULT_FROM_EMAIL
            
            # Render HTML template
            html_content = render_to_string(f'email/{template_name}.html', context)
            
            # Create plain text version by stripping HTML tags
            text_content = strip_tags(html_content) 
            
            # Create email message
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_content,
                from_email=from_email,
                to=to_emails,
                cc=list(cc_emails or []),
                reply_to=list(reply_to or []),
            )
            msg.attach_alternative(html_content, "text/html")
            for filename, content, mimetype in attachments or []:
                msg.attach(filename, content, mimetype)

            result = msg.send()
            
            if result:
                logger.info(f"Email sent successfully: {subject} to {to_emails}" + (f" cc {cc_emails}" if cc_emails else ""))
            else:
                logger.error(f"Failed to send email: {subject} to {to_emails}")
                
            return bool(result)
            
        except Exception as e:
            # Logging the specific template error is crucial for debugging
            logger.error(f"Email sending error (Template: {template_name}.html): {e}") 
            return False
    
    @staticmethod
    def _build_enquiry_context(instance, enquiry_type: str) -> Dict[str, Any]:
        """Builds context with safe access and professional details, including special handling for Quote Address."""
        
        # 1. Get Vendor Info safely from product owner
        vendor_info = {
            'company_name': 'N/A',
            'email': 'N/A',
            'phone': 'N/A'
        }
        try:
            vendor_object = instance.product.user.vendor.first() 
            if vendor_object:
                vendor_info['company_name'] = vendor_object.company_name
                vendor_info['email'] = vendor_object.company_email
                vendor_info['phone'] = vendor_object.company_phone
        except AttributeError:
            pass 

        # 2. Check if this is a Generic Vendor Lead
        is_generic = False
        if enquiry_type == 'quote':
            is_generic = '[GENERIC VENDOR LEAD]' in (instance.message or '')
        elif enquiry_type == 'rental':
            is_generic = '[GENERIC VENDOR LEAD]' in (instance.notes or '')
        
        display_product_name = "Offline General Enquiry" if is_generic else instance.product.name

        # 3. Initialize default context with placeholders
        context = {
            f'{enquiry_type}': instance,
            'product_url': get_product_url(instance.product),
            'website_url': MHE_WEBSITE_URL,
            'logo_url': MHE_LOGO_URL,
            'current_date': timezone.now().strftime("%Y"),
            'sales_email': settings.SALES_EMAIL,
            'sales_phone': settings.SALES_PHONE,

            # --- SAFE VARIABLES for templates ---
            'customer_name': instance.full_name, 
            'product_name': display_product_name,
            'is_generic': is_generic,
            
            # Vendor Details
            'vendor_company_name': vendor_info['company_name'],
            'vendor_email': vendor_info['email'],
            
            # All fields for detailed display tables (using underscores)
            'full_details': {
                'Customer_Name': instance.full_name,
                'Email': instance.email,
                'Phone': instance.phone,
                'Product': display_product_name,
                'Vendor_Company': vendor_info['company_name'],
                'Submitted_On': instance.created_at.strftime("%d %b, %Y %I:%M %p"),
                'Status': instance.status.capitalize(),
                'Company_Name': 'N/A',
                'GSTIN': getattr(instance, 'gst_number', '') or 'N/A',
                'Company_Address': 'N/A',  # the billing address
                'Shipping_Address': 'N/A',
                'Message': 'N/A',
                'Notes': 'N/A',
            }
        }
        
        # 3. Add type-specific details
        if enquiry_type == 'quote':
            context['full_details']['Company_Name'] = instance.company_name or 'N/A'
            raw_message = instance.message or ''
            
            # --- ADDRESS EXTRACTION LOGIC ---
            company_address = 'N/A'
            cleaned_message = raw_message
            
            address_key = "Company Address:"
            if address_key in raw_message:
                try:
                    # The quote form sends "<message>\n\n---\nCompany Address: <address>". The address is
                    # the rest of that line; the message is the text around it, without the "---" separator.
                    start_index = raw_message.find(address_key)
                    address_line, _, after = raw_message[start_index + len(address_key):].partition('\n')
                    company_address = address_line.strip()
                    before = re.sub(r'\s*-{3,}\s*$', '', raw_message[:start_index])
                    cleaned_message = f"{before.strip()}\n{after.strip()}".strip()

                except Exception as e:
                    logger.warning(f"Failed to parse company address from quote ID {instance.id}: {e}")
                    # If parsing fails, use the raw message but address is N/A
                    company_address = 'N/A (See Message)'

            # The quote form also sends a "Shipping Address: <address>" line when it differs from the billing
            # one; it's taken out of the message (the stored field wins; the line covers older backends)
            shipping_match = re.search(r'^[ \t]*Shipping Address:[ \t]*(.*)$', cleaned_message, flags=re.MULTILINE)
            shipping_from_message = ''
            if shipping_match:
                shipping_from_message = shipping_match.group(1).strip()
                cleaned_message = (cleaned_message[:shipping_match.start()] + cleaned_message[shipping_match.end():]).strip()
                cleaned_message = re.sub(r'\n{3,}', '\n\n', cleaned_message)

            # Billing address: the stored field (it keeps line breaks), else the one in the message
            context['full_details']['Company_Address'] = (instance.address or '').strip() or company_address or 'N/A'
            context['full_details']['Shipping_Address'] = EmailService._shipping_address(
                instance, shipping_from_message)
            
            # Strip the generic lead marker for the email body
            if is_generic:
                cleaned_message = cleaned_message.replace('[GENERIC VENDOR LEAD]', '').strip()
                
            context['full_details']['Message'] = cleaned_message or 'N/A'

            
        elif enquiry_type == 'rental':
            
            raw_notes = instance.notes or ''
            
            # --- NOTES CLEANING AND EXTRACTION LOGIC (NEW) ---
            company_name_from_notes = 'N/A'
            is_whatsapp_contact = False
            cleaned_notes = raw_notes
            
            # 1. Check for WhatsApp status
            if 'whatsapp:' in raw_notes.lower():
                is_whatsapp_contact = True
                cleaned_notes = cleaned_notes.replace('WhatsApp:', '').replace('whatsapp:', '').strip()
                
            # 2. Extract Company Name and clean the notes further
            company_key = "Company Name:"
            if company_key in raw_notes:
                try:
                    # Find the start of the Company Name value
                    start_index = raw_notes.lower().find(company_key.lower())
                    
                    # Extract everything after the key
                    name_part = raw_notes[start_index + len(company_key):].strip()
                    
                    # Company Name is typically the first line after the key
                    company_name_from_notes = name_part.split('\n')[0].strip()
                    
                    # Remove the Company Name line from the notes
                    # This regex replacement handles both start-of-string and mid-string placement.
                    cleaned_notes = re.sub(r'Company Name:\s*.+?(?:\n|$)', '', cleaned_notes, flags=re.IGNORECASE).strip()
                    
                except Exception as e:
                    logger.warning(f"Failed to parse company name from rental ID {instance.id}: {e}")
                    
            # Final cleanup of extra newlines/spaces
            cleaned_notes = cleaned_notes.strip()
            if is_generic:
                cleaned_notes = cleaned_notes.replace('[GENERIC VENDOR LEAD]', '').strip()
            # --- END NOTES CLEANING AND EXTRACTION LOGIC ---
            
            
            context['full_details']['Address'] = instance.address or 'N/A'
            context['full_details']['Start_Date'] = instance.start_date.strftime("%d %b, %Y")
            context['full_details']['End_Date'] = instance.end_date.strftime("%d %b, %Y")
            
            # Use extracted/cleaned fields in context
            context['full_details']['Notes'] = cleaned_notes or 'No additional notes provided.'
            context['full_details']['Company_Name'] = company_name_from_notes
            context['full_details']['is_whatsapp_contact'] = is_whatsapp_contact # NEW FLAG
            
            # For consistent display, rename Address to Company_Address for table use
            context['full_details']['Company_Address'] = instance.address or 'N/A'
            context['full_details']['Shipping_Address'] = EmailService._shipping_address(instance)
            
        return context

    @staticmethod
    def _shipping_address(enquiry, fallback: str = '') -> str:
        """Where a quote/rental is delivered: its shipping address, else the same as the billing address."""
        shipping = (getattr(enquiry, 'shipping_address', '') or '').strip() or (fallback or '').strip()
        return shipping or 'Same as billing address'

    @staticmethod
    def _team_emails(enquiry) -> List[str]:
        """Teammates the customer asked to keep informed (quote/rental `additional_emails`)."""
        return [email for email in (getattr(enquiry, 'additional_emails', None) or []) if email]

    @staticmethod
    def _quotation_attachments(enquiry, context: Dict[str, Any], for_customer: bool = False) -> List[tuple]:
        """The quotation PDF (customer, vendor and admin emails) plus, for the customer only,
        the product brochure/offer they opened. Adds what's attached to `context` for the template.

        Never blocks the email: if the PDF can't be built it goes out without it.
        """
        from products.quotation_pdf import (
            build_quotation_pdf, document_attachments, is_generic_lead, quotation_filename,
        )

        attachments: List[tuple] = []
        if not is_generic_lead(enquiry):
            try:
                # Built once per request and reused by its three emails
                if getattr(enquiry, '_quotation_pdf', None) is None:
                    enquiry._quotation_pdf = build_quotation_pdf(enquiry)
                attachments.append((quotation_filename(enquiry), enquiry._quotation_pdf, 'application/pdf'))
                context['quotation_filename'] = quotation_filename(enquiry)
            except Exception as e:
                logger.error(f"Failed to build the quotation PDF for {type(enquiry).__name__} {enquiry.id}: {e}")

        if for_customer:
            try:
                documents, labels, links = document_attachments(enquiry)
            except Exception as e:
                logger.error(f"Failed to attach brochure/offer for {type(enquiry).__name__} {enquiry.id}: {e}")
                documents, labels, links = [], [], []
            attachments += documents
            context['attached_documents'] = labels
            context['document_links'] = links
        return attachments

    @staticmethod
    def _letter_context(context: Dict[str, Any]) -> Dict[str, Any]:
        """Customer and vendor emails are short letters: the attached quotation PDF carries the details.
        Without one (general vendor leads, or the PDF couldn't be built) the letter shows them itself."""
        context['pdf_count'] = 1 if context.get('quotation_filename') else 0
        context['show_details'] = not context['pdf_count']
        return context

    # --- QUOTE EMAILS (Methods remain the same) ---
    @staticmethod
    def send_quote_confirmation(quote) -> bool:
        """Send quote confirmation email to customer (uses quote.email)."""
        try:
            context = EmailService._build_enquiry_context(quote, 'quote')
            subject = f"Confirmation: Your Quote Request for {context['product_name']}"
            recipient_email = quote.email 
            
            if not recipient_email:
                logger.warning(f"Skipping quote confirmation: No email found for quote ID {quote.id}")
                return False

            attachments = EmailService._quotation_attachments(quote, context, for_customer=True)
            return EmailService.send_template_email(
                template_name='quote_customer_confirmation',
                context=EmailService._letter_context(context),
                subject=subject,
                to_emails=[recipient_email],
                cc_emails=EmailService._team_emails(quote),
                attachments=attachments,
            )
        except Exception as e:
            logger.error(f"Failed to send quote confirmation: {str(e)}")
            return False
            
    @staticmethod
    def send_quote_to_vendor(quote) -> bool:
        """Send quote notification email to the product's vendor."""
        try:
            context = EmailService._build_enquiry_context(quote, 'quote')
            vendor_email = context['vendor_email']
            
            if vendor_email == 'N/A':
                 logger.warning(f"Skipping vendor quote notification: Vendor email not found for product {quote.product.id}")
                 return False

            subject = f"Action Required: New Quote Request for {context['product_name']}"

            attachments = EmailService._quotation_attachments(quote, context)
            return EmailService.send_template_email(
                template_name='quote_vendor_notification',
                context=EmailService._letter_context(context),
                subject=subject,
                to_emails=[vendor_email],
                attachments=attachments,
                reply_to=[settings.SALES_EMAIL],
            )
        except Exception as e:
            logger.error(f"Failed to send quote to vendor: {str(e)}")
            return False
    
    @staticmethod
    def send_quote_admin_notification(quote) -> bool:
        """Send quote notification email to MHE administrators."""
        try:
            context = EmailService._build_enquiry_context(quote, 'quote')
            subject = f"ALERT: New Quote Request - {context['product_name']}"
            
            admin_emails = [settings.ADMIN_EMAIL] if isinstance(settings.ADMIN_EMAIL, str) else settings.ADMIN_EMAIL
            
            return EmailService.send_template_email(
                template_name='quote_admin_notification',
                context=context,
                subject=subject,
                to_emails=admin_emails,
                attachments=EmailService._quotation_attachments(quote, context),
            )
        except Exception as e:
            logger.error(f"Failed to send quote admin notification: {str(e)}")
            return False

    @staticmethod
    def send_quote_status_update(quote, status_change: str) -> bool:
        """Send email when a quote status is approved/rejected."""
        try:
            context = EmailService._build_enquiry_context(quote, 'quote')
            context['status_change'] = status_change.capitalize()
            
            subject = f"Update: Your Quote Request for {quote.product.name} is {status_change.capitalize()}"
            recipient_email = quote.email 
            
            return EmailService.send_template_email(
                template_name=f'quote_status_{status_change}',
                context=context,
                subject=subject,
                to_emails=[recipient_email],
                cc_emails=EmailService._team_emails(quote),
            )
        except Exception as e:
            logger.error(f"Failed to send quote status update ({status_change}): {str(e)}")
            return False
    
    # --- RENTAL EMAILS ---
    @staticmethod
    def send_rental_confirmation(rental) -> bool:
        """Send rental confirmation email to customer (uses rental.email)."""
        try:
            context = EmailService._build_enquiry_context(rental, 'rental')
            subject = f"Confirmation: Your Rental Request for {context['product_name']}"
            recipient_email = rental.email
            
            if not recipient_email:
                logger.warning(f"Skipping rental confirmation: No email found for rental ID {rental.id}")
                return False

            attachments = EmailService._quotation_attachments(rental, context, for_customer=True)
            return EmailService.send_template_email(
                template_name='rental_customer_confirmation',
                context=EmailService._letter_context(context),
                subject=subject,
                to_emails=[recipient_email],
                cc_emails=EmailService._team_emails(rental),
                attachments=attachments,
            )
        except Exception as e:
            logger.error(f"Failed to send rental confirmation: {str(e)}")
            return False

    @staticmethod
    def send_rental_to_vendor(rental) -> bool:
        """Send rental notification email to the product's vendor."""
        try:
            context = EmailService._build_enquiry_context(rental, 'rental')
            vendor_email = context['vendor_email']
            
            if vendor_email == 'N/A':
                 logger.warning(f"Skipping vendor rental notification: Vendor email not found for product {rental.product.id}")
                 return False

            subject = f"Action Required: New Rental Request for {context['product_name']}"

            attachments = EmailService._quotation_attachments(rental, context)
            return EmailService.send_template_email(
                template_name='rental_vendor_notification',
                context=EmailService._letter_context(context),
                subject=subject,
                to_emails=[vendor_email],
                attachments=attachments,
                reply_to=[settings.SALES_EMAIL],
            )
        except Exception as e:
            logger.error(f"Failed to send rental to vendor: {str(e)}")
            return False
    
    @staticmethod
    def send_rental_admin_notification(rental) -> bool:
        """Send rental notification email to MHE administrators."""
        try:
            context = EmailService._build_enquiry_context(rental, 'rental')
            subject = f"ALERT: New Rental Request - {context['product_name']}"
            
            admin_emails = [settings.ADMIN_EMAIL] if isinstance(settings.ADMIN_EMAIL, str) else settings.ADMIN_EMAIL
            
            return EmailService.send_template_email(
                template_name='rental_admin_notification',
                context=context,
                subject=subject,
                to_emails=admin_emails,
                attachments=EmailService._quotation_attachments(rental, context),
            )
        except Exception as e:
            logger.error(f"Failed to send rental admin notification: {str(e)}")
            return False
            
    @staticmethod
    def send_rental_status_update(rental, status_change: str) -> bool:
        """Send email when a rental status is approved/rejected/returned."""
        try:
            context = EmailService._build_enquiry_context(rental, 'rental')
            context['status_change'] = status_change.capitalize()
            
            subject = f"Update: Your Rental Request for {rental.product.name} is {status_change.capitalize()}"
            recipient_email = rental.email 
            
            return EmailService.send_template_email(
                template_name=f'rental_status_{status_change}',
                context=context,
                subject=subject,
                to_emails=[recipient_email],
                cc_emails=EmailService._team_emails(rental),
            )
        except Exception as e:
            logger.error(f"Failed to send rental status update ({status_change}): {str(e)}")
            return False
    # --- OFFLINE ENQUIRIES (products/offline_enquiries.py): several items logged by an admin at once ---
    @staticmethod
    def send_offline_enquiry_emails(refs: List[tuple], message: str = "") -> None:
        """Email an offline enquiry's items, given as [("quote" | "rental", id), ...] in the order entered.

        One item gets exactly the website's three emails. Several get one email to the customer
        listing them all, one per vendor with only that vendor's items (a single item: the website's
        vendor email), and one ALERT to the admins listing everything. Each carries the quotation
        PDFs of its items (none for generic vendor leads).
        """
        from products.models import Quote, Rental

        models = {'quote': Quote, 'rental': Rental}
        enquiries = []
        for kind, pk in refs:
            enquiry = models[kind].objects.select_related('product__user', 'logged_by').filter(pk=pk).first()
            if enquiry:
                enquiries.append(enquiry)
        if not enquiries:
            return

        def is_rental(enquiry) -> bool:
            return isinstance(enquiry, Rental)

        if len(enquiries) == 1:
            enquiry = enquiries[0]
            kind = 'rental' if is_rental(enquiry) else 'quote'
            getattr(EmailService, f'send_{kind}_confirmation')(enquiry)
            getattr(EmailService, f'send_{kind}_to_vendor')(enquiry)
            getattr(EmailService, f'send_{kind}_admin_notification')(enquiry)
            return

        items = [EmailService._offline_item(enquiry, is_rental(enquiry)) for enquiry in enquiries]
        first = items[0]['context']['full_details']
        logged_by = enquiries[0].logged_by
        context = {
            'logo_url': MHE_LOGO_URL,
            'website_url': MHE_WEBSITE_URL,
            'current_date': timezone.now().strftime("%Y"),
            'sales_email': settings.SALES_EMAIL,
            'sales_phone': settings.SALES_PHONE,
            'customer_name': first['Customer_Name'],
            'customer': {
                'name': first['Customer_Name'],
                'email': enquiries[0].email or 'N/A',
                'phone': first['Phone'],
                'company': first['Company_Name'],
                'address': first['Company_Address'],
                'submitted_on': first['Submitted_On'],
            },
            'source': enquiries[0].get_source_display(),
            'logged_by': (logged_by.get_full_name() or logged_by.username) if logged_by else 'N/A',
            'message': message,
            'enquiry_ref': str(enquiries[0].enquiry_group or '')[:8].upper(),
        }

        def attachments_of(selected):
            return [attachment for item in selected for attachment in item['attachments']]

        def files_of(selected):
            return [{'product': item['product_name'], 'filename': item['quotation_filename']}
                    for item in selected if item['quotation_filename']]

        def letter(selected):
            """Customer/vendor letters: the quotation PDFs carry the details; items without one
            (general vendor leads, or a PDF that couldn't be built) put the details in the email."""
            files = files_of(selected)
            return {'items': selected, 'quotation_files': files, 'pdf_count': len(files),
                    'show_details': len(files) < len(selected)}

        # Customer: everything they asked for
        if enquiries[0].email:
            EmailService.send_template_email(
                template_name='offline_enquiry_customer',
                context={**context, **letter(items)},
                subject=f"Confirmation: Your Enquiry for {len(items)} Items - MHE Bazar",
                to_emails=[enquiries[0].email],
                attachments=attachments_of(items),
            )
        else:
            logger.warning("Offline enquiry %s: no customer email, so no confirmation", context['enquiry_ref'])

        # Each vendor: only their own items
        by_vendor: Dict[str, List[dict]] = {}
        for item in items:
            by_vendor.setdefault(item['vendor_email'], []).append(item)
        for vendor_email, vendor_items in by_vendor.items():
            if vendor_email == 'N/A':
                logger.warning("Offline enquiry %s: no vendor email for %s", context['enquiry_ref'],
                               ", ".join(item['product_name'] for item in vendor_items))
                continue
            if len(vendor_items) == 1:
                enquiry = vendor_items[0]['enquiry']
                getattr(EmailService, f"send_{'rental' if is_rental(enquiry) else 'quote'}_to_vendor")(enquiry)
                continue
            EmailService.send_template_email(
                template_name='offline_enquiry_vendor',
                context={**context, **letter(vendor_items),
                         'vendor_company_name': vendor_items[0]['vendor_company_name']},
                subject=f"Action Required: New Enquiry for {len(vendor_items)} of Your Products",
                to_emails=[vendor_email],
                attachments=attachments_of(vendor_items),
                reply_to=[settings.SALES_EMAIL],
            )

        # Admins: the whole enquiry
        admin = settings.ADMIN_EMAIL
        EmailService.send_template_email(
            template_name='offline_enquiry_admin',
            context={**context, 'items': items, 'quotation_files': files_of(items), 'show_vendor_email': True},
            subject=f"ALERT: New Offline Enquiry - {len(items)} Items - {context['customer']['name']}",
            to_emails=[admin] if isinstance(admin, str) else list(admin),
            attachments=attachments_of(items),
        )

    @staticmethod
    def _offline_item(enquiry, rental: bool) -> Dict[str, Any]:
        """One row of a multi-item offline enquiry email, with its quotation PDF."""
        context = EmailService._build_enquiry_context(enquiry, 'rental' if rental else 'quote')
        attachments = EmailService._quotation_attachments(enquiry, context)
        return {
            'enquiry': enquiry,
            'context': context,
            'attachments': attachments,
            'quotation_filename': context.get('quotation_filename'),
            'type': 'Rental' if rental else 'Quote',
            'is_generic': context['is_generic'],
            'product_name': enquiry.product.name,
            'product_url': context['product_url'],
            'vendor_company_name': context['vendor_company_name'],
            'vendor_email': context['vendor_email'],
            'quantity': enquiry.quantity,
            'start_date': context['full_details'].get('Start_Date') if rental else None,
            'end_date': context['full_details'].get('End_Date') if rental else None,
        }
