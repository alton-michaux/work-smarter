import pytest
from datetime import date, timedelta, datetime, timezone as dt_timezone
from unittest.mock import patch
from django.urls import reverse
from api.services.recurring_tasks import ensure_recurring_tasks_in_range, _should_generate
from api.models import Project, Task, RecurringTask, RecurringTaskException

def task_detail_url(task_id: int) -> str:
    return reverse("task-detail", args=[task_id])

def task_payload(**overrides):
    """
    API payload for Task create/update.
    NOTE: user is server-controlled (read-only) and should NOT be sent.
    """
    payload = {
        "title": "Test Task",
        "description": "Task for testing",
        "begin_date": date.today().isoformat(),
        "is_done": False,
        "recurring_task": None,
    }
    payload.update(overrides)
    return payload


@pytest.mark.django_db
def test_task_index(auth_client):
    response = auth_client.get("/api/tasks/")
    assert response.status_code == 200
    assert isinstance(response.data["results"], list)


@pytest.mark.django_db
def test_category_filter_returns_only_matching_category(auth_client, get_user, create_task):
    create_task(title="A Task", begin_date=date.today(), category="task", user=get_user)
    create_task(title="A Meeting", begin_date=date.today(), category="meeting", user=get_user)
    create_task(title="A Note", begin_date=date.today(), category="note", user=get_user)

    response = auth_client.get("/api/tasks/?category=note")
    assert response.status_code == 200
    results = response.data["results"]
    assert all(t["category"] == "note" for t in results)
    assert any(t["title"] == "A Note" for t in results)
    assert not any(t["title"] in ("A Task", "A Meeting") for t in results)


@pytest.mark.django_db
def test_no_category_filter_returns_all_categories(auth_client, get_user, create_task):
    create_task(title="A Task", begin_date=date.today(), category="task", user=get_user)
    create_task(title="A Note", begin_date=date.today(), category="note", user=get_user)

    response = auth_client.get("/api/tasks/")
    assert response.status_code == 200
    titles = [t["title"] for t in response.data["results"]]
    assert "A Task" in titles
    assert "A Note" in titles


