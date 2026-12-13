"""Authenticated image serving for original photographs and derivatives."""

import mimetypes

from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET
from django.views.decorators.vary import vary_on_cookie

from .models import GroupMember, PhotoSubmission
from .utils.images import (
    ImageDerivativeError,
    ImageSourceError,
    UnknownImageVariant,
    open_derivative,
    open_original,
)


def _member(request):
    return get_object_or_404(GroupMember, user=request.user)


def _group_photo(request, photo_id):
    member = _member(request)
    return get_object_or_404(
        PhotoSubmission.objects.filter(group_id=member.group_id).exclude(image=""),
        pk=photo_id,
    )


def _send(source, variant):
    try:
        image_file, _ = open_derivative(source, variant)
    except (ImageDerivativeError, UnknownImageVariant) as exc:
        raise Http404("Photograph unavailable") from exc
    return FileResponse(image_file, content_type="image/jpeg")


@login_required(login_url="login")
@require_GET
@cache_control(private=True, max_age=3600)
@vary_on_cookie
def photo_image(request, photo_id, variant):
    """Serve a named derivative for a photo in the reader's group."""

    return _send(_group_photo(request, photo_id).image, variant)


@login_required(login_url="login")
@require_GET
@cache_control(private=True, max_age=3600)
@vary_on_cookie
def original_image(request, photo_id):
    """Stream the untouched source file for a photo in the reader's group."""

    photo = _group_photo(request, photo_id)
    try:
        source = open_original(photo.image)
    except ImageSourceError as exc:
        raise Http404("Photograph unavailable") from exc
    content_type = mimetypes.guess_type(photo.image.name)[0] or "application/octet-stream"
    return FileResponse(source, content_type=content_type)


