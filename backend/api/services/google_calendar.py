from datetime import datetime, timedelta, timezone as dt_timezone, date as date_type

from django.conf import settings
from django.utils import timezone
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from loguru import logger


SCOPES = ["https://www.googleapis.com/auth/calendar"]


def _build_credentials(token_record) -> Credentials:
    creds = Credentials(
        token=token_record.access_token,
        refresh_token=token_record.refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GOOGLE_OAUTH2_CLIENT_ID,
        client_secret=settings.GOOGLE_OAUTH2_CLIENT_SECRET,
        scopes=SCOPES,
    )
    creds.expiry = token_record.token_expiry.replace(tzinfo=None)

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            logger.warning(f"Google token refresh failed for user, marking token invalid: {e}")
            raise ValueError("Google Calendar token has expired or been revoked. Please reconnect.")
        token_record.access_token = creds.token
        token_record.token_expiry = datetime.utcnow().replace(tzinfo=dt_timezone.utc) + timedelta(hours=1)
        token_record.save(update_fields=["access_token", "token_expiry"])

    return creds


def get_calendar_service(user):
    from api.models import GoogleCalendarToken

    try:
        token_record = GoogleCalendarToken.objects.get(user=user)
    except GoogleCalendarToken.DoesNotExist:
        raise ValueError("User has not connected Google Calendar.")

    creds = _build_credentials(token_record)
    return build("calendar", "v3", credentials=creds), token_record


def list_user_calendars(user):
    service, _ = get_calendar_service(user)
    result = service.calendarList().list().execute()
    return [
        {"id": cal["id"], "summary": cal.get("summary", cal["id"])}
        for cal in result.get("items", [])
    ]


def _get_calendar_timezone(service, calendar_id) -> str:
    try:
        cal = service.calendars().get(calendarId=calendar_id).execute()
        return cal.get("timeZone", "UTC")
    except HttpError:
        return "UTC"


def _build_event_body(task, tz: str = "UTC") -> dict:
    date_str = str(task.begin_date)

    if task.begin_time:
        start_dt = f"{date_str}T{task.begin_time.strftime('%H:%M:%S')}"
        if task.end_time:
            end_dt = f"{date_str}T{task.end_time.strftime('%H:%M:%S')}"
        else:
            end_time = (
                datetime.combine(task.begin_date, task.begin_time) + timedelta(hours=1)
            ).time()
            end_dt = f"{date_str}T{end_time.strftime('%H:%M:%S')}"
        start = {"dateTime": start_dt, "timeZone": tz}
        end = {"dateTime": end_dt, "timeZone": tz}
    else:
        start = {"date": date_str}
        end = {"date": date_str}

    return {
        "summary": task.title,
        "description": task.description or "",
        "start": start,
        "end": end,
    }


def push_meeting(task, user) -> str:
    if task.category != "meeting":
        raise ValueError("Only meetings can be pushed to Google Calendar.")

    if task.begin_date is None:
        raise ValueError("Meeting must have a begin_date to push to Google Calendar.")

    service, token_record = get_calendar_service(user)
    calendar_id = token_record.selected_calendar_id or "primary"
    tz = _get_calendar_timezone(service, calendar_id)
    event_body = _build_event_body(task, tz)

    try:
        if task.google_event_id:
            event = (
                service.events()
                .update(calendarId=calendar_id, eventId=task.google_event_id, body=event_body)
                .execute()
            )
            logger.info(f"Updated Google Calendar event {event['id']} for task {task.id}")
        else:
            event = (
                service.events()
                .insert(calendarId=calendar_id, body=event_body)
                .execute()
            )
            logger.info(f"Created Google Calendar event {event['id']} for task {task.id}")
    except HttpError as e:
        logger.error(f"Google Calendar API error for task {task.id}: {e}")
        raise

    return event["id"]


def _parse_google_event_datetime(dt_field: dict):
    """Return (date, time_or_None) from a Google Calendar start/end dict."""
    if "dateTime" in dt_field:
        dt = datetime.fromisoformat(dt_field["dateTime"])
        return dt.date(), dt.time().replace(second=0, microsecond=0)
    # All-day event
    return date_type.fromisoformat(dt_field["date"]), None


_BYDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _parse_rrule(rrule_string: str, start_date) -> dict:
    """
    Parse a Google Calendar RRULE string into RecurringTask field values.
    Returns a dict with 'frequency' and 'day_of_week'.
    """
    rule = rrule_string.replace("RRULE:", "")
    parts = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)

    freq = parts.get("FREQ", "").lower()
    interval = int(parts.get("INTERVAL", "1"))
    byday = parts.get("BYDAY", "")

    day_of_week = None
    if byday:
        # Strip ordinal prefixes like "1MO" → "MO"
        day_code = "".join(c for c in byday[:3] if c.isalpha())[:2]
        day_of_week = _BYDAY_MAP.get(day_code)

    if freq == "daily":
        frequency = "daily"
    elif freq == "weekly" and interval == 2:
        frequency = "biweekly"
        if day_of_week is None:
            day_of_week = start_date.weekday()
    elif freq == "weekly":
        frequency = "weekly"
        if day_of_week is None:
            day_of_week = start_date.weekday()
    elif freq == "monthly" and interval == 3:
        frequency = "quarterly"
    elif freq == "monthly":
        frequency = "monthly"
    else:
        frequency = "weekly"

    return {"frequency": frequency, "day_of_week": day_of_week}


def _series_end_date(parent: dict, rrule_string: str):
    """
    Return the exclusive end date (RecurringTask.end_date semantics) for a Google
    series whose RRULE carries UNTIL or COUNT, or None if the series is open-ended.

    Google ends a series this way when it is split ("this and following events")
    or given an end, so the old half stops producing occurrences.
    """
    from dateutil.rrule import rrulestr
    from zoneinfo import ZoneInfo

    rule = rrule_string.replace("RRULE:", "")
    parts = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    if "UNTIL" not in parts and "COUNT" not in parts:
        return None

    start = parent.get("start", {})
    if "dateTime" in start:
        dtstart = datetime.fromisoformat(start["dateTime"])
        tz_name = start.get("timeZone")
        if tz_name:
            try:
                dtstart = dtstart.astimezone(ZoneInfo(tz_name))
            except Exception:
                pass
    else:
        dtstart = datetime.combine(date_type.fromisoformat(start["date"]), datetime.min.time())
        if parts.get("UNTIL", "").endswith("Z"):
            dtstart = dtstart.replace(tzinfo=dt_timezone.utc)

    # dateutil wants UNTIL in UTC when DTSTART is aware, but clients also emit
    # date-only or floating UNTIL values. Read those in the series' own zone.
    until = parts.get("UNTIL", "")
    if until and dtstart.tzinfo is not None and not until.endswith("Z"):
        try:
            if "T" in until:
                until_dt = datetime.strptime(until, "%Y%m%dT%H%M%S")
            else:
                until_dt = datetime.combine(datetime.strptime(until, "%Y%m%d").date(), datetime.max.time())
        except ValueError:
            logger.warning(f"Unrecognised UNTIL in RRULE {rrule_string!r}")
            return None
        until_utc = until_dt.replace(tzinfo=dtstart.tzinfo).astimezone(dt_timezone.utc)
        rule = rule.replace(f"UNTIL={until}", f"UNTIL={until_utc.strftime('%Y%m%dT%H%M%SZ')}")

    try:
        occurrences = list(rrulestr(rule, dtstart=dtstart))
    except (ValueError, TypeError) as e:
        logger.warning(f"Could not expand RRULE {rrule_string!r}: {e}")
        return None

    if not occurrences:
        return dtstart.date()
    return occurrences[-1].date() + timedelta(days=1)


def _drop_untouched_stubs(stubs, recurring_task, *, skip_dates: bool) -> int:
    """
    Delete generated occurrences that Google no longer backs, leaving any the user
    has touched: started or finished, given subtasks, notes or a time. With
    skip_dates, each deleted date also gets a skip exception so
    ensure_recurring_tasks_in_range doesn't regenerate it; dates past the
    series' end don't need one.
    """
    from api.models import RecurringTaskException, Task

    stubs = stubs.filter(
        google_event_id__isnull=True,
        status=Task.STATUS_OPEN,
        children__isnull=True,
        is_encrypted=False,
        description=recurring_task.description,
        begin_time__isnull=True,
    ).distinct()
    dropped = 0
    for stub in stubs:
        if skip_dates:
            RecurringTaskException.objects.get_or_create(
                user=stub.user,
                recurring_task=recurring_task,
                date=stub.begin_date,
                type=RecurringTaskException.TYPE_SKIP,
            )
        stub.delete()
        dropped += 1
    if dropped:
        logger.info(f"Dropped {dropped} stale occurrence(s) of RecurringTask {recurring_task.id}")
    return dropped