@pytest.mark.django_db
def test_search_by_title_returns_matching_tasks(auth_client, get_user, create_task):
    create_task(title="Fix login bug", begin_date=date.today(), user=get_user)
    create_task(title="Write release notes", begin_date=date.today(), user=get_user)
    create_task(title="Deploy to production", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=login")
    assert response.status_code == 200
    titles = [t["title"] for t in response.data["results"]]
    assert "Fix login bug" in titles
    assert "Write release notes" not in titles
    assert "Deploy to production" not in titles


@pytest.mark.django_db
def test_search_by_description_returns_matching_tasks(auth_client, get_user, create_task):
    create_task(title="Nondescript task", description="check the authentication flow", begin_date=date.today(), user=get_user)
    create_task(title="Other task", description="nothing relevant", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=authentication")
    assert response.status_code == 200
    titles = [t["title"] for t in response.data["results"]]
    assert "Nondescript task" in titles
    assert "Other task" not in titles


@pytest.mark.django_db
def test_search_is_case_insensitive(auth_client, get_user, create_task):
    create_task(title="Deploy to STAGING", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=staging")
    assert response.status_code == 200
    assert any(t["title"] == "Deploy to STAGING" for t in response.data["results"])


@pytest.mark.django_db
def test_search_composes_with_category_filter(auth_client, get_user, create_task):
    create_task(title="Auth meeting", begin_date=date.today(), category="meeting", user=get_user)
    create_task(title="Auth task", begin_date=date.today(), category="task", user=get_user)

    response = auth_client.get("/api/tasks/?search=auth&category=meeting")
    assert response.status_code == 200
    results = response.data["results"]
    assert all(t["category"] == "meeting" for t in results)
    assert any(t["title"] == "Auth meeting" for t in results)
    assert not any(t["title"] == "Auth task" for t in results)


@pytest.mark.django_db
def test_search_returns_tasks_across_dates(auth_client, get_user, create_task):
    create_task(title="Old API task", begin_date=date(2025, 1, 15), user=get_user)
    create_task(title="New API task", begin_date=date.today(), user=get_user)
    create_task(title="Other task", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=API")
    assert response.status_code == 200
    titles = [t["title"] for t in response.data["results"]]
    assert "Old API task" in titles
    assert "New API task" in titles
    assert "Other task" not in titles


@pytest.mark.django_db
def test_search_with_no_match_returns_empty(auth_client, get_user, create_task):
    create_task(title="Unrelated task", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=zzznomatch")
    assert response.status_code == 200
    assert response.data["results"] == []


@pytest.mark.django_db
def test_empty_search_param_returns_all_tasks(auth_client, get_user, create_task):
    create_task(title="Task A", begin_date=date.today(), user=get_user)
    create_task(title="Task B", begin_date=date.today(), user=get_user)

    response = auth_client.get("/api/tasks/?search=")
    assert response.status_code == 200
    titles = [t["title"] for t in response.data["results"]]
    assert "Task A" in titles
    assert "Task B" in titles


@pytest.mark.django_db
def test_weekly_task_filtering(auth_client, get_user, create_task, create_recurring_task):
    today = date.today()
    start_of_week = today - timedelta(days=today.weekday())
    end_of_week = start_of_week + timedelta(days=6)

    # Included: non-recurring carry-over task (started before week, still open)
    create_task(
        title="Ongoing Task",
        begin_date=(start_of_week - timedelta(days=3)).isoformat(),
        is_done=False,
        user=get_user
    )

    # Included: Task starts during the week
    create_task(
        title="New Task This Week",
        begin_date=(start_of_week + timedelta(days=2)).isoformat(),
        is_done=False,
        user=get_user
    )

    # Included: No begin_date, completed this week
    create_task(
        title="No Begin, Done This Week",
        begin_date=None,
        end_date=(start_of_week + timedelta(days=1)).isoformat(),
        is_done=True,
        user=get_user
    )

    # Excluded: Done entirely last week
    create_task(
        title="Done Last Week",
        begin_date=(start_of_week - timedelta(days=10)).isoformat(),
        end_date=(start_of_week - timedelta(days=2)).isoformat(),
        is_done=True,
        user=get_user
    )

    # Excluded: Future non-recurring open task
    create_task(
        title="Future Task",
        begin_date=(end_of_week + timedelta(days=5)).isoformat(),
        is_done=False,
        user=get_user
    )

    # --- recurring occurrences ---
    rt = create_recurring_task(
        title="Weekly Standup",
        frequency="weekly",
        start_date=(start_of_week - timedelta(days=14)),  # should be a date, not string
        day_of_week=start_of_week.weekday(),
        user=get_user,
    )

    # occurrence last week (should be excluded)
    create_task(
        title="Weekly Standup",
        begin_date=(start_of_week - timedelta(days=7)).isoformat(),
        is_done=False,
        recurring_task=rt,
        user=get_user
    )

    # occurrence this week (should be included)
    create_task(
        title="Weekly Standup",
        begin_date=start_of_week.isoformat(),
        is_done=False,
        recurring_task=rt,
        user=get_user
    )

    # occurrence next week (should be excluded)
    create_task(
        title="Weekly Standup",
        begin_date=(start_of_week + timedelta(days=7)).isoformat(),
        is_done=False,
        recurring_task=rt,
        user=get_user
    )

    response = auth_client.get(
        f"/api/tasks/?begin_date={start_of_week}&end_date={end_of_week}"
    )

    assert response.status_code == 200
    titles = [task["title"] for task in response.data["results"]]

    assert "New Task This Week" in titles
    assert "No Begin, Done This Week" in titles
    assert "Ongoing Task" in titles
    assert "Done Last Week" not in titles
    assert "Future Task" not in titles

    # Only one recurring occurrence should appear in the selected week
    assert titles.count("Weekly Standup") == 1


# -----------------------
# Parent/Child Subtask Tests
# -----------------------

@pytest.mark.django_db
def test_create_subtask_same_date_ok(auth_client, get_user, create_project, tasks_list_url):
    auth_client.force_authenticate(user=get_user)
    project = create_project(name="Vamos", user=get_user)

    parent = Task.objects.create(
        user=get_user,
        title="Parent",
        begin_date=date(2026, 2, 3),
        project=project,
        category="meeting",
    )

    payload = {
        "title": "Child",
        "begin_date": "2026-02-03",
        "project": project.id,
        "category": "meeting",
        "parent": parent.id,
        "is_subtask": False,  # should be ignored/read-only
        "recurring_task": None,
    }

    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data

    child = Task.objects.get(id=res.data["id"])
    assert child.parent_id == parent.id
    assert child.begin_date == parent.begin_date
    assert child.is_subtask is True


@pytest.mark.django_db
def test_create_subtask_autocopies_begin_date_from_parent(auth_client, get_user, create_project, tasks_list_url):
    auth_client.force_authenticate(user=get_user)
    project = create_project(name="Vamos", user=get_user)

    parent = Task.objects.create(
        user=get_user,
        title="Parent",
        begin_date=date(2026, 2, 3),
        project=project,
        category="note",
    )

    payload = {
        "title": "Child",
        "project": project.id,
        "category": "note",
        "parent": parent.id,
        "recurring_task": None,
        # begin_date omitted on purpose
    }

    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data

    child = Task.objects.get(id=res.data["id"])
    assert child.begin_date == parent.begin_date
    assert child.is_subtask is True


@pytest.mark.django_db
def test_create_subtask_accepts_begin_date_before_parent(auth_client, get_user, create_project, tasks_list_url):
    auth_client.force_authenticate(user=get_user)
    project = create_project(name="Vamos", user=get_user)

    parent = Task.objects.create(
        user=get_user,
        title="Parent",
        begin_date=date(2026, 2, 3),
        project=project,
        category="meeting",
    )

    payload = {
        "title": "Child",
        "begin_date": "2026-02-02",  # day before parent
        "project": project.id,
        "category": "meeting",
        "parent": parent.id,
        "recurring_task": None,
    }

    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data
    assert Task.objects.get(id=res.data["id"]).begin_date == date(2026, 2, 2)


def _task_chain(user, depth, **extra):
    """A top-level task with `depth` levels of single-child subtasks below it."""
    chain = [Task.objects.create(user=user, title="Level 0", begin_date=date(2026, 2, 3), **extra)]
    for level in range(1, depth + 1):
        chain.append(Task.objects.create(
            user=user, title=f"Level {level}", begin_date=date(2026, 2, 3), parent=chain[-1], **extra,
        ))
    return chain


@pytest.mark.django_db
def test_allows_subtask_of_subtask(auth_client, get_user, tasks_list_url):
    auth_client.force_authenticate(user=get_user)
    _, child = _task_chain(get_user, 1)

    res = auth_client.post(
        tasks_list_url,
        {"title": "Grandchild", "begin_date": "2026-02-03", "category": "task", "parent": child.id},
        format="json",
    )
    assert res.status_code == 201, res.data
    assert res.data["parent"] == child.id
    assert res.data["is_subtask"] is True


@pytest.mark.django_db
def test_rejects_subtask_past_depth_limit(auth_client, get_user, tasks_list_url):
    auth_client.force_authenticate(user=get_user)
    *_, grandchild = _task_chain(get_user, 2)

    res = auth_client.post(
        tasks_list_url,
        {"title": "Too deep", "begin_date": "2026-02-03", "category": "task", "parent": grandchild.id},
        format="json",
    )
    assert res.status_code == 400
    assert "parent" in res.data


@pytest.mark.django_db
def test_rejects_moving_subtree_past_depth_limit(auth_client, get_user):
    auth_client.force_authenticate(user=get_user)
    _, child = _task_chain(get_user, 1)
    # A parent with its own subtask: hanging it under `child` would put that
    # subtask three levels down.
    other_parent, _ = _task_chain(get_user, 1)

    res = auth_client.patch(task_detail_url(other_parent.id), {"parent": child.id}, format="json")
    assert res.status_code == 400
    assert "parent" in res.data
    other_parent.refresh_from_db()
    assert other_parent.parent_id is None


@pytest.mark.django_db
def test_rejects_nesting_task_under_its_own_subtask(auth_client, get_user):
    auth_client.force_authenticate(user=get_user)
    top, child = _task_chain(get_user, 1)

    res = auth_client.patch(task_detail_url(top.id), {"parent": child.id}, format="json")
    assert res.status_code == 400
    assert "parent" in res.data


@pytest.mark.django_db
def test_model_clean_enforces_depth_limit(get_user):
    from django.core.exceptions import ValidationError

    *_, grandchild = _task_chain(get_user, 2)
    too_deep = Task(user=get_user, title="Too deep", begin_date=date(2026, 2, 3), parent=grandchild)
    with pytest.raises(ValidationError) as exc:
        too_deep.full_clean()
    assert "parent" in exc.value.message_dict

    ok = Task(user=get_user, title="Fine", begin_date=date(2026, 2, 3), parent=grandchild.parent)
    ok.full_clean()  # a grandchild is within the limit


@pytest.mark.django_db
def test_rejects_self_parenting_on_update(auth_client, get_user, create_project):
    auth_client.force_authenticate(user=get_user)
    project = create_project(name="Vamos", user=get_user)

    t = Task.objects.create(
        user=get_user,
        title="Lonely task",
        begin_date=date(2026, 2, 3),
        project=project,
        category="task",
    )

    res = auth_client.patch(task_detail_url(t.id), {"parent": t.id}, format="json")
    assert res.status_code == 400
    assert "parent" in res.data or "non_field_errors" in res.data


@pytest.mark.django_db
def test_rejects_cross_user_parent(auth_client, get_user, create_user, tasks_list_url):
    auth_client.force_authenticate(user=get_user)

    other_user = create_user(username="other", email="other@email.com", password="Password1!")

    foreign_parent = Task.objects.create(
        user=other_user,
        title="Other user's parent",
        begin_date=date(2026, 2, 3),
        category="task",
    )

    payload = {
        "title": "Child",
        "begin_date": "2026-02-03",
        "category": "task",
        "parent": foreign_parent.id,
        "recurring_task": None,
    }

    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 400
    assert "parent" in res.data or "non_field_errors" in res.data


@pytest.mark.django_db
def test_client_cannot_force_is_subtask_true_without_parent(auth_client, get_user, tasks_list_url):
    auth_client.force_authenticate(user=get_user)

    payload = {
        "title": "I try to be a subtask",
        "begin_date": "2026-02-03",
        "category": "note",
        "is_subtask": True,  # should be ignored/read-only
        "parent": None,
        "recurring_task": None,
    }

    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data

    t = Task.objects.get(id=res.data["id"])
    assert t.parent_id is None
    assert t.is_subtask is False


@pytest.mark.django_db
def test_delete_parent_detaches_children(auth_client, get_user, create_task):
    auth_client.force_authenticate(user=get_user)

    parent = create_task(
        title="Parent",
        begin_date=date(2026, 2, 3),
        category="task",
        user=get_user,
    )
    child = create_task(
        title="Child",
        begin_date=date(2026, 2, 3),
        category="task",
        user=get_user,
        parent=parent,
    )
    assert child.is_subtask is True

    res = auth_client.delete(task_detail_url(parent.id))
    assert res.status_code in (204, 200)

    child.refresh_from_db()
    assert child.parent_id is None
    assert child.is_subtask is False


# -----------------------
# Existing CRUD Tests (patched for user read-only)
# -----------------------

@pytest.mark.django_db
def test_task_create(auth_client):
    response = auth_client.post("/api/tasks/", task_payload(), format="json")
    assert response.status_code == 201
    assert response.data["title"] == "Test Task"


@pytest.mark.django_db
def test_task_update(auth_client, get_user, create_task):
    task = create_task(
        title="test_update",
        description="for testing update",
        begin_date="2025-07-31",
        end_date=None,
        is_done=False,
        user=get_user
    )

    response = auth_client.put(
        f"/api/tasks/{task.id}/",
        task_payload(title="Test Task Update", description="Task for testing update", is_done=True),
        format="json"
    )

    assert response.status_code == 200
    assert response.data["title"] == "Test Task Update"

    task.refresh_from_db()
    assert task.title == "Test Task Update"
    assert task.end_date == date.today()  # end_date populated when done

    response = auth_client.put(
        f"/api/tasks/{task.id}/",
        task_payload(is_done=False),
        format="json"
    )
    task.refresh_from_db()

    assert task.end_date is None  # end_date cleared when done=False


@pytest.mark.django_db
def test_task_delete(auth_client, get_user, create_task):
    task = create_task(
        title="test_delete",
        description="for testing delete",
        begin_date="2025-08-01",
        is_done=False,
        user=get_user
    )

    response = auth_client.delete(f"/api/tasks/{task.id}/")
    assert response.status_code == 204
    assert not Task.objects.filter(id=task.id).exists()
    
@pytest.mark.django_db
def test_delete_recurring_occurrence_creates_skip_exception(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 2, 3),
    )

    occ = create_task(
        user=get_user,
        title="Daily thing",
        begin_date=date(2026, 2, 3),
        category="task",
        recurring_task=rt,
    )

    res = auth_client.delete(task_detail_url(occ.id))
    assert res.status_code in (204, 200)

    assert not Task.objects.filter(id=occ.id).exists()

    assert RecurringTaskException.objects.filter(
        user=get_user,
        recurring_task=rt,
        date=date(2026, 2, 3),
        type="skip",
    ).exists()

@pytest.mark.django_db
def test_skip_exception_prevents_regeneration(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 2, 3),
    )

    # occurrence exists
    occ = create_task(
        user=get_user,
        title="Daily thing",
        begin_date=date(2026, 2, 3),
        category="task",
        recurring_task=rt,
    )

    # delete occurrence -> creates skip
    res = auth_client.delete(task_detail_url(occ.id))
    assert res.status_code in (204, 200)

    assert RecurringTaskException.objects.filter(
        user=get_user,
        recurring_task=rt,
        date=date(2026, 2, 3),
        type="skip",
    ).exists()

    # call ensure again for that day
    ensure_recurring_tasks_in_range(date(2026, 2, 3), date(2026, 2, 3), user=get_user)

    # should NOT come back
    assert not Task.objects.filter(
        user=get_user,
        recurring_task=rt,
        begin_date=date(2026, 2, 3),
    ).exists()


# -----------------------
# Biweekly Frequency Tests
# -----------------------

@pytest.mark.django_db
def test_biweekly_generates_on_start_date(get_user, create_recurring_task):
    # Monday 2026-03-02
    start = date(2026, 3, 2)
    rt = create_recurring_task(
        user=get_user,
        frequency="biweekly",
        start_date=start,
    )

    assert _should_generate(rt, start) is True


@pytest.mark.django_db
def test_biweekly_skips_one_week_later(get_user, create_recurring_task):
    start = date(2026, 3, 2)  # Monday
    rt = create_recurring_task(
        user=get_user,
        frequency="biweekly",
        start_date=start,
    )

    one_week_later = start + timedelta(weeks=1)
    assert _should_generate(rt, one_week_later) is False


@pytest.mark.django_db
def test_biweekly_generates_two_weeks_later(get_user, create_recurring_task):
    start = date(2026, 3, 2)  # Monday
    rt = create_recurring_task(
        user=get_user,
        frequency="biweekly",
        start_date=start,
    )

    two_weeks_later = start + timedelta(weeks=2)
    assert _should_generate(rt, two_weeks_later) is True


@pytest.mark.django_db
def test_biweekly_ensure_generates_correct_occurrences(get_user, create_recurring_task):
    start = date(2026, 3, 2)  # Monday
    rt = create_recurring_task(
        user=get_user,
        frequency="biweekly",
        start_date=start,
    )

    # 4-week range should produce occurrences on week 0 and week 2 only
    ensure_recurring_tasks_in_range(start, start + timedelta(weeks=4), user=get_user)

    dates = list(
        Task.objects.filter(user=get_user, recurring_task=rt)
        .values_list("begin_date", flat=True)
        .order_by("begin_date")
    )

    assert start in dates                              # week 0
    assert start + timedelta(weeks=1) not in dates    # week 1 skipped
    assert start + timedelta(weeks=2) in dates        # week 2
    assert start + timedelta(weeks=3) not in dates    # week 3 skipped
    assert start + timedelta(weeks=4) in dates        # week 4


# -----------------------
# Quarterly Frequency Tests
# -----------------------

@pytest.mark.django_db
def test_quarterly_generates_on_start_date(get_user, create_recurring_task):
    start = date(2026, 1, 15)
    rt = create_recurring_task(
        user=get_user,
        frequency="quarterly",
        start_date=start,
    )

    assert _should_generate(rt, start) is True


@pytest.mark.django_db
def test_quarterly_skips_one_month_later(get_user, create_recurring_task):
    start = date(2026, 1, 15)
    rt = create_recurring_task(
        user=get_user,
        frequency="quarterly",
        start_date=start,
    )

    assert _should_generate(rt, date(2026, 2, 15)) is False
    assert _should_generate(rt, date(2026, 3, 15)) is False


@pytest.mark.django_db
def test_quarterly_generates_three_months_later(get_user, create_recurring_task):
    start = date(2026, 1, 15)
    rt = create_recurring_task(
        user=get_user,
        frequency="quarterly",
        start_date=start,
    )

    assert _should_generate(rt, date(2026, 4, 15)) is True
    assert _should_generate(rt, date(2026, 7, 15)) is True
    assert _should_generate(rt, date(2026, 10, 15)) is True


# -----------------------
# Delete Series Tests
# -----------------------

@pytest.mark.django_db
def test_delete_series_removes_all_occurrences_and_recurring_task(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 1),
    )

    occ1 = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 1), recurring_task=rt)
    occ2 = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 2), recurring_task=rt)
    occ3 = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 3), recurring_task=rt)

    res = auth_client.delete(task_detail_url(occ1.id) + "?delete_series=true")
    assert res.status_code in (200, 204)

    assert not Task.objects.filter(recurring_task=rt).exists()
    assert not RecurringTask.objects.filter(id=rt.id).exists()


