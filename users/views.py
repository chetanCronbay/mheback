from rest_framework import request, viewsets, permissions, filters, status, generics
from rest_framework.decorators import action, authentication_classes, permission_classes
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle, AnonRateThrottle
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.views import TokenObtainPairView
from rest_framework.authentication import SessionAuthentication, BasicAuthentication

from products.models import Product
from products.serializers import ProductSerializer
from .models import *
from .serializers import *
from util.security import IPRateLimiter, SecurityLogger
from .permissions import IsAdmin, IsVendor, IsUser, IsOwnerOrAdmin, CanCreateReview, VendorAccessPermission, IsInternalOrTrustedOrigin
import os
from rest_framework.views import APIView
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.tokens import RefreshToken
from django.utils import timezone
from django.db import transaction
from django.db.models import Count, Q
from django.core.mail import send_mail
from django.conf import settings
import random
from django.core.cache import cache
from products.models import Product, Quote, Rental
from rest_framework.filters import OrderingFilter
from django.http import JsonResponse
        
import json
import re
import random
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.core.cache import cache
from django.core.mail import send_mail
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.conf import settings
from order_management.models import Order 

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import permissions, status
from .serializers import VendorContactLogAdminSerializer

from django.conf import settings
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response

import os
import json
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

import os
import json
import logging
from datetime import datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


EMAIL_REGEX = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"

OTP_TTL = 600          # 10 minutes (some company mail servers deliver a few minutes late)
OTP_ATTEMPTS_TTL = 600 # lock attempts window
MAX_OTP_ATTEMPTS = 5

logger = logging.getLogger(__name__)


def _otp_email(value):
    """OTP cache keys use the trimmed, lower-cased email, so "Name@Company.com " and
    "name@company.com" share one OTP."""
    return str(value or "").strip().lower()

@csrf_exempt
def sendotp(request):
    if request.method != "POST":
        return JsonResponse(
            {"success": False, "message": "Only POST method allowed"},
            status=405
        )

    try:
        data = json.loads(request.body)
        email = _otp_email(data.get("email"))
    except json.JSONDecodeError:
        email = None

    if not email:
        return JsonResponse({"success": False, "message": "Email is required"})

    if not re.match(EMAIL_REGEX, email):
        return JsonResponse({"success": False, "message": "Enter a valid email address"})
    if User.objects.filter(email__iexact=email).exists():
        return JsonResponse({
            "success": False,
            "message": "Email already exists. Please login."
        }, status=400)
    if cache.get(f"otp_lock_{email}"):
        return JsonResponse({
            "success": False,
            "message": "OTP already sent. Please wait before retrying."
        })
    
    

    # "Resend" while the OTP is still valid sends the same code again, so the code from either
    # email works. A new code gets a fresh set of attempts.
    otp = cache.get(f"otp_{email}")
    if not otp:
        otp = str(random.randint(100000, 999999))
        cache.delete(f"otp_attempts_{email}")
    cache.set(f"otp_{email}", otp, OTP_TTL)

    logo_url = "https://www.mhebazar.in/mhe-logo.png"
    subject = "Your MHE Bazar One-Time Password (OTP)"

    html_content = f"""
<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#f4f4f4;font-family:Arial,sans-serif;">
  <div style="max-width:600px;margin:40px auto;background:#ffffff;padding:30px;border-radius:8px;">
    <div style="text-align:center;margin-bottom:20px;">
      <img src="{logo_url}" alt="MHE Bazar" width="140" />
    </div>
    <h2 style="color:#111;">Verify your email address</h2>
    <p style="color:#555;">Use the OTP below to complete verification. This OTP is valid for 10 minutes.</p>
    <div style="font-size:28px;font-weight:bold;letter-spacing:6px;color:#1f7a3f;margin:20px 0;">
      {otp}
    </div>
    <p style="color:#777;font-size:13px;">If you didn’t request this, you can safely ignore this email.</p>
    <hr style="border:none;border-top:1px solid #eee;margin-top:30px;">
    <p style="font-size:12px;color:#999;">© MHE Bazar · This is an automated email</p>
  </div>
</body>
</html>
"""

    email_msg = EmailMultiAlternatives(
        subject=subject,
        body=f"Your OTP is {otp}. It expires in 10 minutes.",
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[email],
    )
    email_msg.attach_alternative(html_content, "text/html")
    try:
        email_msg.send()
    except Exception:
        logger.exception("Sending the signup OTP email to %s failed", email)
        return JsonResponse({
            "success": False,
            "message": "We couldn't send the OTP email. Please try again in a few minutes."
        }, status=503)

    return JsonResponse({
        "success": True,
        "message": "OTP sent successfully"
    })


# Optional endpoint to verify OTP
@csrf_exempt
def verifyotp(request):
    if request.method != "POST":
        return JsonResponse({"success": False, "message": "Only POST method allowed"}, status=405)

    try:
        data = json.loads(request.body)
        email = _otp_email(data.get("email"))
        otp_input = str(data.get("otp") or "").strip()
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "message": "Invalid request"})

    if not email or not otp_input:
        return JsonResponse({"success": False, "message": "Email and OTP are required"})

    cached_otp = cache.get(f"otp_{email}")

    if not cached_otp:
        return JsonResponse({
            "success": False,
            "message": "OTP expired or not found"
        })

    attempts = cache.get(f"otp_attempts_{email}", 0)

    if attempts >= MAX_OTP_ATTEMPTS:
        cache.delete(f"otp_{email}")
        return JsonResponse({
            "success": False,
            "message": "Too many failed attempts. Please resend OTP."
        })

    if cached_otp == otp_input:
        cache.delete(f"otp_{email}")
        cache.delete(f"otp_attempts_{email}")

        return JsonResponse({
            "success": True,
            "message": "OTP verified successfully"
        })

    # ❌ Wrong OTP (set, not incr: incr raises when the counter doesn't exist yet)
    attempts += 1
    cache.set(f"otp_attempts_{email}", attempts, OTP_ATTEMPTS_TTL)
    attempts_left = MAX_OTP_ATTEMPTS - attempts
    return JsonResponse({
        "success": False,
        "message": f"Invalid OTP. {attempts_left} attempt(s) left." if attempts_left > 0
        else "Too many failed attempts. Please resend OTP."
    })


    

class CsrfExemptSessionAuthentication(SessionAuthentication):
    """
    Session authentication but does not enforce CSRF for API clients.
    Use only for API endpoints where JWT is also allowed.
    """
    def enforce_csrf(self, request):
        return  # To allow JWT clients to work without CSRF

class IsAdminOrReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True
        return request.user and request.user.is_staff

