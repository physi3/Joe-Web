from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.auth.decorators import login_required
from django.templatetags.static import static
from django.utils import timezone
from django.core.files.storage import default_storage
from django.core.files.base import File
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.core import signing
from django.db import IntegrityError, transaction

from .models import GroupMember, PhotoSubmission, WeeklyDispatch, WeeklyDispatchEntry

from datetime import date as _date, timedelta
from PIL.ExifTags import GPSTAGS
from django.conf import settings
from uuid import uuid4
import os
from decimal import Decimal
from datetime import datetime
from PIL import Image, ExifTags
import calendar
from datetime import date, timedelta
import json


from .utils.geocoding import dms_to_decimal, readable_from_decimal
from .utils.images import variant_url
from .utils.photo_metadata import read_photo_metadata


BULK_TOKEN_MAX_AGE = 60 * 60
BULK_MAX_FILES = 50

@login_required(login_url="login")
def index(request):
    """Redirect to today's photo-of-the-day page."""
    today = timezone.now().date()
    return day(request, today.year, today.month, today.day)

@login_required(login_url="login")
def day(request, year: int, month: int, day: int):
    """Render the photo-of-the-day page for a specific date.

    URL captures `year`, `month`, `day` as integers.
    The current user's group is looked up via `GroupMember`.
    """
    try:
        group = GroupMember.objects.get(user=request.user).group
    except GroupMember.DoesNotExist:
        # If the user has no group, redirect to a sensible page (home)
        return redirect("/")

    try:
        requested_day = _date(int(year), int(month), int(day))
    except ValueError:
        # invalid date
        return redirect("/")

    # Fetch submissions for this group on the requested day
    submissions = (
        PhotoSubmission.objects.select_related("user")
        .filter(group=group, date=requested_day)
    )
    for submission in submissions:
        submission.image_url = variant_url(request, submission.pk, "display")

    # Build a simple list of location strings (prefer formatted_address)
    locations = []
    for s in submissions:
        loc = None
        fa = getattr(s, "formatted_address", None)
        if fa:
            loc = fa
        elif s.latitude and s.longitude:
            loc = f"{s.latitude}, {s.longitude}"
        if loc and loc not in locations:
            locations.append(loc)

    # Prepare members list pairing each group member with their submission (or None)
    # This ensures we render all three users even if they didn't submit.
    members = []
    sub_by_user = {}
    for s in submissions:
        uid = getattr(s, 'user_id', None) or (getattr(getattr(s, 'user', None), 'pk', None))
        if uid:
            sub_by_user[uid] = s

    members_qs = []
    if hasattr(group, 'members'):
        try:
            members_qs = group.members.all().select_related('user')
        except Exception:
            # Fallback: iterate without select_related
            members_qs = group.members.all()

    for gm in members_qs:
        uid = getattr(getattr(gm, 'user', None), 'pk', None)
        members.append({
            'member': gm,
            'submission': sub_by_user.get(uid),
        })

    # Archive listing: recent 7 days, starting no earlier than group creation.
    archive = []
    group_created_date = group.created_at.date()
    max_date = min(timezone.now().date(), max(requested_day + timedelta(days=3), group_created_date + timedelta(days=6)))  # Limit archive to 3 days after requested day
    for i in range(0, 7):
        d = max_date - timedelta(days=i)
        if d < group_created_date:
            continue
        archive.append({
            "label": d.strftime("%d %b %Y"),
            "url": f"/photooftheday/{d.year}/{d.month}/{d.day}/",
            "active": d == requested_day,
        })

    # Prev / Next URLs
    prev_date = requested_day - timedelta(days=1)
    next_date = requested_day + timedelta(days=1)
    prev_url = None
    next_url = None
    if requested_day > group_created_date:
        prev_url = f"/photooftheday/{prev_date.year}/{prev_date.month}/{prev_date.day}/"
    if requested_day < timezone.now().date():
        next_url = f"/photooftheday/{next_date.year}/{next_date.month}/{next_date.day}/"

    # Day number relative to group's creation date if available
    day_number = None
    try:
        created = group.created_at.date()
        day_number = (requested_day - created).days + 1
        if day_number < 1:
            day_number = None
    except Exception:
        day_number = None

    upload_url = f"/photooftheday/{requested_day.year}/{requested_day.month}/{requested_day.day}/upload/"

    context = {
        "group": group,
        "day": requested_day,
        "today": timezone.now().date(),
        "submissions": submissions,
        "members": members,
        "locations": locations,
        "archive": archive,
        "prev_url": prev_url,
        "next_url": next_url,
        "day_number": day_number,
        "upload_url": upload_url,
        "active_page": "day",
    }

    return render(request, "photooftheday/day.html", context)