@pytest.mark.django_db
def test_delete_series_does_not_affect_other_recurring_tasks(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt_a = create_recurring_task(user=get_user, frequency="daily", start_date=date(2026, 3, 1))
    rt_b = create_recurring_task(user=get_user, frequency="daily", start_date=date(2026, 3, 1))

    occ_a = create_task(user=get_user, title="A", begin_date=date(2026, 3, 1), recurring_task=rt_a)
    occ_b = create_task(user=get_user, title="B", begin_date=date(2026, 3, 1), recurring_task=rt_b)

    res = auth_client.delete(task_detail_url(occ_a.id) + "?delete_series=true")
    assert res.status_code in (200, 204)

    assert not RecurringTask.objects.filter(id=rt_a.id).exists()
    assert RecurringTask.objects.filter(id=rt_b.id).exists()
    assert Task.objects.filter(id=occ_b.id).exists()


# -----------------------
# Delete Future Tests
# -----------------------

@pytest.mark.django_db
def test_delete_future_removes_this_and_future_occurrences(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 1),
    )

    past_occ = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 1), recurring_task=rt)
    pivot_occ = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 3), recurring_task=rt)
    future_occ = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 5), recurring_task=rt)

    res = auth_client.delete(task_detail_url(pivot_occ.id) + "?delete_future=true")
    assert res.status_code in (200, 204)

    assert Task.objects.filter(id=past_occ.id).exists()
    assert not Task.objects.filter(id=pivot_occ.id).exists()
    assert not Task.objects.filter(id=future_occ.id).exists()


