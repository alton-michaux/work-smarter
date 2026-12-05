import io
from rest_framework import viewsets, status, filters
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import FileResponse
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.pagination import CursorPagination
from django.db.models import Q
from datetime import datetime, timedelta
from django.utils import timezone
from api.models import Resume, ResumeAnalysis, GeneratedResume, Project, Task, RecurringTask, RecurringTaskException
from api.serializers import ResumeSerializer, ResumeAnalysisSerializer, GeneratedResumeSerializer, TaskSerializer, ProjectSerializer, UserSerializer, RecurringTaskSerializer, with_has_subtasks
from api.services.recurring_tasks import ensure_recurring_tasks_in_range
from api.services.meeting_completion import auto_complete_past_meetings
from api.validators import validate_resume_file
from django.utils.timezone import localdate
from django.contrib.auth import get_user_model
from loguru import logger
from django.db.models import Count, Min, Max, OuterRef, Prefetch, Subquery


class DeleteAccountView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        user = request.user
        user.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _detach_children(task, user):
    Task.objects.filter(user=user, parent=task).update(parent=None, is_subtask=False)

class TaskCursorPagination(CursorPagination):
    # DRF builds the cursor from ordering[0] alone, so that field has to be
    # unique or paging never terminates: once a page holds no distinct
    # positions DRF falls back to an offset, and decode_cursor clamps that
    # offset at offset_cutoff (1000), so the cursor stops advancing and
    # repeats the same page forever. begin_date is neither unique nor
    # non-null, and adding a second ordering field does not help because it
    # never reaches the cursor. id is unique, non-null, and monotonic with
    # creation, so it is the only safe position here; clients sort the
    # results they need.
    ordering = "-id"
    page_size_query_param = 'page_size'
    max_page_size = 1000