@login_required(login_url="login")
def this_week(request):
    start_of_week = timezone.now().date() - timedelta(days=timezone.now().date().weekday())
    return redirect(f"/photooftheday/week/{start_of_week.year}/{start_of_week.month}/{start_of_week.day}/")

@login_required(login_url="login")
def week(request, year: int, month: int, day: int):
    requested_week = _date(int(year), int(month), int(day))

    if requested_week.weekday() != 0:
        # If the requested date is not a Monday, redirect to the Monday of that week
        requested_week = requested_week - timedelta(days=requested_week.weekday())
        return redirect(f"/photooftheday/week/{requested_week.year}/{requested_week.month}/{requested_week.day}/")

    try:
        group = GroupMember.objects.get(user=request.user).group
        members = group.members.all().select_related('user')
    except GroupMember.DoesNotExist:
        return redirect("/")

    creation_week = group.created_at.date() - timedelta(days=group.created_at.date().weekday())
    week_number = (requested_week - creation_week).days // 7

    days_so_far = min(max((timezone.now().date() - requested_week).days, 0), 7)

    week_ready = days_so_far == 7

    print(group.members)

    weekly_dispatch = WeeklyDispatch.objects.filter(group=group, week_start=requested_week).first()
    if not weekly_dispatch:
        weekly_dispatch = WeeklyDispatch.objects.create(
            group=group,
            week_start=requested_week,
            week_number=week_number,
            editor=group.members.all()[week_number % group.members.count()] if group.members.exists() else None,
        )

        for i in range(7):
            day_date = requested_week + timedelta(days=i)
            submissions = PhotoSubmission.objects.filter(group=group, date=day_date)
            entry = WeeklyDispatchEntry.objects.create(
                weekly_dispatch=weekly_dispatch,
                date=day_date,
                member_order=[member.pk for member in members],
            )
            entry.save()
            
    else:
        print(f"WeeklyDispatch already exists for week starting {requested_week}: {weekly_dispatch}")

    start_day = max(requested_week,group.created_at.date())
    print(start_day)
    days = []
    for i in range(days_so_far):
        day_date = start_day + timedelta(days=i)
        
        if day_date > requested_week + timedelta(days=6):
            break
        submissions = PhotoSubmission.objects.filter(group=group, date=day_date)
        dispatch_entry = WeeklyDispatchEntry.objects.filter(weekly_dispatch=weekly_dispatch, date=day_date).first()
        if not dispatch_entry:
            dispatch_entry = WeeklyDispatchEntry.objects.create(
                weekly_dispatch=weekly_dispatch,
                date=day_date,
                member_order=[member.id for member in members],
            )
        day_members = [GroupMember.objects.get(id=memberpk) for memberpk in dispatch_entry.member_order]
        day_member_items = []
        for member in day_members:
            submission = submissions.filter(user=member.user).first()
            day_member_items.append({
                "member": member,
                "submission": submission,
                "image_url": variant_url(request, submission.pk, "large") if submission else "",
            })
        days.append({
            "id" : dispatch_entry.pk,
            "url": f"/photooftheday/{day_date.year}/{day_date.month}/{day_date.day}/",
            "date":day_date,
            "members": day_member_items,
            "layout" : dispatch_entry.layout,
            "caption": dispatch_entry.caption,
            "save_url" : f"/photooftheday/week/save/{dispatch_entry.pk}/", # Placeholder for future save URL if needed
        })

    with open("photooftheday"+static('photooftheday/data/layouts.json') , encoding="utf-8") as f:
        layouts = json.load(f)

    photo_count = sum(len([1 for member in day["members"] if member["submission"] is not None]) for day in days)
    place_count = len(set(member["submission"].cached_address.get("city") for day in days for member in day["members"] if member["submission"] is not None and member["submission"].cached_address.get("city") != "Unknown"))

    current_week_start = timezone.now().date() - timedelta(days=timezone.now().date().weekday())

    context = {
        "active_page": "week",
        "week_number": week_number,
        "week_start": requested_week,
        "week_end": requested_week + timedelta(days=6),
        "photo_count": photo_count,
        "day_count": len(days),
        "place_count": place_count,
        "prev_url": f"/photooftheday/week/{(requested_week - timedelta(days=7)).year}/{(requested_week - timedelta(days=7)).month}/{(requested_week - timedelta(days=7)).day}/" if requested_week > creation_week else None,
        "next_url": f"/photooftheday/week/{(requested_week + timedelta(days=7)).year}/{(requested_week + timedelta(days=7)).month}/{(requested_week + timedelta(days=7)).day}/" if requested_week < current_week_start   else None,
        "group": group,
        "days": days,
        "layouts": layouts,
        "editor" : weekly_dispatch.editor.name if weekly_dispatch.editor else "Unknown",
        "can_edit_dispatch" : weekly_dispatch.editor and weekly_dispatch.editor.user == request.user,
        "published" : weekly_dispatch.published,
        "publish_url": f"/photooftheday/week/publish/{weekly_dispatch.pk}/",
        "ready_for_publish" : week_ready,
    }

    return render(request, "photooftheday/week.html", context)