@pytest.mark.django_db
def test_delete_future_sets_recurring_task_end_date(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 1),
    )

    occ = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 5), recurring_task=rt)

    res = auth_client.delete(task_detail_url(occ.id) + "?delete_future=true")
    assert res.status_code in (200, 204)

    rt.refresh_from_db()
    assert rt.end_date == date(2026, 3, 5)


@pytest.mark.django_db
def test_delete_future_stops_future_generation(auth_client, get_user, create_task, create_recurring_task):
    auth_client.force_authenticate(user=get_user)

    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 1),
    )

    occ = create_task(user=get_user, title="Daily", begin_date=date(2026, 3, 3), recurring_task=rt)

    auth_client.delete(task_detail_url(occ.id) + "?delete_future=true")

    # Try to regenerate across the cutoff range
    ensure_recurring_tasks_in_range(date(2026, 3, 3), date(2026, 3, 7), user=get_user)

    assert not Task.objects.filter(
        user=get_user,
        recurring_task=rt,
        begin_date__gte=date(2026, 3, 3),
    ).exists()


# -----------------------
# RecurringTask end_date Stops Generation
# -----------------------

@pytest.mark.django_db
def test_recurring_task_end_date_stops_generation(get_user, create_recurring_task):
    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 1),
    )
    rt.end_date = date(2026, 3, 4)
    rt.save(update_fields=["end_date"])

    ensure_recurring_tasks_in_range(date(2026, 3, 1), date(2026, 3, 7), user=get_user)

    dates = list(
        Task.objects.filter(user=get_user, recurring_task=rt)
        .values_list("begin_date", flat=True)
    )

    assert date(2026, 3, 1) in dates
    assert date(2026, 3, 3) in dates
    assert date(2026, 3, 4) not in dates  # end_date is exclusive
    assert date(2026, 3, 5) not in dates


# -----------------------
# skip_weekends
# -----------------------

@pytest.mark.django_db
def test_skip_weekends_excludes_saturday_and_sunday(get_user, create_recurring_task):
    # 2026-03-30 is Monday; the week contains Sat 2026-04-04 and Sun 2026-04-05
    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 30),
        skip_weekends=True,
    )

    ensure_recurring_tasks_in_range(date(2026, 3, 30), date(2026, 4, 5), user=get_user)

    dates = list(
        Task.objects.filter(user=get_user, recurring_task=rt)
        .values_list("begin_date", flat=True)
    )

    assert date(2026, 3, 30) in dates  # Monday
    assert date(2026, 3, 31) in dates  # Tuesday
    assert date(2026, 4, 1)  in dates  # Wednesday
    assert date(2026, 4, 2)  in dates  # Thursday
    assert date(2026, 4, 3)  in dates  # Friday
    assert date(2026, 4, 4)  not in dates  # Saturday
    assert date(2026, 4, 5)  not in dates  # Sunday


@pytest.mark.django_db
def test_skip_weekends_false_includes_saturday_and_sunday(get_user, create_recurring_task):
    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 30),
        skip_weekends=False,
    )

    ensure_recurring_tasks_in_range(date(2026, 3, 30), date(2026, 4, 5), user=get_user)

    dates = list(
        Task.objects.filter(user=get_user, recurring_task=rt)
        .values_list("begin_date", flat=True)
    )

    assert date(2026, 4, 4) in dates  # Saturday
    assert date(2026, 4, 5) in dates  # Sunday


@pytest.mark.django_db
def test_skip_weekends_uses_should_generate_directly(get_user, create_recurring_task):
    rt = create_recurring_task(
        user=get_user,
        frequency="daily",
        start_date=date(2026, 3, 30),
        skip_weekends=True,
    )

    assert _should_generate(rt, date(2026, 4, 3)) is True   # Friday
    assert _should_generate(rt, date(2026, 4, 4)) is False  # Saturday
    assert _should_generate(rt, date(2026, 4, 5)) is False  # Sunday
    assert _should_generate(rt, date(2026, 4, 6)) is True   # Monday


# -----------------------
# Meeting Time Tests
# -----------------------