def _drop_stubs_from(rt, cutoff) -> None:
    from api.models import Task

    _drop_untouched_stubs(
        Task.objects.filter(user=rt.user, recurring_task=rt, begin_date__gte=cutoff),
        rt,
        skip_dates=False,
    )


def _deactivate_series(rt) -> None:
    rt.is_active = False
    rt.save(update_fields=["is_active"])
    _drop_stubs_from(rt, timezone.localdate())


def _apply_google_end(rt, google_end) -> None:
    """
    Record Google's end for the series and derive end_date from it. An earlier
    local end (from "delete this and all future") wins; otherwise end_date follows
    Google, including being cleared when Google drops the end.
    """
    if google_end == rt.google_end_date:
        return

    local_end = rt.end_date if rt.end_date != rt.google_end_date else None
    candidates = [d for d in (local_end, google_end) if d is not None]
    new_end = min(candidates) if candidates else None
    old_end = rt.end_date

    rt.google_end_date = google_end
    rt.end_date = new_end
    rt.save(update_fields=["google_end_date", "end_date"])
    logger.info(f"RecurringTask {rt.id}: Google end {google_end}, end_date {old_end} -> {new_end}")

    if new_end is not None and (old_end is None or new_end < old_end):
        _drop_stubs_from(rt, new_end)


def _sync_recurring_series(service, calendar_id, recurring_event_ids: set, user, user_projects) -> dict:
    """
    Fetch the parent event of every Google series seen in this pull plus every
    Google-backed RecurringTask the user still has active, and bring each
    RecurringTask in line with Google: create it if new, record an end
    (UNTIL/COUNT), or deactivate it if Google reports the series cancelled.

    A 404 is not taken as deletion: series imported from a calendar the user has
    since deselected 404 against the current one.

    Returns {google_recurring_event_id: RecurringTask} for the series Google
    confirmed are live, so the caller can link instances and reconcile stubs.
    """
    from api.models import RecurringTask

    known = {
        rt.google_recurring_event_id: rt
        for rt in RecurringTask.objects.filter(
            user=user, google_recurring_event_id__isnull=False
        )
    }
    active_known = {gid for gid, rt in known.items() if rt.is_active}

    result = {}
    for parent_id in set(recurring_event_ids) | active_known:
        rt = known.get(parent_id)
        try:
            parent = service.events().get(calendarId=calendar_id, eventId=parent_id).execute()
        except HttpError as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            if rt and rt.is_active and status == 410:
                logger.info(f"Google series {parent_id} is gone; deactivating RecurringTask {rt.id}")
                _deactivate_series(rt)
            else:
                logger.warning(f"Could not fetch parent event {parent_id}: {e}")
            continue

        if parent.get("status") == "cancelled":
            if rt and rt.is_active:
                logger.info(f"Google series {parent_id} was cancelled; deactivating RecurringTask {rt.id}")
                _deactivate_series(rt)
            continue

        recurrence_rules = parent.get("recurrence", [])
        rrule_string = next((r for r in recurrence_rules if r.startswith("RRULE:")), None)
        if not rrule_string:
            continue

        start = parent.get("start", {})
        start_date, _ = _parse_google_event_datetime(start)
        end_date = _series_end_date(parent, rrule_string)

        if rt is None:
            title = parent.get("summary") or "(No title)"
            description = parent.get("description") or ""
            rt = RecurringTask.objects.create(
                user=user,
                google_recurring_event_id=parent_id,
                title=title,
                category="meeting",
                start_date=start_date,
                end_date=end_date,
                google_end_date=end_date,
                project=_match_project(title, user_projects, description),
                is_active=True,
                **_parse_rrule(rrule_string, start_date),
            )
            logger.info(f"Created RecurringTask {rt.id} for Google recurring event {parent_id}")
        else:
            _apply_google_end(rt, end_date)

        result[parent_id] = rt

    return result


def _match_project(title: str, projects, description: str = "") -> object | None:
    """
    Return the project whose name appears in *title* or *description* (case-insensitive).
    If multiple names match, the longest (most specific) wins.
    Returns None if no project name is found.
    """
    haystack = f"{title} {description}".lower()
    best = None
    for project in projects:
        name_lower = project.name.lower()
        if name_lower in haystack:
            if best is None or len(name_lower) > len(best.name):
                best = project
    return best