class IsOwnerOrReadOnly(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.user == request.user
    
# class ContactFormThrottle(UserRateThrottle):
#     scope = 'contact_form'
#     rate = '5/hour'

class RoleViewSet(viewsets.ModelViewSet):
    queryset = Role.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [IsAdmin]  # Only admins can manage roles
    authentication_classes = [JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication]
    filter_backends = [filters.SearchFilter]
    search_fields = ['name', 'description']

class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all().order_by('-date_joined')
    serializer_class = UserSerializer
    # permission_classes = [IsOwnerOrAdmin]  # Only admins can manage users
    
    def get_permissions(self):
        """
        Custom permissions for UserViewSet.
        - 'list' action requires trusted origin check to prevent scraping.
        - Other actions use IsOwnerOrAdmin.
        """
        if self.action == 'list':
            # 💥 Apply the new Origin/Referer check only for the listing endpoint
            return [IsInternalOrTrustedOrigin()]
        if self.action == 'me':
            return [permissions.IsAuthenticated()]
        
        # All other actions (retrieve, create, update, delete, me) use the original permission
        return [IsOwnerOrAdmin()]
    
    
    authentication_classes = [JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication]
    parser_classes = [MultiPartParser, FormParser,JSONParser]

    filter_backends = [
        filters.SearchFilter,
        filters.OrderingFilter,
        DjangoFilterBackend,
    ]

    # 1. Configuration for SearchFilter
    search_fields = ['username', 'email', 'phone', 'first_name', 'last_name', 'full_name']

    # 2. Configuration for OrderingFilter
    ordering_fields = ['username', 'email', 'date_joined', 'full_name']
    
    # 3. Configuration for DjangoFilterBackend
    filterset_fields = ['is_email_verified', 'role__name']

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser],
            authentication_classes=[JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication],
            # Change this permission class!
            permission_classes=[IsOwnerOrAdmin]) # Only the owner can upload a banner to their profile
    def upload_banner(self, request, pk=None):
        """
        Upload multiple banner images to a specific user.
        """
        user = self.get_object()
        images = request.FILES.getlist('user_banner')

        if not images:
            return Response({"detail": "No images uploaded."}, status=status.HTTP_400_BAD_REQUEST)

        banners = []
        for image in images:
            banner = UserBanner.objects.create(user=user, image=image)
            banners.append(banner)

        serializer = UserBannerSerializer(banners, many=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)
    
    @action(detail=True, methods=['delete'], url_path='delete_banner/(?P<banner_id>[^/.]+)')
    def delete_banner(self, request, pk=None, banner_id=None):
        user = self.get_object()

        try:
            banner = user.user_banner.get(pk=banner_id)
        except UserBanner.DoesNotExist:
            return Response({'detail': 'Banner not found.'}, status=status.HTTP_404_NOT_FOUND)

        banner.image.delete(save=False)  # deletes the file
        banner.delete()
        return Response({'detail': 'Banner deleted.'}, status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'],
            authentication_classes=[JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication],
            permission_classes=[permissions.IsAuthenticated])
    def me(self, request):
        serializer = self.get_serializer(request.user)
        return Response(serializer.data)

class RegisterView(generics.CreateAPIView):
    serializer_class = UserSerializer
    permission_classes = [permissions.AllowAny]

class EmailTokenObtainPairView(TokenObtainPairView):
    serializer_class = EmailTokenObtainPairSerializer

class ContactFormViewSet(viewsets.ModelViewSet):
    """
    API endpoint for contact form submissions.
    - Anyone can CREATE a submission.
    - Only Admins can LIST, RETRIEVE, or DESTROY submissions.
    """
    # --- CHANGE THIS: Add default ordering ---
    queryset = ContactForm.objects.all().order_by('-created_at')
    serializer_class = ContactFormSerializer
    # throttle_classes = [ContactFormThrottle]

    # --- CHANGE THIS: Add OrderingFilter ---
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['first_name', 'last_name', 'email', 'company_name', 'location']
    ordering_fields = ['created_at', 'last_name', 'company_name']

    # --- ADD THIS: Implement secure permissions ---
    def get_permissions(self):
        """
        Allow anyone to create, but require admin for all other actions.
        """
        if self.action == 'create':
            return [permissions.AllowAny()]
        return [permissions.IsAdminUser()]

    def create(self, request, *args, **kwargs):
        # ... your existing create logic remains unchanged ...
        IPRateLimiter.check_ip(request, limit=5, timeout=3600)
        try:
            return super().create(request, *args, **kwargs)
        except serializers.ValidationError as e:
            if 'CAPTCHA' in str(e) or 'honeypot' in str(e):
                SecurityLogger.log_suspicious_request(request, "Failed CAPTCHA/honeypot")
            raise e

    def perform_create(self, serializer):
        instance = serializer.save()
        instance.send_emails()