@pytest.mark.django_db
def test_meeting_time_fields_stored_and_returned(auth_client, tasks_list_url):
    """begin_time and end_time are persisted and returned by the API."""
    payload = {
        "title": "Standup",
        "category": "meeting",
        "begin_date": "2026-04-10",
        "begin_time": "09:00:00",
        "end_time": "09:30:00",
        "recurring_task": None,
    }
    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data
    assert res.data["begin_time"] == "09:00:00"
    assert res.data["end_time"] == "09:30:00"

    task_id = res.data["id"]
    res = auth_client.get(f"/api/tasks/{task_id}/")
    assert res.status_code == 200
    assert res.data["begin_time"] == "09:00:00"
    assert res.data["end_time"] == "09:30:00"


@pytest.mark.django_db
def test_meeting_time_fields_are_optional(auth_client, tasks_list_url):
    """Meetings without times are valid and return null for both time fields."""
    payload = {
        "title": "Untimed Meeting",
        "category": "meeting",
        "begin_date": "2026-04-10",
        "recurring_task": None,
    }
    res = auth_client.post(tasks_list_url, payload, format="json")
    assert res.status_code == 201, res.data
    assert res.data["begin_time"] is None
    assert res.data["end_time"] is None


@pytest.mark.django_db
def test_effective_is_done_past_date(auth_client, get_user):
    """Meeting with a past begin_date is auto-done regardless of time."""
    task = Task.objects.create(
        user=get_user,
        title="Yesterday's Meeting",
        category="meeting",
        begin_date=date(2026, 1, 1),
        begin_time=None,
    )
    res = auth_client.get(f"/api/tasks/{task.id}/")
    assert res.status_code == 200
    assert res.data["effective_is_done"] is True
    assert res.data["is_done"] is False


@pytest.mark.django_db
def test_effective_is_done_today_time_has_passed(auth_client, get_user):
    """Meeting today whose begin_time has already passed is auto-done."""
    fake_now = datetime(2026, 4, 3, 15, 0, 0, tzinfo=dt_timezone.utc)

    task = Task.objects.create(
        user=get_user,
        title="Morning Standup",
        category="meeting",
        begin_date=date(2026, 4, 3),
        begin_time=datetime.strptime("09:00", "%H:%M").time(),
    )
    with patch("api.serializers.timezone.now", return_value=fake_now):
        res = auth_client.get(f"/api/tasks/{task.id}/")

    assert res.status_code == 200
    assert res.data["effective_is_done"] is True
    assert res.data["is_done"] is False


@pytest.mark.django_db
def test_effective_is_done_today_time_not_yet(auth_client, get_user):
    """Meeting today whose begin_time hasn't arrived yet is NOT auto-done."""
    fake_now = datetime(2026, 4, 3, 8, 0, 0, tzinfo=dt_timezone.utc)

    task = Task.objects.create(
        user=get_user,
        title="Afternoon Sync",
        category="meeting",
        begin_date=date(2026, 4, 3),
        begin_time=datetime.strptime("14:00", "%H:%M").time(),
    )
    with patch("api.serializers.timezone.now", return_value=fake_now):
        res = auth_client.get(f"/api/tasks/{task.id}/")

    assert res.status_code == 200
    assert res.data["effective_is_done"] is False


@pytest.mark.django_db
def test_effective_is_done_today_no_time(auth_client, get_user):
    """Meeting today with no begin_time is NOT auto-done (date alone is not enough)."""
    fake_now = datetime(2026, 4, 3, 23, 59, 0, tzinfo=dt_timezone.utc)

    task = Task.objects.create(
        user=get_user,
        title="Timeless Meeting",
        category="meeting",
        begin_date=date(2026, 4, 3),
        begin_time=None,
    )
    with patch("api.serializers.timezone.now", return_value=fake_now):
        res = auth_client.get(f"/api/tasks/{task.id}/")

    assert res.status_code == 200
    assert res.data["effective_is_done"] is False

@pytest.mark.django_db
def test_cannot_mark_parent_done_with_open_children(auth_client, get_user):
    """A parent finishes only once its last subtask does; nothing cascades."""
    parent = Task.objects.create(user=get_user, title="Parent", category="task")
    child = Task.objects.create(user=get_user, title="Child", category="task", parent=parent)
    Task.objects.create(user=get_user, title="Done child", category="task", parent=parent, is_done=True)

    res = auth_client.patch(f"/api/tasks/{parent.id}/", {"is_done": True}, format="json")
    assert res.status_code == 400
    assert "1 open subtask" in str(res.data["status"])

    parent.refresh_from_db()
    child.refresh_from_db()
    assert parent.is_done is False
    assert child.is_done is False


@pytest.mark.django_db
def test_can_mark_parent_done_once_children_are_done(auth_client, get_user):
    parent = Task.objects.create(user=get_user, title="Parent", category="task")
    Task.objects.create(user=get_user, title="Child", category="task", parent=parent, is_done=True)

    res = auth_client.patch(f"/api/tasks/{parent.id}/", {"status": "done"}, format="json")
    assert res.status_code == 200, res.data
    assert res.data["is_done"] is True


@pytest.mark.django_db
def test_meeting_can_finish_with_open_agenda_items(auth_client, get_user):
    meeting = Task.objects.create(user=get_user, title="Standup", category="meeting")
    item = Task.objects.create(user=get_user, title="Agenda item", category="meeting", parent=meeting)

    res = auth_client.patch(f"/api/tasks/{meeting.id}/", {"is_done": True}, format="json")
    assert res.status_code == 200, res.data
    item.refresh_from_db()
    assert item.is_done is False


@pytest.mark.django_db
def test_adding_subtask_turns_on_parent_carry_over(get_user):
    parent = Task.objects.create(user=get_user, title="Parent", category="task", carry_over=False)
    Task.objects.create(user=get_user, title="Child", category="task", parent=parent)

    parent.refresh_from_db()
    assert parent.carry_over is True


@pytest.mark.django_db
def test_parent_cannot_turn_off_carry_over(auth_client, get_user):
    parent = Task.objects.create(user=get_user, title="Parent", category="task")
    Task.objects.create(user=get_user, title="Child", category="task", parent=parent)

    res = auth_client.patch(f"/api/tasks/{parent.id}/", {"carry_over": False}, format="json")
    assert res.status_code == 200, res.data
    parent.refresh_from_db()
    assert parent.carry_over is True


@pytest.mark.django_db
def test_meeting_parent_keeps_carry_over_off(get_user):
    meeting = Task.objects.create(user=get_user, title="Standup", category="meeting", carry_over=False)
    Task.objects.create(user=get_user, title="Agenda item", category="meeting", parent=meeting)

    meeting.refresh_from_db()
    assert meeting.carry_over is False


# -----------------------
# Deadline Date Tests
# -----------------------

@pytest.mark.django_db
def test_deadline_date_default_is_null(auth_client, tasks_list_url):
    """Tasks created without a deadline return null for deadline_date."""
    res = auth_client.post(tasks_list_url, task_payload(), format="json")
    assert res.status_code == 201, res.data
    assert res.data["deadline_date"] is None