@login_required(login_url="login")
def publish_weekly_dispatch(request, dispatch_id):
    if request.method != "POST":
        return HttpResponse(status=405)

    try:
        member = GroupMember.objects.get(user=request.user)
    except GroupMember.DoesNotExist:
        return redirect("/")

    dispatch = get_object_or_404(WeeklyDispatch, pk=dispatch_id, group=member.group)
    if dispatch.editor and dispatch.editor != member:
        return HttpResponseForbidden()

    if not dispatch.published:
        dispatch.published = True
        dispatch.save(update_fields=["published"])

    week_start = dispatch.week_start

    week_number = dispatch.week_number
    members = dispatch.group.members.all()

    context = {
        "week_number": week_number,
        "week_start": week_start,
        "week_end": week_start + timedelta(days=6),
        "editor": dispatch.editor.name if dispatch.editor else "Unknown",
        "group": dispatch.group,
        "dispatch_url": request.build_absolute_uri(f"/photooftheday/week/{week_start.year}/{week_start.month}/{week_start.day}/"),
    }

    output = send_mail(
        subject=f"Photo of the Day: Weekly Dipatch for Week #{week_number}",
        message=f"The weekly dispatch for week #{week_number} is ready for viewing!",
        from_email="Photo of the Day <photooftheday@joemarriage.com>",
        recipient_list=[member.user.email for member in members if member.user.email],
        html_message=render_to_string("photooftheday/email/week_published.html", context),
    )

    return redirect(
        f"/photooftheday/week/{week_start.year}/{week_start.month}/{week_start.day}/"
    )

@login_required(login_url="login")
def save_weekly_setup(request, dispatch_entry_id):
    if request.method != "POST":
        return HttpResponse(status=405)  # Method Not Allowed

    weekly_dispatch_entry = WeeklyDispatchEntry.objects.filter(pk=dispatch_entry_id).first()
    if not weekly_dispatch_entry:
        return HttpResponse(status=404)  # Not Found

    body = json.loads(request.body)

    weekly_dispatch_entry.layout = body.get("layout", weekly_dispatch_entry.layout)
    weekly_dispatch_entry.member_order = body.get("member_order", weekly_dispatch_entry.member_order)
    

    if not isinstance(caption := body.get("caption", ""), str):
        return JsonResponse({"error": "Invalid caption"}, status=400)

    weekly_dispatch_entry.caption = caption.strip()

    weekly_dispatch_entry.save()

    return JsonResponse({"status": "success", "message": "Layout saved successfully."})

@login_required(login_url="login")
def calendar_this_month(request):
    today = timezone.now().date()
    return redirect(f"/photooftheday/calendar/{today.year}/{today.month}/")

