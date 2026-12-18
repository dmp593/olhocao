import json
from hashlib import sha256

from django.db import connection, transaction
from django.db.models import F
from django.http import Http404, JsonResponse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.views import View

from frontoffice.models import HomeSlide, HomeSlideKind, SiteSettings
from olhocao.mixins import StaffRequiredMixin


def slides_in_order(kind):
    return HomeSlide.objects.filter(kind=kind).order_by("order", "pk")


def order_revision(slides):
    snapshot = [[s.pk, s.order, s.is_active, s.updated_at.isoformat()] for s in slides]
    return sha256(json.dumps(snapshot).encode()).hexdigest()


def lock_slide_edits():
    # The settings row provides a stable lock even when a carousel has no slides.
    settings_row = SiteSettings.objects.filter(pk=1)
    if connection.features.has_select_for_update:
        settings_row.select_for_update().values_list("pk", flat=True).get()
    else:
        # SQLite acquires its write lock before reading either carousel.
        settings_row.update(updated_at=F("updated_at"))


def write_slide_positions(slides, actor):
    changed = []
    now = timezone.now()
    for position, slide in enumerate(slides, start=1):
        if slide.order != position:
            slide.order = position
            slide.updated_by = actor
            slide.updated_at = now
            changed.append(slide)
    HomeSlide.objects.bulk_update(changed, ("order", "updated_at", "updated_by"))
    return changed


def save_slide_form(form, actor, previous_kind=None):
    slide = form.save(commit=False)
    destination = list(slides_in_order(slide.kind).exclude(pk=slide.pk))
    slide.order = min(max(slide.order, 1), len(destination) + 1)
    slide.updated_by = actor
    slide.save()
    form.save_m2m()

    destination.insert(slide.order - 1, slide)
    write_slide_positions(destination, actor)
    if previous_kind is not None and previous_kind != slide.kind:
        write_slide_positions(slides_in_order(previous_kind), actor)
    return slide


class HomeSlideOrderView(StaffRequiredMixin, View):
    http_method_names = ("post",)

    def post(self, request, kind):
        if kind not in HomeSlideKind.values:
            raise Http404
        invalid = {"error": _("Invalid slide order.")}
        try:
            payload = json.loads(request.body)
            ids = payload["slide_ids"]
            revision = payload["revision"]
        except (json.JSONDecodeError, KeyError, TypeError, UnicodeDecodeError):
            return JsonResponse(invalid, status=400)
        if (
            not isinstance(revision, str)
            or len(revision) != 64
            or not isinstance(ids, list)
            or any(type(pk) is not int or pk < 1 for pk in ids)
            or len(set(ids)) != len(ids)
        ):
            return JsonResponse(invalid, status=400)

        with transaction.atomic():
            lock_slide_edits()
            slides = list(slides_in_order(kind).select_for_update())
            if revision != order_revision(slides):
                return JsonResponse(
                    {"error": _("The carousel changed. Reload the page before reordering.")},
                    status=409,
                )
            indexed = {slide.pk: slide for slide in slides}
            if set(ids) != indexed.keys():
                return JsonResponse(invalid, status=400)
            ordered = [indexed[pk] for pk in ids]
            changed = write_slide_positions(ordered, request.user)
            return JsonResponse(
                {
                    "revision": order_revision(ordered),
                    "changes": {
                        s.pk: {
                            "updated_at": s.updated_at.isoformat(),
                            "date": formats.date_format(timezone.localtime(s.updated_at), "j M Y"),
                            "editor": request.user.get_full_name() or request.user.username,
                        }
                        for s in changed
                    },
                }
            )