@pytest.mark.django_db
def test_deadline_date_stored_and_returned(auth_client, tasks_list_url):
    """A deadline set on create is persisted and returned by the API."""
    res = auth_client.post(
        tasks_list_url,
        task_payload(deadline_date="2026-12-31"),
        format="json",
    )
    assert res.status_code == 201, res.data
    assert res.data["deadline_date"] == "2026-12-31"

    task_id = res.data["id"]
    res = auth_client.get(f"/api/tasks/{task_id}/")
    assert res.status_code == 200
    assert res.data["deadline_date"] == "2026-12-31"


@pytest.mark.django_db
def test_deadline_date_can_be_set_via_patch(auth_client, get_user, create_task):
    """PATCH can add a deadline to an existing task."""
    task = create_task(title="No deadline yet", begin_date=date.today(), user=get_user)
    assert task.deadline_date is None

    res = auth_client.patch(
        task_detail_url(task.id),
        {"deadline_date": "2026-06-01"},
        format="json",
    )
    assert res.status_code == 200
    assert res.data["deadline_date"] == "2026-06-01"

    task.refresh_from_db()
    assert task.deadline_date == date(2026, 6, 1)


@pytest.mark.django_db
def test_deadline_date_can_be_cleared_via_patch(auth_client, get_user):
    """PATCH can remove a deadline by setting it to null."""
    task = Task.objects.create(
        user=get_user,
        title="Has a deadline",
        begin_date=date.today(),
        deadline_date=date(2026, 6, 1),
        category="task",
    )

    res = auth_client.patch(
        task_detail_url(task.id),
        {"deadline_date": None},
        format="json",
    )
    assert res.status_code == 200
    assert res.data["deadline_date"] is None

    task.refresh_from_db()
    assert task.deadline_date is None


@pytest.mark.django_db
def test_deadline_date_survives_marking_done(auth_client, get_user):
    """Completing a task does not clear its deadline (unlike end_date)."""
    task = Task.objects.create(
        user=get_user,
        title="Task with deadline",
        begin_date=date.today(),
        deadline_date=date(2026, 12, 31),
        category="task",
    )

    res = auth_client.patch(
        task_detail_url(task.id),
        {"is_done": True},
        format="json",
    )
    assert res.status_code == 200
    assert res.data["is_done"] is True
    assert res.data["deadline_date"] == "2026-12-31"

    task.refresh_from_db()
    assert task.deadline_date == date(2026, 12, 31)
    assert task.end_date == date.today()  # end_date stamped; deadline untouched


@pytest.mark.django_db
def test_deadline_date_survives_marking_undone(auth_client, get_user):
    """Un-completing a task clears end_date but leaves deadline intact."""
    task = Task.objects.create(
        user=get_user,
        title="Done task with deadline",
        begin_date=date.today(),
        deadline_date=date(2026, 12, 31),
        end_date=date.today(),
        is_done=True,
        category="task",
    )

    res = auth_client.patch(
        task_detail_url(task.id),
        {"is_done": False},
        format="json",
    )
    assert res.status_code == 200
    assert res.data["end_date"] is None
    assert res.data["deadline_date"] == "2026-12-31"

    task.refresh_from_db()
    assert task.end_date is None
    assert task.deadline_date == date(2026, 12, 31)


# -----------------------
# active_on (Daily Log) Filter Tests
# -----------------------