@login_required(login_url="login")
def calendar_view(request, year:int, month_int:int):
    month = date(year, month_int, 1)
    today = timezone.now().date()

    try:
        group = GroupMember.objects.get(user=request.user).group
        members = group.members.all().select_related('user')
    except GroupMember.DoesNotExist:
        return redirect("/")

    # get monday of the creation week
    creation_week = group.created_at.date() - timedelta(days=group.created_at.date().weekday())

    weeks = []

    for dates in calendar.Calendar(firstweekday=0).monthdatescalendar(
        month.year, month.month
    ):
        week_start = dates[0]

        days = []
        for day in dates:
            days.append({
                "date": day,
                "url": f"/photooftheday/{day:%Y}/{day:%m}/{day:%d}/",
                "in_month": day.month == month.month,
                "is_today": day == today,
                "is_disabled": day < group.created_at.date() or day > today,
                "uploads": [
                    {
                        "name": member.name,
                        "colour": member.colour,
                        "uploaded": PhotoSubmission.objects.filter(
                            group=group, user=member.user, date=day).exists()
                    }
                    for i, member in enumerate(members)
                ],
            })

        weeks.append({
            "number": (week_start - creation_week).days // 7,
            "url": f"/photooftheday/week/{week_start:%Y}/{week_start:%m}/{week_start:%d}/",
            "days": days,
            "is_disabled": week_start < creation_week or week_start > today,
        })

    previous_month = (month - timedelta(days=1)).replace(day=1)
    next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)

    context = {
        "group": group,
        "month": month,
        "members": members,
        "weeks": weeks,
        "previous_month_url": f"/photooftheday/calendar/{previous_month:%Y}/{previous_month:%m}/" if month > creation_week else None,
        "next_month_url": f"/photooftheday/calendar/{next_month:%Y}/{next_month:%m}/" if next_month < today else None,
        "active_page": "calendar",
    }

    return render(request, "photooftheday/calendar.html", context)

@login_required(login_url="login") # type: ignore
def upload(request, year: int, month: int, day: int):
    try:
        requested_day = _date(int(year), int(month), int(day))
    except ValueError:
        return redirect("/")

    try:
        group = GroupMember.objects.get(user=request.user).group
    except GroupMember.DoesNotExist:
        return redirect("/")

    existing = PhotoSubmission.objects.filter(user=request.user, date=requested_day).first()

    if request.method == "GET":
        return render(request, "photooftheday/upload.html", {
            "day": requested_day,
            "existing": existing,
            "carto_api_key": settings.CARTO_API_KEY,
        })

    step = request.POST.get("step")

    context = {
        "day": requested_day,
        "existing": existing,
        "carto_api_key": settings.CARTO_API_KEY,
    }

    if step != "confirm":
        imgfile = request.FILES.get("image")
        if not imgfile:
            return render(request, "photooftheday/upload.html", {
                "error": "No image uploaded.",
                "day": requested_day,
                "existing": existing,
                "carto_api_key": settings.CARTO_API_KEY,
            })

        temp_name = f"photooftheday/temp/{uuid4().hex}_{os.path.basename(imgfile.name)}"
        saved_path = default_storage.save(temp_name, imgfile)

        context["temp_path"] = saved_path

        context["preview_url"] = default_storage.url(saved_path)

        if Image:
            try:
                with default_storage.open(saved_path, "rb") as f:
                    img = Image.open(f)

                    exif_data = img.getexif()

                    pretty_exif = {ExifTags.TAGS.get(key, key) : value for key, value in exif_data.items()}

                    if pretty_exif.get('DateTime'):
                        context["exif_timestamp"] = datetime.strptime(pretty_exif.get('DateTime'), "%Y:%m:%d %H:%M:%S") # type: ignore
                         

                    gps_info = exif_data.get_ifd(0x8825)

                    if gps_info:
                        gps = {
                            GPSTAGS.get(key, key): value
                            for key, value in gps_info.items()
                        }


                        context["exif_lat"] = dms_to_decimal(gps.get("GPSLatitude", (0, 0, 0)), gps.get("GPSLatitudeRef", "N"))
                        context["exif_lon"] = dms_to_decimal(gps.get("GPSLongitude", (0, 0, 0)), gps.get("GPSLongitudeRef", "E"))

            except Exception:
                pass


        return render(request, "photooftheday/upload.html", context)

    # Confirm and save
    if step == "confirm":
        temp_path = request.POST.get("temp_path")
        caption = request.POST.get("caption", "")
        t_val = request.POST.get("time")
        lat_val = request.POST.get("latitude")
        lon_val = request.POST.get("longitude")

        print(f"Confirming upload: temp_path={temp_path}, caption={caption}, time={t_val}, lat={lat_val}, lon={lon_val}")

        latitude = None
        longitude = None
        try:
            if lat_val:
                latitude = Decimal(lat_val)
            if lon_val:
                longitude = Decimal(lon_val)
        except Exception:
            latitude = longitude = None

        try:
            with default_storage.open(temp_path, 'rb') as f:
                django_file = File(f)
                if existing:
                    obj = existing
                    obj.image.save(os.path.basename(temp_path), django_file, save=False)
                else:
                    obj = PhotoSubmission(group=group, user=request.user)
                    obj.image.save(os.path.basename(temp_path), django_file, save=False)

                obj.caption = caption
                obj.time = t_val

                if latitude is not None:
                    obj.latitude = latitude
                if longitude is not None:
                    obj.longitude = longitude

                obj.date = requested_day
                obj.save()

            try:
                default_storage.delete(temp_path)
            except Exception:
                pass

            return redirect(f"/photooftheday/{requested_day.year}/{requested_day.month}/{requested_day.day}/")
        except Exception as e:
            print(f"Error saving submission: {e}")
            return render(request, "photooftheday/upload.html", {"error": "Failed to save submission.", "day": requested_day, "existing": existing})


