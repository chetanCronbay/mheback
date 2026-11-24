"""Serving uploaded media from Django (until the web server or a CDN serves /media/)."""
from django.conf import settings
from django.views.static import serve


def serve_media(request, path):
    """An uploaded file with long-lived caching. `serve` answers conditional requests (304)
    and refuses paths outside MEDIA_ROOT."""
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    response["Cache-Control"] = f"public, max-age={settings.MEDIA_CACHE_SECONDS}"
    response["X-Content-Type-Options"] = "nosniff"  # never let a browser run an upload as another type
    return response