@pytest.mark.django_db
def test_active_on_undated_unfinished_task_always_appears(auth_client, get_user, create_task):
    """Regression: undated open tasks were silently excluded because begin_date__lte=day
    excludes NULL in SQL. They should always carry over to every day's log."""
    today = date.today()
    create_task(title="Undated open task", begin_date=None, is_done=False, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert any(t["title"] == "Undated open task" for t in res.data["results"])


@pytest.mark.django_db
def test_active_on_old_unfinished_task_appears_today(auth_client, get_user, create_task):
    """An old unfinished task (begin_date years ago) still shows in today's log."""
    today = date.today()
    create_task(title="Old open task", begin_date=date(2020, 1, 1), is_done=False, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert any(t["title"] == "Old open task" for t in res.data["results"])


@pytest.mark.django_db
def test_active_on_done_task_appears_only_on_completion_day(auth_client, get_user, create_task):
    """A finished non-recurring task shows only on the day it was completed (end_date)."""
    today = date.today()
    yesterday = today - timedelta(days=1)
    create_task(title="Done yesterday", begin_date=yesterday, end_date=yesterday, is_done=True, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={yesterday}&end_date={yesterday}&active_on={yesterday}")
    assert res.status_code == 200
    assert any(t["title"] == "Done yesterday" for t in res.data["results"])

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert not any(t["title"] == "Done yesterday" for t in res.data["results"])


@pytest.mark.django_db
def test_active_on_future_day_shows_only_tasks_scheduled_that_day(auth_client, get_user, create_task):
    """For a future date, carry-over logic is skipped — only tasks explicitly scheduled
    that day are returned (no backlog bleed-in)."""
    today = date.today()
    future = today + timedelta(days=5)
    other_future = today + timedelta(days=10)

    create_task(title="Scheduled future task", begin_date=future, is_done=False, user=get_user)
    create_task(title="Open old task", begin_date=today - timedelta(days=3), is_done=False, user=get_user)
    create_task(title="Different future task", begin_date=other_future, is_done=False, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={future}&end_date={future}&active_on={future}")
    assert res.status_code == 200
    titles = [t["title"] for t in res.data["results"]]
    assert "Scheduled future task" in titles
    assert "Open old task" not in titles
    assert "Different future task" not in titles


@pytest.mark.django_db
def test_active_on_done_task_excluded_from_unrelated_day(auth_client, get_user, create_task):
    """A done task doesn't bleed into days other than its completion day."""
    today = date.today()
    completed_day = today - timedelta(days=7)
    create_task(title="Done last week", begin_date=completed_day, end_date=completed_day, is_done=True, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert not any(t["title"] == "Done last week" for t in res.data["results"])


@pytest.mark.django_db
def test_active_on_recurring_meeting_pinned_to_its_day(auth_client, get_user, create_task, create_recurring_task):
    """Recurring meetings are pinned to their begin_date and do not carry over to later days."""
    today = date.today()
    yesterday = today - timedelta(days=1)

    rt = create_recurring_task(user=get_user, frequency="daily", start_date=yesterday)
    create_task(title="Daily standup", begin_date=today, is_done=False, recurring_task=rt,
                category="meeting", user=get_user)
    create_task(title="Yesterday standup", begin_date=yesterday, is_done=False, recurring_task=rt,
                category="meeting", user=get_user)

    # today's meeting shows today
    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    titles = [t["title"] for t in res.data["results"]]
    assert "Daily standup" in titles
    # yesterday's undone meeting must NOT bleed into today
    assert "Yesterday standup" not in titles


@pytest.mark.django_db
def test_active_on_recurring_task_carries_over_when_undone(auth_client, get_user, create_task, create_recurring_task):
    """A missed recurring task (category=task) carries over until the next occurrence."""
    today = date.today()
    three_days_ago = today - timedelta(days=3)

    rt = create_recurring_task(user=get_user, title="Weekly review", frequency="weekly",
                               day_of_week=three_days_ago.weekday(), start_date=three_days_ago)
    create_task(title="Weekly review", begin_date=three_days_ago, is_done=False,
                recurring_task=rt, category="task", user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert [t["begin_date"] for t in res.data["results"] if t["title"] == "Weekly review"] == [
        str(three_days_ago)
    ]


def _daily_log(auth_client, day):
    res = auth_client.get(f"/api/tasks/?begin_date={day}&end_date={day}&active_on={day}")
    assert res.status_code == 200
    return res.data["results"]


@pytest.mark.django_db
def test_active_on_daily_recurring_task_does_not_pile_up(auth_client, get_user, create_recurring_task):
    """Missed occurrences of a daily series collapse into today's single row
    instead of each carrying over on its own."""
    today = date.today()
    create_recurring_task(user=get_user, title="Water the plants", frequency="daily",
                          start_date=today - timedelta(days=10))

    rows = [t for t in _daily_log(auth_client, today) if t["title"] == "Water the plants"]
    assert [t["begin_date"] for t in rows] == [str(today)]


@pytest.mark.django_db
def test_active_on_missed_recurring_task_superseded_by_done_occurrence(
    auth_client, get_user, create_task, create_recurring_task
):
    """Doing today's occurrence retires yesterday's missed one too."""
    today = date.today()
    yesterday = today - timedelta(days=1)
    rt = create_recurring_task(user=get_user, title="Standup notes", frequency="daily",
                               start_date=yesterday)
    create_task(title="Standup notes", begin_date=yesterday, is_done=False,
                recurring_task=rt, category="task", user=get_user)
    create_task(title="Standup notes", begin_date=today, is_done=True,
                recurring_task=rt, category="task", user=get_user)

    rows = [t for t in _daily_log(auth_client, today) if t["title"] == "Standup notes"]
    assert [(t["begin_date"], t["is_done"]) for t in rows] == [(str(today), True)]


@pytest.mark.django_db
def test_active_on_in_progress_recurring_task_not_superseded(
    auth_client, get_user, create_task, create_recurring_task
):
    """A started occurrence keeps carrying over after the next one is generated."""
    today = date.today()
    two_weeks_ago = today - timedelta(days=14)
    rt = create_recurring_task(user=get_user, title="Sprint Cycle", frequency="biweekly",
                               day_of_week=today.weekday(), start_date=two_weeks_ago)
    started = create_task(title="Sprint Cycle", begin_date=two_weeks_ago,
                          recurring_task=rt, category="task", user=get_user)
    started.status = Task.STATUS_IN_PROGRESS
    started.save()
    create_task(title="Sprint Cycle", begin_date=today,
                recurring_task=rt, category="task", user=get_user)

    rows = [t for t in _daily_log(auth_client, today) if t["title"] == "Sprint Cycle"]
    assert sorted(t["begin_date"] for t in rows) == [str(two_weeks_ago), str(today)]


@pytest.mark.django_db
def test_active_on_recurring_carry_over_is_per_series(auth_client, get_user, create_recurring_task):
    """Collapsing one series' occurrences must not hide another series' row."""
    today = date.today()
    for title in ("Series A", "Series B"):
        create_recurring_task(user=get_user, title=title, frequency="daily",
                              start_date=today - timedelta(days=5))

    titles = [t["title"] for t in _daily_log(auth_client, today)]
    assert titles.count("Series A") == 1
    assert titles.count("Series B") == 1


@pytest.mark.django_db
def test_active_on_carry_over_false_task_stays_on_its_day(auth_client, get_user):
    """carry_over=False pins an unfinished task to its begin_date; the default
    (True) keeps carrying it forward."""
    today = date.today()
    yesterday = today - timedelta(days=1)
    Task.objects.create(user=get_user, title="One-off", begin_date=yesterday, carry_over=False)
    Task.objects.create(user=get_user, title="Ongoing", begin_date=yesterday)

    assert {"One-off", "Ongoing"} <= {t["title"] for t in _daily_log(auth_client, yesterday)}

    today_titles = {t["title"] for t in _daily_log(auth_client, today)}
    assert "Ongoing" in today_titles
    assert "One-off" not in today_titles


@pytest.mark.django_db
def test_active_on_carry_over_false_undated_task_still_shows(auth_client, get_user):
    """With no begin_date there is no day to pin the task to, so it keeps showing."""
    Task.objects.create(user=get_user, title="Undated one-off", begin_date=None, carry_over=False)

    assert "Undated one-off" in {t["title"] for t in _daily_log(auth_client, date.today())}


@pytest.mark.django_db
def test_weekly_carry_over_false_task_stays_in_its_week(auth_client, get_user):
    today = date.today()
    start_of_week = today - timedelta(days=today.weekday())
    end_of_week = start_of_week + timedelta(days=6)
    Task.objects.create(user=get_user, title="Last week one-off", carry_over=False,
                        begin_date=start_of_week - timedelta(days=3))
    Task.objects.create(user=get_user, title="This week one-off", carry_over=False,
                        begin_date=start_of_week + timedelta(days=1))
    Task.objects.create(user=get_user, title="Last week ongoing",
                        begin_date=start_of_week - timedelta(days=3))

    res = auth_client.get(f"/api/tasks/?begin_date={start_of_week}&end_date={end_of_week}")
    assert res.status_code == 200
    titles = {t["title"] for t in res.data["results"]}
    assert "This week one-off" in titles
    assert "Last week ongoing" in titles
    assert "Last week one-off" not in titles


@pytest.mark.django_db
def test_active_on_recurring_task_stops_carrying_over_when_done(auth_client, get_user, create_task, create_recurring_task):
    """Once a recurring task is marked done it no longer carries over."""
    today = date.today()
    three_days_ago = today - timedelta(days=3)
    yesterday = today - timedelta(days=1)

    rt = create_recurring_task(user=get_user, frequency="daily", start_date=three_days_ago)
    create_task(title="Done recurring task", begin_date=three_days_ago, is_done=True,
                end_date=yesterday, recurring_task=rt, category="task", user=get_user)

    # completed on yesterday — should appear yesterday but not today
    res = auth_client.get(f"/api/tasks/?begin_date={yesterday}&end_date={yesterday}&active_on={yesterday}")
    assert res.status_code == 200
    assert any(t["title"] == "Done recurring task" for t in res.data["results"])

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert not any(t["title"] == "Done recurring task" for t in res.data["results"])


@pytest.mark.django_db
def test_active_on_done_undated_task_appears_only_on_stamped_completion_day(auth_client, get_user, create_task):
    """Task.save() auto-stamps end_date=today when a task is marked done with no date.
    That task should appear today but not on any other day."""
    today = date.today()
    yesterday = today - timedelta(days=1)

    # Model stamps end_date=today on create since begin_date=None and is_done=True
    create_task(title="Done undated task", begin_date=None, end_date=None, is_done=True, user=get_user)

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert any(t["title"] == "Done undated task" for t in res.data["results"])

    res = auth_client.get(f"/api/tasks/?begin_date={yesterday}&end_date={yesterday}&active_on={yesterday}")
    assert res.status_code == 200
    assert not any(t["title"] == "Done undated task" for t in res.data["results"])


@pytest.mark.django_db
def test_done_long_term_task_appears_on_completion_day_not_begin_date(auth_client, get_user, create_task):
    """Regression: marking a long-term task done via PATCH should stamp end_date=today,
    NOT end_date=begin_date, so it shows in today's log rather than its creation day."""
    today = date.today()
    old_date = date(2020, 1, 1)

    task = create_task(title="Long-term task", begin_date=old_date, is_done=False, user=get_user)

    # Mark done via PATCH (as toggleTaskDone does)
    res = auth_client.patch(f"/api/tasks/{task.id}/", {"is_done": True}, format="json")
    assert res.status_code == 200
    assert res.data["end_date"] == str(today)

    # Should appear in today's log
    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert any(t["title"] == "Long-term task" for t in res.data["results"])

    # Should NOT appear on its old begin_date
    res = auth_client.get(f"/api/tasks/?begin_date={old_date}&end_date={old_date}&active_on={old_date}")
    assert res.status_code == 200
    assert not any(t["title"] == "Long-term task" for t in res.data["results"])


@pytest.mark.django_db
def test_done_long_term_task_via_put_with_null_end_date_stamps_today(auth_client, get_user, create_task):
    """Regression: a PUT that includes end_date: null while marking done should still
    stamp end_date=today (not end_date=begin_date from the old model.save() bug)."""
    today = date.today()
    old_date = date(2020, 6, 1)

    task = create_task(title="PUT done task", begin_date=old_date, is_done=False, user=get_user)

    payload = {
        "title": "PUT done task",
        "begin_date": str(old_date),
        "end_date": None,
        "is_done": True,
        "category": "task",
        "priority": "medium",
        "description": "",
        "carry_over": True,
    }
    res = auth_client.put(f"/api/tasks/{task.id}/", payload, format="json")
    assert res.status_code == 200
    assert res.data["end_date"] == str(today)


@pytest.mark.django_db
def test_undone_task_with_stale_end_date_appears_in_daily_log(auth_client, get_user, create_task):
    """Regression: an undone task that somehow has a stale end_date in the past must still
    appear in today's log — the data migration clears these, and the unmark-done path
    prevents new occurrences."""
    today = date.today()
    old_date = date(2020, 3, 15)

    # Simulate a task in the bad state: is_done=False but end_date set to an old date.
    # We bypass model.save() by using queryset update to force the stale state.
    task = create_task(title="Stale end_date task", begin_date=old_date, is_done=False, user=get_user)
    Task.objects.filter(id=task.id).update(end_date=old_date)

    # Without the data migration the task would be hidden; re-save via PATCH to trigger clearing
    res = auth_client.patch(f"/api/tasks/{task.id}/", {"priority": "high"}, format="json")
    assert res.status_code == 200

    res = auth_client.get(f"/api/tasks/?begin_date={today}&end_date={today}&active_on={today}")
    assert res.status_code == 200
    assert any(t["title"] == "Stale end_date task" for t in res.data["results"])


@pytest.mark.django_db
def test_ensure_copies_description_onto_occurrences(get_user, create_recurring_task):
    start = date(2026, 3, 2)  # Monday
    rt = create_recurring_task(
        user=get_user,
        frequency="biweekly",
        start_date=start,
    )
    rt.description = "- [ ] Cut release branch"
    rt.save()

    ensure_recurring_tasks_in_range(start, start, user=get_user)

    task = Task.objects.get(user=get_user, recurring_task=rt, begin_date=start)
    assert task.description == "- [ ] Cut release branch"


# --- (recurring_task, begin_date) uniqueness --------------------------------

@pytest.mark.django_db
def test_one_off_task_can_move_to_a_date_shared_with_other_tasks(auth_client, get_user):
    """Regression: DRF's auto validator treated every one-off task on the
    target date as a duplicate of (recurring_task=None, begin_date)."""
    Task.objects.create(user=get_user, title="Other", begin_date=date(2026, 9, 24))
    task = Task.objects.create(user=get_user, title="Mine", begin_date=date(2026, 9, 20))

    res = auth_client.patch(f"/api/tasks/{task.id}/", {"begin_date": "2026-09-24"}, format="json")
    assert res.status_code == 200, res.data


@pytest.mark.django_db
def test_create_one_off_task_on_a_busy_date(auth_client, get_user, tasks_list_url):
    Task.objects.create(user=get_user, title="Other", begin_date=date(2026, 9, 24))

    res = auth_client.post(tasks_list_url, {"title": "New", "begin_date": "2026-09-24"}, format="json")
    assert res.status_code == 201, res.data


@pytest.mark.django_db
def test_recurring_series_still_one_occurrence_per_day(auth_client, get_user):
    series = RecurringTask.objects.create(
        user=get_user, title="Standup", frequency="daily", start_date=date(2026, 9, 1),
    )
    Task.objects.create(user=get_user, title="Standup", begin_date=date(2026, 9, 24), recurring_task=series)
    other = Task.objects.create(user=get_user, title="Standup", begin_date=date(2026, 9, 25), recurring_task=series)

    res = auth_client.patch(f"/api/tasks/{other.id}/", {"begin_date": "2026-09-24"}, format="json")
    assert res.status_code == 400
    assert "begin_date" in res.data


@pytest.mark.django_db
def test_task_reports_has_subtasks(auth_client, get_user):
    parent = Task.objects.create(user=get_user, title="Parent", category="task")
    child = Task.objects.create(user=get_user, title="Child", category="task", parent=parent)

    detail = auth_client.get(f"/api/tasks/{parent.id}/")
    assert detail.data["has_subtasks"] is True

    listed = {t["id"]: t["has_subtasks"] for t in auth_client.get("/api/tasks/").data["results"]}
    assert listed == {parent.id: True, child.id: False}


@pytest.mark.django_db
def test_project_list_has_subtasks_does_not_query_per_task(auth_client, get_user):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    project = Project.objects.create(user=get_user, name="P")
    parent = Task.objects.create(user=get_user, title="Parent", category="task", project=project)
    Task.objects.create(user=get_user, title="Child", category="task", project=project, parent=parent)

    def project_list_queries():
        with CaptureQueriesContext(connection) as ctx:
            res = auth_client.get("/api/projects/")
        assert res.status_code == 200
        return len(ctx), res.data["results"][0]

    baseline, data = project_list_queries()
    assert {t["id"]: t["has_subtasks"] for t in data["tasks"]}[parent.id] is True
    assert {t["id"]: t["has_subtasks"] for t in data["dashboard_tasks"]}[parent.id] is True

    for i in range(10):
        Task.objects.create(user=get_user, title=f"Extra {i}", category="task", project=project)
    assert project_list_queries()[0] == baseline