def _bulk_location_label(location, latitude, longitude):
    if location:
        parts = [location.get("name"), location.get("city"), location.get("country")]
        return ", ".join(part for part in parts if part) or "Location found"
    if latitude != "" and longitude != "":
        return f"{latitude}, {longitude}"
    return "No location found"


def _bulk_prepare_items(items, existing_dates=None):
    """Add display-only conflict/status data to bulk item dictionaries."""
    existing_dates = existing_dates or set()
    counts = {}
    for item in items:
        if item.get("date"):
            counts[item["date"]] = counts.get(item["date"], 0) + 1

    for item in items:
        statuses = list(item.get("statuses", []))
        item["existing"] = item.get("date") in existing_dates if item.get("date") else False
        if item.get("date") and counts.get(item["date"], 0) > 1:
            if "duplicate" not in statuses:
                statuses.append("duplicate")
        if item["existing"] and "existing" not in statuses:
            statuses.append("existing")
        if not item.get("date") and "missing_date" not in statuses:
            statuses.append("missing_date")
        item["statuses"] = statuses
        item["location_label"] = _bulk_location_label(
            item.get("location"), item.get("latitude", ""), item.get("longitude", "")
        )
        item["blocking"] = any(status in {"missing_date", "duplicate", "invalid"} for status in statuses)
        item["status_label"] = (
            "Date conflict in this batch" if "duplicate" in statuses else
            "Existing photo will be replaced" if "existing" in statuses else
            "Could not read this image" if "invalid" in statuses else
            "Capture date required" if "missing_date" in statuses else
            "Ready"
        )
    return items


def _bulk_context(request, group, items=None, token="", error=""):
    existing_dates = set(
        PhotoSubmission.objects.filter(user=request.user).values_list("date", flat=True)
    )
    prepared = _bulk_prepare_items(items or [], {day.isoformat() for day in existing_dates})
    return {
        "carto_api_key": settings.CARTO_API_KEY,
        "group": group,
        "bulk_items": prepared,
        "bulk_items_json": json.dumps([
            {key: value for key, value in item.items() if key not in {"location_label", "blocking", "status_label", "statuses"}}
            for item in prepared
        ]),
        "bulk_token": token,
        "error": error,
        "has_existing_conflicts": any(item.get("existing") for item in prepared),
    }