class ReviewViewSet(viewsets.ModelViewSet):
    serializer_class = ReviewSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    authentication_classes = [JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication]
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        """
        Optionally restricts the returned reviews to a given product,
        by filtering against a `product_id` query parameter in the URL.
        """
        queryset = Reviews.objects.all()
        product_id = self.request.query_params.get('product')
        if product_id is not None:
            queryset = queryset.filter(product_id=product_id)
        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser],
            authentication_classes=[JWTAuthentication, CsrfExemptSessionAuthentication, BasicAuthentication],
            permission_classes=[permissions.IsAuthenticated, IsOwnerOrReadOnly])
    def upload_images(self, request, pk=None):
        """
        Upload images for a specific review.
        """
        review = self.get_object()
        images = request.FILES.getlist('images')

        if not images:
            return Response({"detail": "No images uploaded."}, status=status.HTTP_400_BAD_REQUEST)

        review_images = []
        for image in images:
            img = ReviewImages.objects.create(review=review, image=image)
            review_images.append(img)

        serializer = ReviewsImageSerializer(review_images, many=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

class GoogleLogin(APIView):
    """
    API endpoint for Google OAuth2 login.
    Expects a POST with {'token': <Google ID token>}.
    """
    permission_classes = [permissions.AllowAny]  # to be used by any user

    def post(self, request):
        token = request.data.get('token')
        if not token:
            return Response({'error': 'Token is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            id_info = id_token.verify_oauth2_token(
                token,
                google_requests.Request(),
                os.getenv('GOOGLE_CLIENT_ID')
            )
            email = id_info['email']
            first_name = id_info.get('given_name', '')
            last_name = id_info.get('family_name', '')
            picture = id_info.get('picture', None)

            role_instance = Role.objects.get(id=3)  # or use name="User" if preferred
            user, created = User.objects.get_or_create(email=email, defaults={
              'username': email,
              'first_name': first_name,
              'last_name': last_name,
              'google_login': True,
              'is_active': True,
              'is_email_verified': True,
              'last_login': timezone.now(),
              'role': role_instance,  # <-- Correct
            })
            # If user already exists, update google_login and names if needed
            if not created:
                updated = False
                if not user.google_login:
                    user.google_login = True
                    updated = True
                if first_name and user.first_name != first_name:
                    user.first_name = first_name
                    updated = True
                if last_name and user.last_name != last_name:
                    user.last_name = last_name
                    updated = True
                if updated:
                    user.save()

            refresh = RefreshToken.for_user(user)
            return Response({
                'access': str(refresh.access_token),
                'refresh': str(refresh),
            })
        except Exception as e:
            print("Google login error:", e)  # Add this line for debugging
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

# forget password
class ForgotPasswordRequestView(APIView):
    permission_classes = []

    def post(self, request):
        email = _otp_email(request.data.get("email"))
        if not email:
            return Response({"error": "Email is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # We don't need to assign the user object here, just check for existence
            User.objects.get(email=email)
        except User.DoesNotExist:
            # Security best practice: Don't reveal if an email exists or not.
            # Pretend the email was sent successfully to prevent user enumeration attacks.
            return Response({"detail": "If an account with this email exists, an OTP has been sent."}, status=status.HTTP_200_OK)

        otp = str(random.randint(100000, 999999))

        # --- SECURITY FIX ---
        # Store the OTP in the cache with a 10-minute expiry (600 seconds)
        # The key is unique to the email to avoid conflicts.
        cache.set(f"otp_{email}", otp, timeout=600)

        # Send OTP via email
        send_mail(
            subject="Password Reset OTP",
            message=f"Your OTP is {otp}. It is valid for 10 minutes.",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
        )

        # --- SECURITY FIX ---
        # DO NOT return the OTP in the response.
        return Response({"detail": "If an account with this email exists, an OTP has been sent."}, status=status.HTTP_200_OK)

class ResetPasswordView(APIView):
    permission_classes = []

    def post(self, request):
        email = _otp_email(request.data.get("email"))
        otp = str(request.data.get("otp") or "").strip()  # Get OTP from request
        new_password = request.data.get("new_password")

        if not all([email, otp, new_password]):
            return Response({"error": "Email, OTP, and new password are required"}, status=status.HTTP_400_BAD_REQUEST)

        # --- SECURITY FIX ---
        # Verify the OTP
        stored_otp = cache.get(f"otp_{email}")
        if not stored_otp:
            return Response({"error": "OTP has expired or is invalid. Please request a new one."}, status=status.HTTP_400_BAD_REQUEST)

        if stored_otp != otp:
            return Response({"error": "Invalid OTP."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            # This case is unlikely if the OTP was valid, but good to have
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        # If OTP is correct, set the new password and save
        user.set_password(new_password)
        user.save()

        # --- SECURITY FIX ---
        # OTP has been used, so delete it from the cache
        cache.delete(f"otp_{email}")

        return Response({"detail": "Password reset successfully"}, status=status.HTTP_200_OK)

# vendor Views
class VendorApplicationView(generics.CreateAPIView):
    """
    View for users to apply for vendor status.
    Only authenticated users can apply.
    """
    serializer_class = VendorApplicationSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def perform_create(self, serializer: VendorApplicationSerializer) -> None:
        """Save vendor application and send notification email."""
        vendor = serializer.save()
        
        # Send notification email to admin
        try:
            send_mail(
                subject=f"New Vendor Application - {vendor.company_name}",
                message=(
                    f"A new vendor application has been submitted.\n\n"
                    f"User: {vendor.user.get_full_name()} ({vendor.user.username})\n"
                    f"Email: {vendor.user.email}\n"
                    f"Company: {vendor.company_name}\n"
                    f"Company Email: {vendor.company_email}\n"
                    f"Address: {vendor.company_address}\n"
                    f"Company Phone: {vendor.company_phone}\n"
                    f"Brand: {vendor.brand}\n\n"
                    f"Please review the application in the admin panel."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[settings.ADMIN_EMAIL],
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send vendor application notification: {e}")
            
        # Send confirmation email to applicant
        try:
            send_mail(
                subject="Vendor Application Received",
                message=(
                    f"Dear {vendor.user.first_name},\n\n"
                    f"Thank you for applying to become a vendor with us. "
                    f"We have received your application for {vendor.company_name}.\n\n"
                    f"Our team will review your application and get back to you soon.\n\n"
                    f"Best regards,\nThe MHE Team"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[vendor.user.email],
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send vendor application confirmation: {e}")


class VendorViewSet(viewsets.ModelViewSet):
    """
     ViewSet for managing vendor applications and information.
    
    - GET /vendor/ - List all vendors (Public, queryable by anyone)
      - Query params: /vendor/?brand=some_brand&username=some_user
    - POST /vendor/ - Create vendor application (Authenticated users)
    - GET /vendor/me/ - Get vendor details (Admin or vendor owner)
    - PUT/PATCH /vendor/{id}/ - Update vendor info (Admin or vendor owner)
    - DELETE /vendor/{id}/ - Delete vendor (Admin only)
    - POST /vendor/{id}/approve/ - Approve/reject vendor (Admin only)
    - GET /vendor/{id}/stats/ - Get vendor stats (Admin or vendor owner)
    - GET /vendor/my-stats/ - Get current user's vendor stats (Authenticated)
    """
    queryset = Vendor.objects.select_related('user', 'user__role').all()
    
    def get_serializer_class(self):
            """Return appropriate serializer based on action."""
            if self.action == 'create':
                return VendorApplicationSerializer
            elif self.action == 'list':
                return VendorListSerializer
            elif self.action in ['update', 'partial_update']:
                return VendorUpdateSerializer
            elif self.action == 'approve':
                return VendorApprovalSerializer
            elif self.action == 'profile':
                return VendorProfileSerializer
            elif self.action == 'stats':
                return VendorStatsSerializer
            else:
                return VendorDetailSerializer
        
    def get_permissions(self):
        """
        Returns appropriate permissions based on the requested action.

        - Public access: `list`, `retrieve`, `by_slug`, and `profile` actions are publicly accessible.
        - Authenticated access: Users must be logged in to `create` a vendor application, view their own `my_stats` or `my_vendor` data.
        - Admin access: Only admins can `destroy` or `approve` applications.
        - Owner or Admin access: Only the profile owner or an admin can `update` or `partial_update` their vendor information.
        """
        
        if self.action == 'list':
             # 💥 APPLY THE NEW ORIGIN/REFERER CHECK
            permission_classes = [IsInternalOrTrustedOrigin]
            
        elif self.action in ['retrieve', 'by_slug', 'by_brand', 'profile']:
            permission_classes = [permissions.AllowAny]
        
        elif self.action == 'create':
            permission_classes = [permissions.IsAuthenticated]
        
        elif self.action in ['update', 'partial_update']:
            permission_classes = [VendorAccessPermission]
        
        elif self.action in ['destroy', 'approve', 'seo']:
            permission_classes = [IsAdmin]

        elif self.action in ['my_stats', 'my_vendor']:
            permission_classes = [permissions.IsAuthenticated]
            
        else:
            # A safe default for any other authenticated-only actions
            permission_classes = [permissions.IsAuthenticated]
        
        return [permission() for permission in permission_classes]
    
    @action(detail=False, methods=['get'], url_path='me')
    def my_vendor(self, request):
        """Return the vendor profile of the logged-in user."""
        try:
            vendor = Vendor.objects.select_related('user', 'user__role').get(user=request.user)
        except Vendor.DoesNotExist:
            return Response({'error': 'No vendor found for this user.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(vendor)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'], url_path='by-brand/(?P<brand_name>[^/.]+)')
    def by_brand(self, request, brand_name=None):
        """
        Get vendor details by brand name.
        """
        if not brand_name:
            return Response({'error': 'Brand name is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # Using iexact for case-insensitive exact match
            vendor = self.queryset.get(brand__iexact=brand_name)
            serializer = VendorProfileSerializer(vendor, context={'request': request}) # Re-using VendorProfileSerializer
            return Response(serializer.data)
        except Vendor.DoesNotExist:
            return Response({'error': 'Vendor with this brand name not found.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error fetching vendor by brand: {e}")
            return Response({'error': 'An internal error occurred.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        
        
        
    @action(detail=False, methods=['get'], url_path='by-slug/(?P<brand_slug>[^/.]+)')
    def by_slug(self, request, brand_slug=None):
            """
            Get vendor details by brand slug.
            """
            if not brand_slug:
                return Response({'error': 'Brand slug is required.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                # Reconstruct the original name from the slug.
                # Replace hyphens with spaces and capitalize each word.
                brand_name = brand_slug.replace('-', ' ').title()
                
                # Use iexact for case-insensitive exact match
                vendor = self.queryset.get(brand__iexact=brand_name)
                serializer = VendorProfileSerializer(vendor, context={'request': request})
                return Response(serializer.data)
            except Vendor.DoesNotExist:
                return Response({'error': 'Vendor with this brand name not found.'}, status=status.HTTP_404_NOT_FOUND)
            except Exception as e:
                logger.error(f"Error fetching vendor by slug: {e}")
                return Response({'error': 'An internal error occurred.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get', 'patch'], url_path='seo',
            parser_classes=[MultiPartParser, FormParser, JSONParser])
    def seo(self, request, pk=None):
        """Admin only: GET/PATCH the brand-store page's meta title, description and link-preview image."""
        vendor = self.get_object()
        if request.method == 'GET':
            return Response(VendorSeoSerializer(vendor, context={'request': request}).data)
        serializer = VendorSeoSerializer(vendor, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

      
    
    def get_queryset(self):
        """
        Filter queryset based on context.
        - For 'list' action, it's public and searchable.
        - For other actions, it's restricted by user role.
        """
        queryset = super().get_queryset()
        user = self.request.user
        
        # ✅ Action #2: If the action is 'list', apply search filters and return
        if self.action == 'list':
            brand = self.request.query_params.get('brand')
            username = self.request.query_params.get('username')
            
            if brand:
                queryset = queryset.filter(brand__icontains=brand)
            if username:
                queryset = queryset.filter(user__username__icontains=username)
            
            return queryset

        # For all other actions (retrieve, update, etc.), apply strict permissions
        if not user.is_authenticated:
            return Vendor.objects.none()
            
        if user.role.id == Role.ADMIN:
            return queryset
        else:
            return queryset.filter(user=user)
    
    def create(self, request, *args, **kwargs):
        """Create vendor application."""
        # Check if user already has a vendor application
        if Vendor.objects.filter(user=request.user).exists():
            return Response(
                {'error': 'You already have a vendor application.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return super().create(request, *args, **kwargs)
    
    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve or reject/unapprove vendor application (Admin only)."""
        vendor = self.get_object()
        serializer = VendorApprovalSerializer(data=request.data)
        
        if serializer.is_valid():
            action = serializer.validated_data['action']
            reason = serializer.validated_data.get('reason', '')
            
            try:
                with transaction.atomic():
                    if action == 'approve':
                        # 1. Change user role to Vendor (ID 2)
                        vendor_role = Role.objects.get(id=Role.VENDOR)
                        vendor.user.role = vendor_role
                        vendor.user.save()
                        
                        # 2. Send Approval Email
                        send_mail(
                            subject="Vendor Application Approved",
                            message=(
                                f"Dear {vendor.user.first_name},\n\n"
                                f"Congratulations! Your vendor application for {vendor.company_name} "
                                f"has been approved.\n\n"
                                f"You can now start adding products and managing your vendor account.\n\n"
                                f"Best regards,\nThe MHE Team"
                            ),
                            from_email=settings.DEFAULT_FROM_EMAIL,
                            recipient_list=[vendor.user.email],
                            fail_silently=True,
                        )
                        logger.info(f"Vendor application approved for {vendor.user.username}")
                        return Response({'message': 'Vendor application approved successfully.'})
                        
                    else:  # reject or unapprove
                      
                        is_already_vendor = vendor.user.role.id == Role.VENDOR
                        
                        
                        user_role = Role.objects.get(id=3) 
                        vendor.user.role = user_role
                        vendor.user.save()

                        if is_already_vendor:
                            
                            subject = "Vendor Account Status Update"
                            msg = (
                                f"Dear {vendor.user.first_name},\n\n"
                                f"Your vendor status for {vendor.company_name} has been updated to unapproved.\n\n"
                                f"Reason: {reason}\n\n"
                                f"Your account has been reverted to a standard user profile."
                            )
                          
                            response_msg = 'Vendor status reverted to standard user (Data preserved).'
                        else:
                            # --- LOGIC FOR REJECTING A NEW APPLICANT ---
                            subject = "Vendor Application Status"
                            msg = (
                                f"Dear {vendor.user.first_name},\n\n"
                                f"Thank you for your interest in becoming a vendor. After careful review, "
                                f"we are unable to approve your application for {vendor.company_name} at this time.\n\n"
                                f"Reason: {reason}\n\n"
                                f"You may reapply in the future once the mentioned concerns are addressed."
                            )

                 
                            vendor.delete()
                            response_msg = 'Vendor application rejected and removed.'

                        
                        send_mail(
                            subject=subject,
                            message=f"{msg}\n\nBest regards,\nThe MHE Team",
                            from_email=settings.DEFAULT_FROM_EMAIL,
                            recipient_list=[vendor.user.email],
                            fail_silently=True,
                        )
                        
                        return Response({'message': response_msg})
                        
            except Exception as e:
                logger.error(f"Error processing vendor approval/rejection: {e}")
                return Response(
                    {'error': 'Failed to process vendor application.'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['get'])
    def profile(self, request, pk=None):
        """Get public vendor profile."""
        vendor = self.get_object()
        
        # Only show approved vendors publicly
        if vendor.user.role.id != Role.VENDOR:
            return Response(
                {'error': 'Vendor not found or not approved.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = VendorProfileSerializer(vendor)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def stats(self, request, pk=None):
        """Get vendor statistics (Admin or vendor owner)."""
        vendor = self.get_object()
        
        # Basic vendor info
        stats = {
            'vendor_info': {
                'company_name': vendor.company_name,
                'brand': vendor.brand,
                'is_approved': vendor.user.role.id == Role.VENDOR,
                'application_date': vendor.user.date_joined,
                'status': 'Approved' if vendor.user.role.id == Role.VENDOR else 'Pending'
            }
        }
        
        # Only show detailed stats if vendor is approved
        if vendor.user.role.id == Role.VENDOR:
            # Account age
            account_age = timezone.now() - vendor.user.date_joined
            stats['account_info'] = {
                'days_since_joined': account_age.days,
                'account_status': 'Active' if vendor.user.is_active else 'Inactive'
            }
            
            # Performance metrics
            stats['performance'] = {
                'profile_completion': self._calculate_profile_completion(vendor),
                'last_updated': vendor.user.last_login or vendor.user.date_joined
            }
            
            total_quotes = Quote.objects.filter(product__user=vendor.user).count()
            pending_quotes = Quote.objects.filter(product__user=vendor.user, status='pending').count()
            
            total_rentals = Rental.objects.filter(product__user=vendor.user).count()
            pending_rentals = Rental.objects.filter(product__user=vendor.user, status='pending').count()

            stats['enquiry_stats'] = {
                'total_quotes': total_quotes,
                'pending_quotes': pending_quotes,
                'total_rentals': total_rentals,
                'pending_rentals': pending_rentals,
                'total_enquiries': total_quotes + total_rentals
            }
            # Add product stats if Product model exists
            # from your_app.models import Product
            # stats['products'] = {
            #     'total_products': Product.objects.filter(vendor=vendor).count(),
            #     'active_products': Product.objects.filter(vendor=vendor, is_active=True).count(),
            #     'recent_products': Product.objects.filter(
            #         vendor=vendor,
            #         created_at__gte=timezone.now() - timezone.timedelta(days=30)
            #     ).count()
            # }
        
        return Response(stats)
    
    @action(detail=False, methods=['get'])
    def my_stats(self, request):
        """Get current user's vendor statistics."""
        try:
            vendor = Vendor.objects.select_related('user', 'user__role').get(user=request.user)
        except Vendor.DoesNotExist:
            return Response(
                {'error': "You don't have a vendor application."},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Use the same logic as the stats action
        return self.stats(request, pk=vendor.id)
    
    def _calculate_profile_completion(self, vendor):
        """Calculate profile completion percentage."""
        total_fields = 7  # Total important fields
        completed_fields = 0
        
        if vendor.company_name:
            completed_fields += 1
        if vendor.company_email:
            completed_fields += 1
        if vendor.company_address:
            completed_fields += 1
        if vendor.company_phone:
            completed_fields += 1
        if vendor.brand:
            completed_fields += 1
        if vendor.pcode:
            completed_fields += 1
        if vendor.gst_no:
            completed_fields += 1
            
        return round((completed_fields / total_fields) * 100, 2)


class MyVendorApplicationView(generics.RetrieveUpdateAPIView):
    """
    View for users to check their own vendor application status and update it.
    """
    serializer_class = VendorDetailSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_object(self):
        """Get current user's vendor application."""
        try:
            return Vendor.objects.select_related('user', 'user__role').get(user=self.request.user)
        except Vendor.DoesNotExist:
            from rest_framework.exceptions import NotFound
            raise NotFound("You don't have a vendor application.")
    
    def get_serializer_class(self):
        """Return appropriate serializer based on method."""
        if self.request.method in ['PUT', 'PATCH']:
            return VendorUpdateSerializer
        return VendorDetailSerializer
    
    def update(self, request, *args, **kwargs):
        """Update vendor application (only if not yet approved)."""
        vendor = self.get_object()
        
        # Don't allow updates if already approved
        if vendor.user.role.id == Role.VENDOR:
            return Response(
                {'error': 'Cannot update approved vendor application.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return super().update(request, *args, **kwargs)


class ApprovedVendorListView(generics.ListAPIView):
    """
    Public view to list all approved vendors with filtering and ordering
    handled directly within the view.
    """
    serializer_class = VendorProfileSerializer
    permission_classes = [permissions.AllowAny]
    
    # OrderingFilter is still used for sorting
    filter_backends = [OrderingFilter]
    ordering_fields = ['company_name', 'user__date_joined', 'product_count']
    ordering = ['-user__date_joined']

    def get_queryset(self):
        """
        Builds the queryset, annotates it, and applies filters from
        URL query parameters.
        """
        # Start with the base queryset
        queryset = Vendor.objects.select_related('user', 'user__role').filter(
            user__role__id=Role.VENDOR,
            user__is_active=True
        ).annotate(
             product_count=Count(
                'user__products', 
                filter=Q(user__products__is_active=True, user__products__status='approved')
            )
        ).filter(product_count__gt=0) 

        # --- Manual Filtering Logic ---
        params = self.request.query_params

        # Filter by brand (case-insensitive contains)
        if brand_query := params.get('brand__icontains'):
            queryset = queryset.filter(brand__icontains=brand_query)

        # Filter by minimum product count
        if min_products := params.get('product_count_min'):
            queryset = queryset.filter(product_count__gte=int(min_products))

        # Filter by maximum product count
        if max_products := params.get('product_count_max'):
            queryset = queryset.filter(product_count__lte=int(max_products))
        
        # Filter by date joined (after a certain date)
        if date_after := params.get('date_joined_after'):
            queryset = queryset.filter(user__date_joined__gte=date_after)

        # Filter by date joined (before a certain date)
        if date_before := params.get('date_joined_before'):
            queryset = queryset.filter(user__date_joined__lte=date_before)

        return queryset


class VendorStatsView(generics.RetrieveAPIView):
    """
    View for admins to get vendor statistics.
    """
    permission_classes = [IsAdmin]
    
    def get(self, request, *args, **kwargs):
        """Get vendor application statistics."""
        total_applications = Vendor.objects.count()
        approved_vendors = Vendor.objects.filter(user__role__id=Role.VENDOR).count()
        pending_applications = total_applications - approved_vendors
        
        # Recent applications (last 30 days)
        thirty_days_ago = timezone.now() - timezone.timedelta(days=30)
        recent_applications = Vendor.objects.filter(
            user__date_joined__gte=thirty_days_ago
        ).count()
        
        return Response({
            'total_applications': total_applications,
            'approved_vendors': approved_vendors,
            'pending_applications': pending_applications,
            'recent_applications': recent_applications,
        })
    
class MyVendorStatsView(generics.RetrieveAPIView):
    """
    View for individual vendors to get their own statistics.
    """
    permission_classes = [permissions.IsAuthenticated]
    
    def get_object(self):
        """Get current user's vendor application."""
        try:
            return Vendor.objects.select_related('user', 'user__role').get(user=self.request.user)
        except Vendor.DoesNotExist:
            from rest_framework.exceptions import NotFound
            raise NotFound("You don't have a vendor application.")
    
    def get(self, request, *args, **kwargs):
        """Get vendor's own statistics."""
        vendor = self.get_object()
        
        # Basic vendor info
        stats = {
            'vendor_info': {
                'company_name': vendor.company_name,
                'brand': vendor.brand,
                'is_approved': vendor.user.role.id == Role.VENDOR,
                'application_date': vendor.user.date_joined,
                'status': 'Approved' if vendor.user.role.id == Role.VENDOR else 'Pending'
            }
        }
        
        # Only show detailed stats if vendor is approved
        if vendor.user.role.id == Role.VENDOR:
            total_quotes = Quote.objects.filter(product__user=vendor.user).count()
            pending_quotes = Quote.objects.filter(product__user=vendor.user, status='pending').count()
            
            total_rentals = Rental.objects.filter(product__user=vendor.user).count()
            pending_rentals = Rental.objects.filter(product__user=vendor.user, status='pending').count()

            stats['enquiry_stats'] = {
                'total_quotes': total_quotes,
                'pending_quotes': pending_quotes,
                'total_rentals': total_rentals,
                'pending_rentals': pending_rentals,
                'total_enquiries': total_quotes + total_rentals
            }
            # You can add more vendor-specific stats here
            # For example, if you have Product model related to vendors:
            
            # Assuming you have a Product model with vendor foreign key
            # from your_app.models import Product
            # stats['products'] = {
            #     'total_products': Product.objects.filter(vendor=vendor).count(),
            #     'active_products': Product.objects.filter(vendor=vendor, is_active=True).count(),
            #     'recent_products': Product.objects.filter(
            #         vendor=vendor,
            #         created_at__gte=timezone.now() - timezone.timedelta(days=30)
            #     ).count()
            # }
            
            # If you have Order model:
            # from your_app.models import Order
            # stats['orders'] = {
            #     'total_orders': Order.objects.filter(vendor=vendor).count(),
            #     'pending_orders': Order.objects.filter(vendor=vendor, status='pending').count(),
            #     'completed_orders': Order.objects.filter(vendor=vendor, status='completed').count(),
            #     'recent_orders': Order.objects.filter(
            #         vendor=vendor,
            #         created_at__gte=timezone.now() - timezone.timedelta(days=30)
            #     ).count()
            # }
            
            # Account age
            account_age = timezone.now() - vendor.user.date_joined
            stats['account_info'] = {
                'days_since_joined': account_age.days,
                'account_status': 'Active' if vendor.user.is_active else 'Inactive'
            }
            
            # Performance metrics (example)
            stats['performance'] = {
                'profile_completion': self._calculate_profile_completion(vendor),
                'last_updated': vendor.user.last_login or vendor.user.date_joined
            }
        
        return Response(stats)
    
    def _calculate_profile_completion(self, vendor):
        """Calculate profile completion percentage."""
        total_fields = 7  # Total important fields
        completed_fields = 0
        
        if vendor.company_name:
            completed_fields += 1
        if vendor.company_email:
            completed_fields += 1
        if vendor.company_address:
            completed_fields += 1
        if vendor.company_phone:
            completed_fields += 1
        if vendor.brand:
            completed_fields += 1
        if vendor.pcode:
            completed_fields += 1
        if vendor.gst_no:
            completed_fields += 1
            
        return round((completed_fields / total_fields) * 100, 2)

class VendorDashboardView(generics.RetrieveAPIView):
    """
    Comprehensive dashboard view for vendors with all relevant information.
    """
    permission_classes = [permissions.IsAuthenticated]
    
    def get_object(self):
        """Get current user's vendor application."""
        try:
            return Vendor.objects.select_related('user', 'user__role').get(user=self.request.user)
        except Vendor.DoesNotExist:
            from rest_framework.exceptions import NotFound
            raise NotFound("You don't have a vendor application.")
    
    def get(self, request, *args, **kwargs):
        """Get comprehensive vendor dashboard data."""
        vendor = self.get_object()
        
        # Use the detail serializer to get basic vendor info
        vendor_serializer = VendorDetailSerializer(vendor)
        
        # Get stats from MyVendorStatsView logic
        stats_view = MyVendorStatsView()
        stats_view.request = request
        stats_response = stats_view.get(request)
        
        # Get vendor's products
        vendor_products = self._get_vendor_products(request.user)
        
        # Combine vendor details with stats and products
        dashboard_data = {
            'vendor_details': vendor_serializer.data,
            'stats': stats_response.data,
            'products': vendor_products,
            # 'quick_actions': self._get_quick_actions(vendor),
            'notifications': self._get_vendor_notifications(vendor)
        }
        
        return Response(dashboard_data)
    
    def _get_vendor_products(self, user):
        """Get products belonging to this vendor."""
        
        # Filter products by user (vendor)
        products = Product.objects.filter(user=user).select_related('user')
        
        # You can add ordering, limiting, or additional filtering here
        # For example, to show only active products:
        # products = products.filter(is_active=True)
        
        # To limit the number of products shown on dashboard:
        # products = products[:10]  # Show only first 10 products
        
        # To order by creation date (newest first):
        # products = products.order_by('-created_at')
        
        serializer = ProductSerializer(products, many=True)
        return serializer.data
    
    # def _get_quick_actions(self, vendor):
    #     """Get available quick actions for the vendor."""
    #     actions = []
        
    #     if vendor.user.role.id == Role.VENDOR:
    #         actions.extend([
    #             {
    #                 'action': 'add_product',
    #                 'label': 'Add New Product',
    #                 'url': '/api/products/',
    #                 'method': 'POST'
    #             },
    #             {
    #                 'action': 'view_orders',
    #                 'label': 'View Orders',
    #                 'url': '/api/orders/',
    #                 'method': 'GET'
    #             },
    #             {
    #                 'action': 'view_all_products',
    #                 'label': 'View All Products',
    #                 'url': '/api/products/',
    #                 'method': 'GET'
    #             },
    #             {
    #                 'action': 'update_profile',
    #                 'label': 'Update Profile',
    #                 'url': '/api/vendors/my-application/',
    #                 'method': 'PATCH'
    #             }
    #         ])
    #     else:
    #         actions.append({
    #             'action': 'update_application',
    #             'label': 'Update Application',
    #             'url': '/api/vendors/my-application/',
    #             'method': 'PATCH'
    #         })
        
    #     return actions
    
    def _get_vendor_notifications(self, vendor):
        """Get relevant notifications for the vendor."""
        notifications = []
        
        # Profile completion notification
        if vendor.user.role.id == Role.VENDOR:
            completion_percentage = self._calculate_profile_completion(vendor)
            if completion_percentage < 100:
                notifications.append({
                    'type': 'warning',
                    'message': f'Your profile is {completion_percentage}% complete. Complete your profile to improve visibility.',
                    'action': 'update_profile'
                })
            
            # Check if vendor has no products
            product_count = Product.objects.filter(user=vendor.user).count()
            if product_count == 0:
                notifications.append({
                    'type': 'info',
                    'message': 'You haven\'t added any products yet. Add your first product to start selling!',
                    'action': 'add_product'
                })
        else:
            notifications.append({
                'type': 'info',
                'message': 'Your vendor application is pending approval. You will be notified once it is reviewed.',
                'action': None
            })
        
        return notifications
    
    def _calculate_profile_completion(self, vendor):
        """Calculate profile completion percentage."""
        total_fields = 7
        completed_fields = 0
        
        if vendor.company_name:
            completed_fields += 1
        if vendor.company_email:
            completed_fields += 1
        if vendor.company_address:
            completed_fields += 1
        if vendor.company_phone:
            completed_fields += 1
        if vendor.brand:
            completed_fields += 1
        if vendor.pcode:
            completed_fields += 1
        if vendor.gst_no:
            completed_fields += 1
            
        return round((completed_fields / total_fields) * 100, 2)
    
class VendorNotificationListView(generics.ListAPIView):
    """
    A dedicated endpoint to list all aggregated event notifications
    for the currently authenticated vendor.
    """
    permission_classes = [permissions.IsAuthenticated]
    # We don't define a serializer_class because we are building the response manually.

    def list(self, request, *args, **kwargs):
        """
        Overrides the default list method to aggregate data from multiple models.
        """
        try:
            vendor = Vendor.objects.get(user=request.user)
        except Vendor.DoesNotExist:
            return Response({"error": "No vendor profile found for this user."}, status=status.HTTP_404_NOT_FOUND)

        notifications = []
        vendor_user = request.user
        since_date = timezone.now() - timezone.timedelta(days=30) # Look back 30 days

        # 1. Fetch new quote requests
        quote_requests = Quote.objects.filter(product__user=vendor_user, created_at__gte=since_date)
        for quote in quote_requests:
            notifications.append({
                'type': 'new_quote',
                'message': f"You have a new quote request for '{quote.product.name}' from user {quote.user.username}.",
                'timestamp': quote.created_at,
                'related_object': {'product_id': quote.product.id, 'quote_id': quote.id}
            })

        # 2. Fetch new rental requests
        rental_requests = Rental.objects.filter(product__user=vendor_user, created_at__gte=since_date)
        for rental in rental_requests:
            notifications.append({
                'type': 'new_rental',
                'message': f"You have a new rental request for '{rental.product.name}' from user {rental.user.username}.",
                'timestamp': rental.created_at,
                'related_object': {'product_id': rental.product.id, 'rental_id': rental.id}
            })

        # 3. Fetch product status changes (approved/rejected)
        product_status_updates = Product.objects.filter(user=vendor_user, status__in=['approved', 'rejected'], updated_at__gte=since_date)
        for product in product_status_updates:
            if product.status == 'approved':
                message = f"Congratulations! Your product '{product.name}' has been approved."
                notif_type = 'product_approved'
            else:
                message = f"Your product '{product.name}' was rejected. Reason: {product.rejection_reason or 'Not specified'}."
                notif_type = 'product_rejected'
            
            notifications.append({
                'type': notif_type,
                'message': message,
                'timestamp': product.updated_at,
                'related_object': {'product_id': product.id}
            })

        # 4. Fetch low stock warnings
        LOW_STOCK_THRESHOLD = 5
        low_stock_products = Product.objects.filter(user=vendor_user, is_active=True, stock_quantity__gt=0, stock_quantity__lte=LOW_STOCK_THRESHOLD)
        for product in low_stock_products:
             notifications.append({
                'type': 'low_stock',
                'message': f"Warning: Stock is low for '{product.name}'. Only {product.stock_quantity} left.",
                'timestamp': product.updated_at,
                'related_object': {'product_id': product.id}
            })
            
        # Sort all aggregated notifications by timestamp, newest first
        sorted_notifications = sorted(notifications, key=lambda x: x['timestamp'], reverse=True)
        
        return Response(sorted_notifications)
    
class TrainingRegistrationViewSet(viewsets.ModelViewSet):
    """
    API endpoint for training registrations.
    - Anyone can CREATE a registration.
    - Only Admins can LIST, RETRIEVE, UPDATE, or DESTROY registrations.
    """
    queryset = TrainingRegistration.objects.all().order_by('-submitted_at')
    serializer_class = TrainingRegistrationSerializer
    
    # --- ADD THIS FOR FILTERING, SEARCHING, AND SORTING ---
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['training_name']  # e.g., /training-registrations/?training_name=Forklift
    search_fields = ['full_name', 'company_name', 'email', 'phone', 'training_name']
    ordering_fields = ['submitted_at', 'training_name', 'full_name']

    def get_permissions(self):
        """
        Instantiates and returns the list of permissions that this view requires.
        """
        if self.action == 'create':
            # Allow anyone to submit the form
            return [permissions.AllowAny()]
        # For all other actions (list, retrieve, etc.), require admin user
        return [permissions.IsAdminUser()]

    def perform_create(self, serializer):
        """
        Save the training registration and send confirmation/notification emails.
        """
        instance = serializer.save()
        
        # Send confirmation email to the registrant
        try:
            send_mail(
                subject=f"Training Registration Confirmation - {instance.training_name}",
                message=(
                    f"Dear {instance.full_name},\n\n"
                    f"Thank you for registering for our '{instance.training_name}' training program.\n"
                    f"We have received your details and will get in touch with you shortly.\n\n"
                    f"Here are your submitted details:\n"
                    f"Full Name: {instance.full_name}\n"
                    f"Company Name: {instance.company_name}\n"
                    f"Phone: {instance.phone}\n"
                    f"Email: {instance.email}\n"
                    f"Message: {instance.message or 'N/A'}\n\n"
                    f"Best regards,\nThe MHE Bazar Team"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[instance.email],
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send training registration confirmation email to {instance.email}: {e}")

        # Send notification email to the admin
        try:
            send_mail(
                subject=f"New Training Registration - {instance.training_name}",
                message=(
                    f"A new training registration has been submitted.\n\n"
                    f"Training Name: {instance.training_name}\n"
                    f"Full Name: {instance.full_name}\n"
                    f"Company Name: {instance.company_name}\n"
                    f"Phone: {instance.phone}\n"
                    f"Email: {instance.email}\n"
                    f"Message: {instance.message or 'N/A'}\n"
                    f"Submitted At: {instance.submitted_at}\n"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[settings.ADMIN_EMAIL], # Or a specific training admin email
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send new training registration notification email to admin: {e}")

# New ViewSet for Newsletter Subscriptions
class NewsletterSubscriptionViewSet(viewsets.ModelViewSet):
    """
    API endpoint for newsletter subscriptions.
    - Anyone can CREATE a subscription.
    - Only Admins can LIST, RETRIEVE, or DESTROY subscriptions.
    """
    queryset = NewsletterSubscription.objects.all().order_by('-subscribed_at')
    serializer_class = NewsletterSubscriptionSerializer

    # --- ADD THIS FOR SEARCHING AND SORTING ---
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['email'] # e.g., /newsletter-subscriptions/?search=example.com
    ordering_fields = ['subscribed_at', 'email']

    def get_permissions(self):
        """
        Set permissions: Allow anyone to create, but require admin for other actions.
        """
        if self.action == 'create':
            return [permissions.AllowAny()]
        return [permissions.IsAdminUser()]

    def create(self, request, *args, **kwargs):
        """
        Handle subscription creation, ensuring unique emails and sending confirmation.
        """
        # ... your existing create and perform_create logic remains unchanged ...
        email = request.data.get('email')
        if not email:
            return Response({'detail': 'Email is required.'}, status=status.HTTP_400_BAD_REQUEST)

        if NewsletterSubscription.objects.filter(email=email).exists():
            return Response({'detail': 'This email is already subscribed.'}, status=status.HTTP_400_BAD_REQUEST)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        """
        Save the newsletter subscription and send confirmation/notification emails.
        """
        instance = serializer.save()

        # Send confirmation email to the subscriber
        try:
            send_mail(
                subject="Newsletter Subscription Confirmation",
                message=(
                    f"Dear Subscriber,\n\n"
                    f"Thank you for subscribing to our newsletter! You'll now receive updates on our latest products, offers, and news.\n\n"
                    f"If you wish to unsubscribe at any time, please contact us.\n\n"
                    f"Best regards,\nThe MHE Bazar Team"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[instance.email],
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send newsletter confirmation email to {instance.email}: {e}")

        # Send notification email to the admin
        try:
            send_mail(
                subject="New Newsletter Subscriber",
                message=(
                    f"A new email has subscribed to the newsletter:\n\n"
                    f"Email: {instance.email}\n"
                    f"Subscribed At: {instance.subscribed_at}\n"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[settings.ADMIN_EMAIL], # Or a specific marketing admin email
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Failed to send new newsletter subscriber notification email to admin: {e}")

class AdminDashboardSummaryView(APIView):
    """
    Consolidated endpoint to fetch all admin dashboard data.
    Fixes the 500 error by passing request context to serializers.
    """
    permission_classes = [permissions.IsAdminUser]
    # authentication_classes is usually set globally, but add if needed
    # authentication_classes = [JWTAuthentication]

    def get(self, request, *args, **kwargs):
        try:
            # 1. Main Stat Counters
            stats_data = {
                "productQuotes": Quote.objects.count(),
                "directBuys": Order.objects.count(),
                "rentals": Rental.objects.count(),
                "trainingRequests": TrainingRegistration.objects.count(),
                "contactRequests": ContactForm.objects.count(),
            }
            
            # 2. Vendor Aggregates
            total_v = Vendor.objects.count()
            approved_v = Vendor.objects.filter(user__role__id=Role.VENDOR).count()
            vendor_stats = {
                "total_applications": total_v,
                "approved_vendors": approved_v,
                "pending_applications": total_v - approved_v,
            }

           
            serializer_context = {'request': request}

            # 4. Pending Vendor List
            pending_vendors_qs = Vendor.objects.select_related('user').filter(
                user__role__id=Role.USER  
            )
            vendor_apps_data = VendorListSerializer(
                pending_vendors_qs, 
                many=True, 
                context=serializer_context
            ).data

            # 5. Pending Product List
            pending_products_qs = Product.objects.select_related('user').filter(
                is_active=False,
                status='pending'
            )
            pending_products_data = ProductSerializer(
                pending_products_qs, 
                many=True, 
                context=serializer_context
            ).data

            return Response({
                "stats": stats_data,
                "vendorStats": vendor_stats,
                "vendorApps": vendor_apps_data,
                "pendingProducts": pending_products_data
            }, status=status.HTTP_200_OK)

        except Exception as e:
           
            import traceback
            print("--- Dashboard Summary Error ---")
            traceback.print_exc() 
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
            

#tracking the user that what vendor they cliked
class VendorContactLogViewSet(viewsets.ViewSet):
    """
    Endpoint: POST /api/track-vendor-click/
    Body: { "vendor_id": 123 }
    Logic: Appends 123 to the user's list of clicked vendors.
    """
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request):
        vendor_id = request.data.get('vendor_id')
        
        if not vendor_id:
            return Response({'error': 'Vendor ID is required'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Get or Create the single log entry for this user
        log, created = VendorContactLog.objects.get_or_create(user=request.user)

        # 2. Check if this vendor_id is already in the array
        # We ensure vendor_id is treated as an integer
        try:
            v_id = int(vendor_id)
        except ValueError:
            return Response({'error': 'Invalid ID'}, status=status.HTTP_400_BAD_REQUEST)

        # 3. Append only if not already present (Prevent duplicates)
        if v_id not in log.vendor_ids:
            log.vendor_ids.append(v_id)
            log.save()
            message = "Vendor added to history"
        else:
            message = "Vendor already in history"

        return Response({
            'success': True, 
            'message': message,
            'vendor_ids': log.vendor_ids
        }, status=status.HTTP_200_OK)  

class AdminVendorTrackingViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Endpoint: GET /api/admin/vendor-tracking/
    Used by: Admin Panel -> VendorTrackingTable component
    """
    # select_related('user') optimizes the query so it doesn't hit the DB for every row
    queryset = VendorContactLog.objects.select_related('user').all().order_by('-updated_at')
    serializer_class = VendorContactLogAdminSerializer
    permission_classes = [IsAdmin] # Strict security: Only Admins can view this  



#whatsapp click tracking 
FILE_PATH = "whatsapp_clicks.json"

def safe_write(data):
    temp_path = FILE_PATH + ".tmp"
    with open(temp_path, 'w') as f:
        json.dump(data, f, indent=2)
    os.replace(temp_path, FILE_PATH)

# Robust IP Catcher designed for AWS Load Balancers and Proxies
def get_client_ip(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    x_real_ip = request.META.get('HTTP_X_REAL_IP')
    
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0].strip()
    elif x_real_ip:
        ip = x_real_ip.strip()
    else:
        ip = request.META.get('REMOTE_ADDR', '').strip()
        
    # Remove port numbers if AWS attaches them
    if ip and ':' in ip and ip.count(':') == 1: 
        ip = ip.split(':')[0]
        
    return ip

@api_view(['POST', 'GET'])
@permission_classes([AllowAny])
def track_whatsapp_clicks(request):
    # 1. Ensure file exists with the complete structure
    if not os.path.exists(FILE_PATH):
        safe_write({"count": 0, "users": [], "ips": [], "daily_counts": {}})

    # 2. Read safely
    try:
        with open(FILE_PATH, 'r') as f:
            data = json.load(f)
    except Exception:
        data = {"count": 0, "users": [], "ips": [], "daily_counts": {}}

    # 3. Handle legacy JSON files (upgrades old files automatically)
    if "daily_counts" not in data:
        data["daily_counts"] = {}
    if "ips" not in data:
        data["ips"] = []

    # 4. GET Request: Return data for the frontend graph
    if request.method == 'GET':
        return Response({
            "count": data["count"],
            "daily_counts": data["daily_counts"]
        })

    # 5. POST Request: Handle new clicks
    if request.method == 'POST':
        user_ip = get_client_ip(request)
        user_id = request.data.get('userId')

        if not user_id:
            return Response({"error": "User ID is missing"}, status=400)

        is_new_user = False
        today_date = datetime.now().strftime('%Y-%m-%d')

        # Check if we have seen this IP or this ID before
        is_known_ip = (user_ip in data["ips"]) if user_ip else False
        is_known_user = (user_id in data["users"])
        
        # Only count if BOTH the IP and the LocalStorage ID are brand new
        if not is_known_ip and not is_known_user:
            
            # Save the new details to block future duplicates
            if user_ip:
                data["ips"].append(user_ip)
            if user_id not in data["users"]:
                data["users"].append(user_id)
            
            data["count"] += 1
            is_new_user = True
            
            # Add to the date graph data
            if today_date in data["daily_counts"]:
                data["daily_counts"][today_date] += 1
            else:
                data["daily_counts"][today_date] = 1

            # Save to file
            safe_write(data)

        return Response({
            "success": True,
            "count": data["count"],
            "isNewUser": is_new_user
        }, status=200)
    
 