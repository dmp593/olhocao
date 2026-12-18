import logging

from django.contrib import messages
from django.db import connection
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from PIL import Image

from olhocao.integrations.toconline import TocOnlineRateLimited, download_verified_sales_document

logger = logging.getLogger(__name__)


def private_image_response(field_file):
    """Stream an authorized image with a media type verified from its contents."""
    if not field_file:
        raise Http404
    try:
        image_file = field_file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc

    try:
        with Image.open(image_file) as image:
            content_type = image.get_format_mimetype()
        if (
            not content_type
            or not content_type.startswith("image/")
            or content_type == "image/svg+xml"
        ):
            raise Http404
        image_file.seek(0)
    except (Http404, OSError, Image.DecompressionBombError) as exc:
        image_file.close()
        raise Http404 from exc
    return FileResponse(
        image_file,
        content_type=content_type,
        filename="photo",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


def fiscal_document_pdf_response(request, client, document_id, identity, *, filename):
    return HttpResponse(
        download_verified_sales_document(client, document_id, identity),
        content_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": content_disposition_header(
                request.GET.get("download") == "1", filename
            ),
        },
    )


def fiscal_document_pdf_unavailable(request, error, destination, **url_kwargs):
    if isinstance(error, TocOnlineRateLimited):
        messages.warning(
            request,
            _(
                "The document service is temporarily busy. "
                "Please try downloading the PDF again later."
            ),
        )
    else:
        logger.warning("Could not retrieve fiscal PDF", extra={"error_type": type(error).__name__})
        messages.error(request, _("Could not retrieve the PDF document."))
    response = redirect(destination, **url_kwargs)
    response["Cache-Control"] = "private, no-store"
    return response


@require_GET
@never_cache
def liveness(request):
    return JsonResponse({"status": "ok"})


@require_GET
@never_cache
def readiness(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})