def _list_events(service, calendar_id, time_min, time_max) -> list:
    """All single-instance events in the window, following nextPageToken."""
    items = []
    page_token = None
    while True:
        kwargs = {
            "calendarId": calendar_id,
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        if page_token:
            kwargs["pageToken"] = page_token
        page = service.events().list(**kwargs).execute()
        items.extend(page.get("items", []))
        page_token = page.get("nextPageToken")
        if not page_token:
            return items


def _overlaps(event, date_from, date_to) -> bool:
    """Whether the event touches any day in date_from..date_to (local dates)."""
    if "start" not in event:
        return True
    first, _ = _parse_google_event_datetime(event["start"])
    last = first
    end = event.get("end")
    if end:
        last, end_time = _parse_google_event_datetime(end)
        # All-day ends are exclusive; so is a timed end at exactly midnight.
        if end_time is None or (end_time.hour == 0 and end_time.minute == 0 and last > first):
            last -= timedelta(days=1)
        last = max(last, first)
    return first <= date_to and last >= date_from


def pull_events(user, date_from: date_type, date_to: date_type) -> dict:
    """
    Fetch events from the user's selected Google Calendar between date_from
    and date_to (inclusive) and create Task records for any that don't already
    exist (matched by google_event_id).

    Project auto-assignment: if a project name (case-insensitive) appears in
    the event title, the task is assigned to that project. The longest matching
    project name wins when multiple match.

    Returns {"imported": N, "skipped": N, "tasks": [<serialized tasks>]}
    """
    from api.models import CalendarBlacklist, Project, Task

    service, token_record = get_calendar_service(user)
    calendar_id = token_record.selected_calendar_id or "primary"

    # Pad the window by a day each side: event dates are local to the calendar,
    # so a UTC-bounded window would miss late-evening or early-morning events at
    # the edges, and reconciliation below needs every instance in range.
    time_min = datetime.combine(date_from - timedelta(days=1), datetime.min.time()).replace(tzinfo=dt_timezone.utc).isoformat()
    time_max = datetime.combine(date_to + timedelta(days=1), datetime.max.time()).replace(tzinfo=dt_timezone.utc).isoformat()

    try:
        fetched = _list_events(service, calendar_id, time_min, time_max)
    except HttpError as e:
        logger.error(f"Google Calendar API error pulling events for user {user.id}: {e}")
        raise

    events = [e for e in fetched if _overlaps(e, date_from, date_to)]
    existing_ids = set(
        Task.objects.filter(user=user, google_event_id__isnull=False)
        .values_list("google_event_id", flat=True)
    )
    blacklisted_ids = set(
        CalendarBlacklist.objects.filter(user=user)
        .values_list("google_event_id", flat=True)
    )
    user_projects = list(Project.objects.filter(user=user))

    # Collect recurring parent IDs from ALL valid events (not just new ones).
    # This ensures standalones that were previously imported before their RecurringTask
    # existed can still be retroactively associated and de-duplicated.
    valid_events = [
        e for e in events
        if e.get("id")
        and e.get("status") != "cancelled"
        and e.get("eventType", "default") == "default"
        and e.get("id") not in blacklisted_ids
    ]
    new_events = [e for e in valid_events if e.get("id") not in existing_ids]
    recurring_parent_ids = {
        e["recurringEventId"] for e in valid_events if e.get("recurringEventId")
    }
    recurring_task_map = _sync_recurring_series(
        service, calendar_id, recurring_parent_ids, user, user_projects
    )

    imported = 0
    skipped = 0
    created_tasks = []

    for event in events:
        event_id = event.get("id")
        if not event_id or event.get("status") == "cancelled":
            skipped += 1
            continue

        if event.get("eventType", "default") != "default":
            skipped += 1
            continue

        if event_id in blacklisted_ids:
            skipped += 1
            continue

        start = event.get("start", {})
        end = event.get("end", {})

        begin_date, begin_time = _parse_google_event_datetime(start)
        _, end_time = _parse_google_event_datetime(end)

        if event_id in existing_ids:
            # Backfill times on already-imported tasks that were created without them
            if begin_time is not None:
                Task.objects.filter(
                    user=user, google_event_id=event_id, begin_time__isnull=True
                ).update(begin_time=begin_time, end_time=end_time)

            # Fix standalones that should be recurring: if we now know this event belongs
            # to a recurring series, associate the existing task and remove any orphan stub
            # that ensure_recurring_tasks_in_range may have generated for the same slot.
            recurring_task = recurring_task_map.get(event.get("recurringEventId"))
            if recurring_task:
                fixed = Task.objects.filter(
                    user=user, google_event_id=event_id, recurring_task__isnull=True
                ).update(recurring_task=recurring_task)
                if fixed:
                    Task.objects.filter(
                        user=user,
                        recurring_task=recurring_task,
                        begin_date=begin_date,
                        google_event_id__isnull=True,
                    ).delete()

            skipped += 1
            continue

        title = event.get("summary") or "(No title)"
        description = event.get("description") or ""
        project = _match_project(title, user_projects, description)
        recurring_task = recurring_task_map.get(event.get("recurringEventId"))

        if recurring_task:
            # A pre-generated occurrence (no google_event_id) may already exist —
            # use get_or_create to avoid the unique(recurring_task, begin_date) constraint
            # and stamp the event ID onto any pre-generated task we find.
            task, created = Task.objects.get_or_create(
                user=user,
                recurring_task=recurring_task,
                begin_date=begin_date,
                defaults={
                    "title": title,
                    "description": event.get("description") or "",
                    "category": "meeting",
                    "begin_time": begin_time,
                    "end_time": end_time,
                    "google_event_id": event_id,
                    "status": Task.STATUS_OPEN,
                    "project": project,
                },
            )
            if not created:
                updates = {}
                if not task.google_event_id:
                    updates["google_event_id"] = event_id
                if begin_time is not None and task.begin_time is None:
                    updates["begin_time"] = begin_time
                if end_time is not None and task.end_time is None:
                    updates["end_time"] = end_time
                if updates:
                    for key, val in updates.items():
                        setattr(task, key, val)
                    task.save(update_fields=list(updates.keys()))
        else:
            task = Task.objects.create(
                user=user,
                title=title,
                description=event.get("description") or "",
                category="meeting",
                begin_date=begin_date,
                begin_time=begin_time,
                end_time=end_time,
                google_event_id=event_id,
                status=Task.STATUS_OPEN,
                project=project,
                recurring_task=None,
            )
        created_tasks.append(task)
        existing_ids.add(event_id)
        imported += 1
        logger.info(f"Pulled Google Calendar event {event_id} as task {task.id} for user {user.id}")

    _reconcile_series_stubs(user, date_from, date_to, valid_events, recurring_task_map)

    return {"imported": imported, "skipped": skipped, "tasks": created_tasks}


def _reconcile_series_stubs(user, date_from, date_to, valid_events, recurring_task_map) -> None:
    """
    Within the pulled window, Google is the source of truth for its series: a
    generated occurrence on a date where the series has no instance (cancelled,
    moved to another day, or past a split) is stale, so drop it.
    """
    from api.models import Task

    instance_dates = {}
    for event in valid_events:
        rt = recurring_task_map.get(event.get("recurringEventId"))
        if rt:
            begin_date, _ = _parse_google_event_datetime(event.get("start", {}))
            instance_dates.setdefault(rt.id, set()).add(begin_date)

    for rt in recurring_task_map.values():
        stubs = Task.objects.filter(
            user=user,
            recurring_task=rt,
            begin_date__gte=date_from,
            begin_date__lte=date_to,
        ).exclude(begin_date__in=instance_dates.get(rt.id, set()))
        _drop_untouched_stubs(stubs, rt, skip_dates=True)


def push_deadline(task, user) -> str:
    """
    Push (or update) the task's deadline_date as an all-day Google Calendar event.
    Returns the Google Calendar event ID.
    Raises ValueError if deadline_date is missing or calendar not connected.
    Raises HttpError on Google API errors.
    """
    if task.deadline_date is None:
        raise ValueError("Task must have a deadline_date to sync to Google Calendar.")

    service, token_record = get_calendar_service(user)
    calendar_id = token_record.selected_calendar_id or "primary"

    date_str = str(task.deadline_date)
    event_body = {
        "summary": f"Deadline: {task.title}",
        "description": task.description or "",
        "start": {"date": date_str},
        "end": {"date": date_str},
    }

    try:
        if task.deadline_event_id:
            event = (
                service.events()
                .update(calendarId=calendar_id, eventId=task.deadline_event_id, body=event_body)
                .execute()
            )
            logger.info(f"Updated deadline Calendar event {event['id']} for task {task.id}")
        else:
            event = (
                service.events()
                .insert(calendarId=calendar_id, body=event_body)
                .execute()
            )
            logger.info(f"Created deadline Calendar event {event['id']} for task {task.id}")
    except HttpError as e:
        logger.error(f"Google Calendar API error pushing deadline for task {task.id}: {e}")
        raise

    return event["id"]