class TaskViewSet(viewsets.ModelViewSet):
    pagination_class = TaskCursorPagination
    serializer_class = TaskSerializer

    def get_throttles(self):
        if self.action == 'decrypt':
            self.throttle_scope = 'note_decrypt'
            return [ScopedRateThrottle()]
        return []

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["user"] = self.request.user
        try:
            ctx["tz_offset"] = int(self.request.query_params.get("tz_offset", 0))
        except (TypeError, ValueError):
            ctx["tz_offset"] = 0
        return ctx

    def get_queryset(self):
        user = self.request.user
        queryset = with_has_subtasks(Task.objects.filter(user=user))

        category = self.request.query_params.get("category")
        if category:
            queryset = queryset.filter(category=category)

        search = self.request.query_params.get("search", "").strip()
        if search:
            # description is always blank for encrypted notes, so this can
            # never match their body content — intentional, not a bug: the
            # server has no readable copy of it to search.
            queryset = queryset.filter(
                Q(title__icontains=search) | Q(description__icontains=search)
            )

        # Timeline mode: simple overlap filter, no recurring task generation
        if self.request.query_params.get('timeline') == 'true':
            begin_date_str = self.request.query_params.get("begin_date")
            end_date_str = self.request.query_params.get("end_date")
            timeline_qs = queryset.filter(
                category__in=['task', 'note'],
                begin_date__isnull=False,
                recurring_task__isnull=True,
            )
            if begin_date_str and end_date_str:
                try:
                    range_start = datetime.strptime(begin_date_str, "%Y-%m-%d").date()
                    range_end = datetime.strptime(end_date_str, "%Y-%m-%d").date()
                    timeline_qs = timeline_qs.filter(
                        Q(begin_date__lte=range_end) &
                        (Q(end_date__gte=range_start) | Q(end_date__isnull=True))
                    )
                except ValueError:
                    pass
            return timeline_qs.order_by('begin_date')

        begin_date_str = self.request.query_params.get("begin_date")
        end_date_str = self.request.query_params.get("end_date")

        if begin_date_str and end_date_str:
            try:
                start_of_week = datetime.strptime(begin_date_str, "%Y-%m-%d").date()
                end_of_week = datetime.strptime(end_date_str, "%Y-%m-%d").date()

                # ✅ Generate occurrences for THIS user and THIS range
                ensure_recurring_tasks_in_range(start_of_week, end_of_week, user=user)

                active_on_str = self.request.query_params.get("active_on")
                
                if active_on_str:
                    try:
                        # Daily
                        day = datetime.strptime(active_on_str, "%Y-%m-%d").date()

                        today = timezone.localdate()
                        logger.warning(
                            f"DAY: {day} "
                            f"TODAY: {today} "
                            f"GREATER?: {day > today} "
                        )
                        if day > today:
                            # For future days: DO NOT pull carry-over backlog.
                            # Only return tasks that actually belong to that day.
                            return queryset.filter(begin_date=day)
                        
                        # generate occurrences across a wider window so recurring
                        # meetings on other days of the week are pre-populated
                        ensure_recurring_tasks_in_range(day - timedelta(days=30), day + timedelta(days=30), user=user)

                        try:
                            tz_offset = int(self.request.query_params.get("tz_offset", 0) or 0)
                        except (TypeError, ValueError):
                            tz_offset = 0
                        auto_complete_past_meetings(user, tz_offset=tz_offset)

                        latest_occurrence = (
                            Task.objects.filter(
                                recurring_task=OuterRef("recurring_task"),
                                begin_date__lte=day,
                            )
                            .order_by("-begin_date", "-id")
                            .values("pk")[:1]
                        )

                        filtered_queryset = queryset.filter(
                            (
                                # Non-recurring, unfinished tasks:
                                # - undated tasks always carry over
                                Q(recurring_task__isnull=True, status__in=Task.OPEN_STATUSES, begin_date__isnull=True)
                            )
                            |
                            (
                                # Non-recurring, unfinished tasks:
                                # - dated tasks carry over until done, unless
                                #   carry_over is off: then only on their own day
                                Q(recurring_task__isnull=True, status__in=Task.OPEN_STATUSES, begin_date__lte=day)
                                & (Q(end_date__isnull=True) | Q(end_date__gte=day))
                                & (Q(carry_over=True) | Q(begin_date=day))
                            )
                            |
                            (
                                # Non-recurring tasks:
                                # - finished tasks appear ONLY on completion day
                                Q(recurring_task__isnull=True, status=Task.STATUS_DONE, end_date=day)
                            )
                            |
                            (
                                # Recurring occurrences (any category):
                                # - unfinished occurrence shows on its scheduled day
                                Q(recurring_task__isnull=False, status__in=Task.OPEN_STATUSES, begin_date=day)
                            )
                            |
                            (
                                # Recurring tasks (not meetings):
                                # - a missed occurrence carries over, but only while it
                                #   is the series' latest occurrence. A newer one (done
                                #   or not) supersedes it, so a daily series shows one
                                #   row instead of one per missed day.
                                # - an in-progress occurrence was actually started,
                                #   so it keeps carrying over until it's done
                                Q(recurring_task__isnull=False, status__in=Task.OPEN_STATUSES, category='task', begin_date__lt=day)
                                & (Q(pk=Subquery(latest_occurrence)) | Q(status=Task.STATUS_IN_PROGRESS))
                            )
                            |
                            (
                                # Recurring occurrences:
                                # - finished occurrence appears only on completion day
                                Q(recurring_task__isnull=False, status=Task.STATUS_DONE, end_date=day)
                            )
                        )

                        agg = filtered_queryset.aggregate(
                            c=Count("id"),
                            min_begin=Min("begin_date"),
                            max_begin=Max("begin_date"),
                        )

                        logger.warning(
                            f"[TaskViewSet] RESULT count={agg['c']} "
                            f"min_begin={agg['min_begin']} max_begin={agg['max_begin']} "
                            f"active_on={active_on_str if 'active_on_str' in locals() else None}"
                        )

                        return filtered_queryset
                    except ValueError as e:
                        logger.warning(f"Invalid active_on format: {e}")
                else:
                    # Weekly (tracker)
                    queryset = queryset.filter(
                        (
                            # Non-recurring tasks:
                            # - show if still active during this week (not done)
                            # - OR show if completed this week (end_date in week)
                            Q(recurring_task__isnull=True) &
                            Q(begin_date__lte=end_of_week) &
                            (
                                # active/ongoing; carry_over=False stays in its own week
                                (Q(status__in=Task.OPEN_STATUSES) & (Q(end_date__isnull=True) | Q(end_date__gte=start_of_week))
                                 & (Q(carry_over=True) | Q(begin_date__gte=start_of_week)))
                                |
                                # completed within this week
                                Q(end_date__range=(start_of_week, end_of_week))
                            )
                        )
                        |
                        (
                            # Recurring occurrences: only include occurrences whose begin_date is in this week
                            Q(recurring_task__isnull=False) &
                            Q(begin_date__range=(start_of_week, end_of_week))
                        )
                        |
                        (
                            # Preserve your legacy edge-case: begin_date missing but end_date in week
                            Q(begin_date__isnull=True) &
                            Q(end_date__range=(start_of_week, end_of_week))
                        )
                    )
                    return queryset

            except ValueError as e:
                logger.warning(f"Invalid date format in get_queryset: {e}")

        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)
        
    def perform_update(self, serializer):
        instance = serializer.instance
        was_done = instance.is_done

        obj = serializer.save()

        # if just marked done, stamp end_date as "completion date"
        if (not was_done) and obj.is_done:
            if obj.end_date is None:
                obj.end_date = timezone.localdate()
                obj.save(update_fields=["end_date"])

        # if un-done, clear the completion date
        if was_done and (not obj.is_done):
            obj.end_date = None
            obj.save(update_fields=["end_date"])
        
    def destroy(self, request, *args, **kwargs):
        from datetime import timedelta
        task = self.get_object()
        delete_series = request.query_params.get("delete_series") in ("1", "true")
        delete_future = request.query_params.get("delete_future") in ("1", "true")

        # Always detach children if this task is a parent
        _detach_children(task, request.user)

        # ----- Delete entire series -----
        if delete_series and task.recurring_task_id:
            rt = task.recurring_task
            Task.objects.filter(user=request.user, recurring_task=rt).delete()
            rt.delete()
            return Response(status=204)

        # ----- Delete this and all future occurrences -----
        if delete_future and task.recurring_task_id:
            day = task.begin_date or task.end_date
            rt = task.recurring_task
            if day:
                Task.objects.filter(user=request.user, recurring_task=rt, begin_date__gte=day).delete()
                rt.end_date = day
                rt.save(update_fields=["end_date"])
            return Response(status=204)

        # ----- Delete single occurrence (recurring) -----
        if task.recurring_task_id:
            day = task.begin_date or task.end_date
            if day:
                RecurringTaskException.objects.get_or_create(
                    user=request.user,
                    recurring_task=task.recurring_task,
                    date=day,
                    type=RecurringTaskException.TYPE_SKIP,
                )
            task.delete()
            return Response(status=204)

        # ----- Non-recurring tasks -----
        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=["post"], url_path="reorder")
    def reorder(self, request):
        """Set the manual sort order of one parent's subtasks.

        Body: {"parent": <task id>, "order": [<task id>, ...]}

        The ids may be a subset of the parent's subtasks: the daily log hides
        done or off-day siblings, so it can only send the ones it shows. The
        listed ids are rearranged among the slots they already hold, and every
        unlisted sibling keeps its place. Ids that aren't subtasks of this
        parent are rejected.
        """
        parent_id = request.data.get("parent")
        order = request.data.get("order")

        if parent_id is None:
            return Response(
                {"error": "parent is required."}, status=status.HTTP_400_BAD_REQUEST
            )

        if not isinstance(order, list) or not order:
            return Response(
                {"error": "order must be a non-empty list of task ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            order = [int(i) for i in order]
        except (TypeError, ValueError):
            return Response(
                {"error": "order must contain task ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if len(set(order)) != len(order):
            return Response(
                {"error": "order contains duplicate ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        parent = Task.objects.filter(user=request.user, pk=parent_id).first()
        if parent is None:
            return Response(
                {"error": "Parent task not found."}, status=status.HTTP_404_NOT_FOUND
            )

        # Same order the frontend shows: position, then id for ties.
        children = list(
            Task.objects.filter(user=request.user, parent=parent).order_by(
                "position", "id"
            )
        )
        by_id = {c.id: c for c in children}
        if not set(order) <= by_id.keys():
            return Response(
                {"error": "order may only list subtasks of this parent."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Refill the listed rows' slots in the requested order, then renumber
        # everything so positions stay dense and tie-free.
        listed = set(order)
        moving = iter(order)
        arranged = [
            by_id[next(moving)] if c.id in listed else c for c in children
        ]
        for position, child in enumerate(arranged):
            child.position = position

        Task.objects.bulk_update(children, ["position"])

        serializer = self.get_serializer(
            sorted(children, key=lambda c: c.position), many=True
        )
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="push-to-calendar")
    def push_to_calendar(self, request, pk=None):
        from api.services.google_calendar import push_meeting
        from googleapiclient.errors import HttpError

        task = self.get_object()

        if task.category != "meeting":
            return Response(
                {"error": "Only meetings can be pushed to Google Calendar."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if task.begin_date is None:
            return Response(
                {"error": "Meeting must have a begin_date to push to Google Calendar."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            event_id = push_meeting(task, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except HttpError as e:
            logger.error(f"Google Calendar API error: {e}")
            return Response(
                {"error": "Google Calendar API error. Please reconnect your account."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except Exception as e:
            logger.error(f"Unexpected error pushing to calendar: {e}")
            return Response({"error": "Unexpected error."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        task.google_event_id = event_id
        task.save(update_fields=["google_event_id"])

        serializer = self.get_serializer(task)
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="decrypt")
    def decrypt(self, request, pk=None):
        from api.services.note_encryption import decrypt_text, InvalidToken

        task = self.get_object()
        if not task.is_encrypted:
            return Response({"error": "Note is not encrypted."}, status=status.HTTP_400_BAD_REQUEST)

        passphrase = request.data.get("passphrase", "")
        if not passphrase:
            return Response({"error": "Passphrase is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            plaintext = decrypt_text(task.encrypted_description, task.encryption_salt, passphrase)
        except InvalidToken:
            return Response({"error": "Incorrect passphrase."}, status=status.HTTP_400_BAD_REQUEST)

        return Response({"description": plaintext})

class RecurringTaskViewSet(viewsets.ModelViewSet):
    serializer_class = RecurringTaskSerializer

    def get_queryset(self):
        return RecurringTask.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

class ProjectViewSet(viewsets.ModelViewSet):
    serializer_class = ProjectSerializer

    def get_queryset(self):
        try:
            return Project.objects.filter(user=self.request.user).prefetch_related(
                Prefetch("tasks", queryset=with_has_subtasks(Task.objects.all()))
            )
        except Exception as e:
            logger.warning(f"Error in ProjectViewSet.get_queryset: {e}")
            raise
    
    
User = get_user_model()

class UserViewSet(viewsets.ModelViewSet):
    serializer_class = UserSerializer
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['id', 'date_joined', 'username', 'email']  # allowed
    ordering = ['-date_joined']  # default if client doesn't pass ?ordering=

    def get_queryset(self):
        try:
            # Clear ANY model/base default ordering that might include 'created'
            qs = User.objects.filter(id=self.request.user.id).order_by()

            # Optionally enforce a safe default here too:
            return qs.order_by('-date_joined')
        except Exception as e:
            logger.warning(f"Error in UserViewSet.get_queryset: {e}")
            raise

class ResumeViewSet(viewsets.ViewSet):
    parser_classes = (MultiPartParser, FormParser)

    ALLOWED_CONTENT_TYPES = {
        'application/pdf',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'application/msword',
    }

    AI_THROTTLE_ACTIONS = {'analyze', 'generate', 'generate_new'}

    def get_throttles(self):
        if self.action in self.AI_THROTTLE_ACTIONS:
            self.throttle_scope = 'ai_resume'
            return [ScopedRateThrottle()]
        return []

    def _get_resume_or_404(self, request, pk):
        try:
            return Resume.objects.get(pk=pk, user=request.user)
        except Resume.DoesNotExist:
            return None

    def list(self, request):
        try:
            resumes = Resume.objects.filter(user=request.user).order_by('-uploaded_at')
            serializer = ResumeSerializer(resumes, many=True, context={'request': request})
            return Response(serializer.data)
        except Exception as e:
            logger.warning(f"Error in ResumeViewSet.list: {e}")
            return Response({"error": "An error occurred while retrieving resumes."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def create(self, request):
        try:
            file = request.FILES.get('file')
            if not file:
                return Response({"error": "No file uploaded."}, status=status.HTTP_400_BAD_REQUEST)

            content_type = file.content_type
            if content_type not in self.ALLOWED_CONTENT_TYPES:
                return Response(
                    {"error": "Invalid file type. Only PDF and Word documents are accepted."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                validate_resume_file(file)
            except DjangoValidationError as e:
                return Response({"error": e.message}, status=status.HTTP_400_BAD_REQUEST)

            title = request.data.get('title', '').strip() or file.name
            resume = Resume(file=file, user=request.user, title=title)
            resume.save()

            serializer = ResumeSerializer(resume, context={'request': request})
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except Exception as e:
            logger.warning(f"Error in ResumeViewSet.create: {e}")
            return Response({"error": "An error occurred while uploading the resume."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def retrieve(self, request, pk=None):
        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = ResumeSerializer(resume, context={'request': request})
        return Response(serializer.data)

    def destroy(self, request, pk=None):
        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            resume.file.delete(save=False)
            resume.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            logger.warning(f"Error in ResumeViewSet.destroy: {e}")
            return Response({"error": "An error occurred while deleting the resume."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            file_handle = resume.file.open('rb')
            filename = resume.file.name.split('/')[-1]
            response = FileResponse(file_handle, as_attachment=True, filename=filename)
            return response
        except Exception as e:
            logger.warning(f"Error in ResumeViewSet.download: {e}")
            return Response({"error": "An error occurred while downloading the resume."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='analyze')
    def analyze(self, request, pk=None):
        import hashlib
        from api.services.resume_analysis import extract_resume_text, _build_task_context, analyze_resume

        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)

        force_refresh = request.query_params.get('refresh') == '1'
        fingerprint = hashlib.md5(str(resume.uploaded_at).encode()).hexdigest()

        # Serve from cache if the resume hasn't changed and refresh isn't requested
        try:
            existing = resume.analysis
            if not force_refresh and existing.resume_fingerprint == fingerprint:
                data = ResumeAnalysisSerializer({
                    'score': existing.score,
                    'summary': existing.summary,
                    'suggestions': existing.suggestions,
                    'accomplishments': existing.accomplishments,
                    'bullet_rewrites': existing.bullet_rewrites,
                    'analyzed_at': existing.analyzed_at,
                    'is_cached': True,
                }).data
                return Response(data)
        except ResumeAnalysis.DoesNotExist:
            pass

        try:
            resume_text = extract_resume_text(resume)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Text extraction failed for resume {resume.id}: {e}")
            return Response({"error": "Could not read resume file."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if not resume_text.strip():
            return Response({"error": "Resume appears to be empty or unreadable."}, status=status.HTTP_400_BAD_REQUEST)

        task_context = _build_task_context(request.user)

        try:
            result = analyze_resume(resume_text, task_context)
        except Exception as e:
            logger.error(f"AI analysis failed for resume {resume.id}: {e}")
            return Response({"error": "AI analysis failed. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)

        analysis, _ = ResumeAnalysis.objects.update_or_create(
            resume=resume,
            defaults={
                'score': result['score'],
                'summary': result.get('summary', ''),
                'suggestions': result.get('suggestions', []),
                'accomplishments': result.get('accomplishments', []),
                'bullet_rewrites': result.get('bullet_rewrites', {}),
                'resume_fingerprint': fingerprint,
            }
        )

        data = ResumeAnalysisSerializer({
            'score': analysis.score,
            'summary': analysis.summary,
            'suggestions': analysis.suggestions,
            'accomplishments': analysis.accomplishments,
            'bullet_rewrites': analysis.bullet_rewrites,
            'analyzed_at': analysis.analyzed_at,
            'is_cached': False,
        }).data
        return Response(data)

    @action(detail=True, methods=['post'], url_path='generate')
    def generate(self, request, pk=None):
        import hashlib
        from api.services.resume_analysis import extract_resume_text, _build_task_context
        from api.services.resume_generation import generate_improved_resume

        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)

        force_refresh = request.query_params.get('refresh') == '1'
        fingerprint = hashlib.md5(str(resume.uploaded_at).encode()).hexdigest()

        try:
            existing = resume.generated
            if not force_refresh and existing.source_fingerprint == fingerprint:
                data = GeneratedResumeSerializer({
                    'content': existing.content,
                    'updated_at': existing.updated_at,
                    'source_fingerprint': existing.source_fingerprint,
                    'is_cached': True,
                }).data
                return Response(data)
        except GeneratedResume.DoesNotExist:
            pass

        try:
            resume_text = extract_resume_text(resume)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Text extraction failed for resume {resume.id}: {e}")
            return Response({"error": "Could not read resume file."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if not resume_text.strip():
            return Response({"error": "Resume appears to be empty or unreadable."}, status=status.HTTP_400_BAD_REQUEST)

        task_context = _build_task_context(request.user)

        # Include prior analysis hints if available
        analysis_hints = None
        try:
            a = resume.analysis
            analysis_hints = {
                'suggestions': a.suggestions,
                'accomplishments': a.accomplishments,
                'bullet_rewrites': a.bullet_rewrites,
            }
        except ResumeAnalysis.DoesNotExist:
            pass

        try:
            content = generate_improved_resume(resume_text, task_context, analysis_hints)
        except Exception as e:
            logger.error(f"AI generation failed for resume {resume.id}: {e}")
            return Response({"error": "AI generation failed. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)

        generated, _ = GeneratedResume.objects.update_or_create(
            resume=resume,
            defaults={'content': content, 'source_fingerprint': fingerprint, 'user': request.user},
        )

        data = GeneratedResumeSerializer({
            'content': generated.content,
            'updated_at': generated.updated_at,
            'source_fingerprint': generated.source_fingerprint,
            'is_cached': False,
        }).data
        return Response(data)

    @action(detail=True, methods=['get'], url_path='generate/download')
    def generate_download(self, request, pk=None):
        from api.services.resume_generation import content_to_docx

        resume = self._get_resume_or_404(request, pk)
        if resume is None:
            return Response({"error": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            generated = resume.generated
        except GeneratedResume.DoesNotExist:
            return Response({"error": "No generated resume found. Run generation first."}, status=status.HTTP_404_NOT_FOUND)

        try:
            docx_bytes = content_to_docx(generated.content)
        except Exception as e:
            logger.error(f"DOCX conversion failed for resume {resume.id}: {e}")
            return Response({"error": "Could not create DOCX file."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        filename = f"{resume.title or 'resume'}_improved.docx"
        response = FileResponse(
            io.BytesIO(docx_bytes),
            as_attachment=True,
            filename=filename,
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
        return response

    @action(detail=False, methods=['post'], url_path='generate-new')
    def generate_new(self, request):
        import hashlib
        from api.services.resume_analysis import _build_task_context
        from api.services.resume_generation import generate_resume_from_scratch

        force_refresh = request.query_params.get('refresh') == '1'

        user = request.user
        user_info = {
            'name': user.get_full_name() or user.username,
            'email': user.email,
            'phone': request.query_params.get('phone', ''),
            'location': request.query_params.get('location', ''),
        }

        task_context = _build_task_context(user)
        user_info_str = f"{user_info.get('phone', '')}:{user_info.get('location', '')}"
        fingerprint = hashlib.md5((task_context + user_info_str).encode()).hexdigest()

        try:
            existing = GeneratedResume.objects.get(user=request.user, resume__isnull=True)
            if not force_refresh and existing.source_fingerprint == fingerprint:
                data = GeneratedResumeSerializer({
                    'content': existing.content,
                    'updated_at': existing.updated_at,
                    'source_fingerprint': existing.source_fingerprint,
                    'is_cached': True,
                }).data
                return Response(data)
        except GeneratedResume.DoesNotExist:
            pass

        if not task_context.strip():
            return Response(
                {"error": "No work history found. Complete some tasks first, then try again."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            content = generate_resume_from_scratch(task_context, user_info)
        except Exception as e:
            logger.error(f"AI generation from scratch failed for user {request.user.id}: {e}")
            return Response({"error": "AI generation failed. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)

        generated, _ = GeneratedResume.objects.update_or_create(
            user=request.user,
            resume=None,
            defaults={'content': content, 'source_fingerprint': fingerprint},
        )

        data = GeneratedResumeSerializer({
            'content': generated.content,
            'updated_at': generated.updated_at,
            'source_fingerprint': generated.source_fingerprint,
            'is_cached': False,
        }).data
        return Response(data)

    @action(detail=False, methods=['get'], url_path='generate-new/download')
    def generate_new_download(self, request):
        from api.services.resume_generation import content_to_docx

        try:
            generated = GeneratedResume.objects.get(user=request.user, resume__isnull=True)
        except GeneratedResume.DoesNotExist:
            return Response({"error": "No generated resume found. Run generation first."}, status=status.HTTP_404_NOT_FOUND)

        try:
            docx_bytes = content_to_docx(generated.content)
        except Exception as e:
            logger.error(f"DOCX conversion failed (scratch) for user {request.user.id}: {e}")
            return Response({"error": "Could not create DOCX file."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        response = FileResponse(
            io.BytesIO(docx_bytes),
            as_attachment=True,
            filename='generated_resume.docx',
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
        return response