@login_required(login_url="login")
def bulk_upload(request):
    try:
        group = GroupMember.objects.get(user=request.user).group
    except GroupMember.DoesNotExist:
        return redirect("/")

    if request.method == "GET":
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group))

    action = request.POST.get("action", "inspect")
    if action == "inspect":
        files = request.FILES.getlist("images")
        if not files:
            return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, error="Choose at least one image."))
        if len(files) > BULK_MAX_FILES:
            return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, error=f"Choose no more than {BULK_MAX_FILES} images at a time."))

        items = []
        paths = []
        for uploaded in files:
            filename = os.path.basename(uploaded.name or "image")
            temp_path = f"photooftheday/bulk-temp/{uuid4().hex}_{filename}"
            item = {
                "path": "",
                "filename": filename,
                "preview_url": "",
                "date": "",
                "time": "",
                "latitude": "",
                "longitude": "",
                "location": None,
                "caption": "",
                "warnings": [],
                "statuses": [],
            }
            try:
                saved_path = default_storage.save(temp_path, uploaded)
                with default_storage.open(saved_path, "rb") as source:
                    image = Image.open(source)
                    image.verify()
                with default_storage.open(saved_path, "rb") as source:
                    metadata = read_photo_metadata(Image.open(source))
                item.update(metadata)
                item["path"] = saved_path
                item["preview_url"] = default_storage.url(saved_path)
                paths.append(saved_path)
            except Exception:
                item["statuses"] = ["invalid"]
                item["warnings"] = ["This file could not be read as an image"]
                try:
                    default_storage.delete(saved_path)
                except Exception:
                    pass
            items.append(item)

        token = signing.dumps({"user_id": request.user.pk, "paths": paths})
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, items, token))

    if action != "save":
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, error="Invalid upload request."))

    try:
        signed = signing.loads(request.POST.get("bulk_token", ""), max_age=BULK_TOKEN_MAX_AGE)
        if signed.get("user_id") != request.user.pk:
            raise signing.BadSignature
        allowed_paths = set(signed.get("paths", []))
        submitted = json.loads(request.POST.get("bulk_items", "[]"))
        if not isinstance(submitted, list) or not submitted:
            raise ValueError("Choose at least one image to upload.")
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError, json.JSONDecodeError):
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, error="This upload session has expired. Please choose the images again."))

    errors = []
    valid_items = []
    seen_dates = set()
    for item in submitted:
        path = item.get("path") if isinstance(item, dict) else None
        if path not in allowed_paths:
            errors.append("One of the selected files is no longer available.")
            continue
        try:
            capture_date = _date.fromisoformat(str(item.get("date", "")))
        except ValueError:
            errors.append(f"A valid date is required for {item.get('filename', 'an image')}.")
            continue
        if capture_date.isoformat() in seen_dates:
            errors.append(f"More than one selected image uses {capture_date.strftime('%d %B %Y').lstrip('0')}.")
            continue
        seen_dates.add(capture_date.isoformat())
        existing = PhotoSubmission.objects.filter(user=request.user, date=capture_date).first()

        time_value = item.get("time") or None
        if time_value:
            try:
                datetime.strptime(time_value, "%H:%M")
            except ValueError:
                errors.append(f"The time for {item.get('filename', 'an image')} is invalid.")
                continue

        latitude = longitude = None
        try:
            if item.get("latitude") not in (None, "") or item.get("longitude") not in (None, ""):
                latitude = Decimal(str(item.get("latitude")))
                longitude = Decimal(str(item.get("longitude")))
                if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                    raise ValueError
        except (ValueError, TypeError, ArithmeticError):
            errors.append(f"The location for {item.get('filename', 'an image')} is invalid.")
            continue

        valid_items.append((item, capture_date, time_value, latitude, longitude, existing))

    if errors:
        prepared = _bulk_prepare_items(submitted, {
            day.isoformat() for day in PhotoSubmission.objects.filter(user=request.user).values_list("date", flat=True)
        })
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, prepared, request.POST.get("bulk_token", ""), " ".join(errors)))

    try:
        with transaction.atomic():
            for item, capture_date, time_value, latitude, longitude, existing in valid_items:
                with default_storage.open(item["path"], "rb") as source:
                    obj = existing or PhotoSubmission(group=group, user=request.user, date=capture_date)
                    obj.image.save(item.get("filename") or os.path.basename(item["path"]), File(source), save=False)
                    obj.caption = str(item.get("caption", ""))[:5000]
                    obj.time = time_value
                    obj.latitude = latitude
                    obj.longitude = longitude
                    obj.save()
    except (IntegrityError, OSError, ValueError):
        return render(request, "photooftheday/bulk_upload.html", _bulk_context(request, group, submitted, request.POST.get("bulk_token", ""), "The batch could not be saved. No photos were uploaded."))

    for item in submitted:
        try:
            default_storage.delete(item["path"])
        except Exception:
            pass
    return redirect("calendar_this_month")
