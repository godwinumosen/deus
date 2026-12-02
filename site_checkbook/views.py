import logging
logger = logging.getLogger(__name__)
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from deus import settings
#from site_checkbook.utils import send_submission_notification
from site_checkbook.utils import (
    send_submission_notification,
    send_activity_notification,
    send_activity_review_notification,
)
from django.contrib.auth.views import PasswordChangeView
from django.urls import reverse, reverse_lazy
from django.conf import settings
from .forms import ChecklistResponseForm, ChecklistSubmissionForm, ProjectForm, SiteActivityForm
from .models import ActivityPhoto, Checklist, ChecklistResponse, ChecklistSubmission, Project, SiteActivity
from .permissions import can_manage_projects, is_hr_reviewer
import io

from xml.sax.saxutils import escape

from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    KeepTogether,
)


@login_required
def dashboard(request):
    user = request.user
    reviewer = is_hr_reviewer(user)

    if reviewer:
        projects = Project.objects.filter(is_active=True)

        activities = SiteActivity.objects.select_related(
            "project",
            "engineer",
        )
    else:
        projects = Project.objects.filter(
            engineers=user,
            is_active=True,
        ).distinct()

        activities = SiteActivity.objects.filter(
            engineer=user,
            project__in=projects,
        ).select_related(
            "project",
            "engineer",
        )

    activities = activities.order_by(
        "-activity_date",
        "-created_at",
    )

    today = timezone.localdate()

    # Active departments with active checklists only.
    checklist_categories = (
        Department.objects
        .filter(
            is_active=True,
            checklists__is_active=True,
        )
        .distinct()
        .prefetch_related("checklists")
        .order_by("name")
    )
    my_checklist_submissions = (
        ChecklistSubmission.objects
        .filter(engineer=user)
        .select_related("checklist", "project")
        .order_by("-inspection_date", "-pk")[:10]
    )

    context = {
        "projects": projects,
        "activities": activities[:10],
        "total_projects": projects.count(),
        "total_activities": activities.count(),
        "pending_reviews": activities.filter(
            status="submitted",
        ).count(),
        "today_activities": activities.filter(
            activity_date=today,
        ).count(),
        "is_reviewer": reviewer,
        "can_manage_projects": can_manage_projects(user),
        "checklist_categories": checklist_categories,
        "my_checklist_submissions": my_checklist_submissions,
    }
       

    return render(
        request,
        "site_checkbook/dashboard.html",
        context,
    )



@login_required
def create_activity(request):
    if request.method == "POST":
        form = SiteActivityForm(
            request.POST,
            request.FILES,
            user=request.user,
        )

        if form.is_valid():
            try:
                with transaction.atomic():
                    activity = form.save(commit=False)
                    activity.engineer = request.user
                    activity.status = "submitted"
                    activity.save()

                    for image in request.FILES.getlist("photos"):
                        ActivityPhoto.objects.create(
                            activity=activity,
                            image=image,
                        )

                    # Send email only after successful database commit.
                    transaction.on_commit(
                        lambda: send_activity_notification(
                            activity,
                            request,
                        )
                    )

                messages.success(
                    request,
                    "Your site activity report has been submitted successfully.",
                )

                return redirect("site_checkbook:dashboard")

            except Exception:
                logger.exception("Failed to save site activity report.")

                messages.error(
                    request,
                    "Your report could not be submitted. Please try again.",
                )

    else:
        form = SiteActivityForm(user=request.user)

    return render(
        request,
        "site_checkbook/create_activity.html",
        {
            "form": form,
            "is_reviewer": is_hr_reviewer(request.user),
            "can_manage_projects": can_manage_projects(request.user),
        },
    )




@login_required
def activity_detail(request, pk):
    activity = get_object_or_404(
        SiteActivity.objects.select_related(
            "project", "engineer"
        ).prefetch_related("photos"),
        pk=pk,
    )

    reviewer = is_hr_reviewer(request.user)

    if not reviewer and activity.engineer_id != request.user.pk:
        raise PermissionDenied

    return render(
        request,
        "site_checkbook/activity_detail.html",
        {
            "activity": activity,
            "is_reviewer": reviewer,
            "can_manage_projects": can_manage_projects(request.user),
        },
    )



@login_required
@require_POST
def review_activity(request, pk):

    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    activity = get_object_or_404(
        SiteActivity.objects.select_related(
            "project",
            "engineer",
        ),
        pk=pk,
    )

    if activity.status != "submitted":
        messages.warning(
            request,
            "Only submitted reports can be reviewed.",
        )
        return redirect(
            "site_checkbook:activity_detail",
            pk=activity.pk,
        )

    action = request.POST.get("action")

    if action not in ["approve", "return"]:
        messages.error(request, "Invalid review action.")
        return redirect(
            "site_checkbook:activity_detail",
            pk=activity.pk,
        )

    try:
        with transaction.atomic():

            if action == "approve":
                activity.status = "reviewed"

            elif action == "return":
                activity.status = "returned"

            activity.save(
                update_fields=["status", "updated_at"]
            )

            transaction.on_commit(
                lambda: send_activity_review_notification(activity)
            )

        if action == "approve":
            messages.success(
                request,
                "Report reviewed successfully. Engineer notification has been queued.",
            )

        else:
            messages.warning(
                request,
                "Report returned for correction. Engineer notification has been queued.",
            )

    except Exception:
        logger.exception(
            "Failed to review activity report %s",
            activity.pk,
        )

        messages.error(
            request,
            "The report review could not be saved.",
        )

    return redirect(
        "site_checkbook:activity_detail",
        pk=activity.pk,
    )



@login_required
def project_list(request):
    if not can_manage_projects(request.user):
        raise PermissionDenied

    projects = Project.objects.prefetch_related("engineers").all()

    return render(
        request,
        "site_checkbook/project_list.html",
        {
            "projects": projects,
            "is_reviewer": is_hr_reviewer(request.user),
            "can_manage_projects": True,
        },
    )


@login_required
def create_project(request):
    if not can_manage_projects(request.user):
        raise PermissionDenied

    if request.method == "POST":
        form = ProjectForm(request.POST)

        if form.is_valid():
            form.save()

            messages.success(
                request,
                "Project created and engineers assigned successfully.",
            )

            return redirect("site_checkbook:project_list")
    else:
        form = ProjectForm()

    return render(
        request,
        "site_checkbook/project_form.html",
        {
            "form": form,
            "is_reviewer": is_hr_reviewer(request.user),
            "can_manage_projects": True,
        },
    )



@login_required
def edit_activity(request, pk):
    reviewer = is_hr_reviewer(request.user)

    activity = get_object_or_404(
        SiteActivity.objects.select_related("project", "engineer"),
        pk=pk,
    )

    # Engineers can edit only their own draft or returned reports.
    if not reviewer:
        if activity.engineer_id != request.user.pk:
            raise PermissionDenied

        if activity.status not in ["draft", "returned"]:
            messages.error(
                request,
                "You can only edit draft reports or reports returned for correction.",
            )
            return redirect(
                "site_checkbook:activity_detail",
                pk=activity.pk,
            )

    if request.method == "POST":
        form = SiteActivityForm(
            request.POST,
            request.FILES,
            instance=activity,
            user=request.user,
        )

        if form.is_valid():
            form.save()

            messages.success(
                request,
                "Your report has been updated successfully."
                if not reviewer
                else "The site report has been corrected successfully.",
            )

            return redirect(
                "site_checkbook:activity_detail",
                pk=activity.pk,
            )
    else:
        form = SiteActivityForm(
            instance=activity,
            user=request.user,
        )

    return render(
        request,
        "site_checkbook/edit_activity.html",
        {
            "form": form,
            "activity": activity,
            "is_reviewer": reviewer,
            "can_manage_projects": can_manage_projects(request.user),
        },
    )



@login_required
def review_queue(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    status_filter = request.GET.get("status", "all")

    activities = (
        SiteActivity.objects
        .select_related("project", "engineer")
        .order_by("-activity_date", "-created_at")
    )

    if status_filter == "submitted":
        activities = activities.filter(status="submitted")
    elif status_filter == "reviewed":
        activities = activities.filter(status="reviewed")
    elif status_filter == "returned":
        activities = activities.filter(status="returned")
    else:
        status_filter = "all"

    context = {
        "activities": activities,
        "pending_count": SiteActivity.objects.filter(status="submitted").count(),
        "is_reviewer": True,
        "can_manage_projects": can_manage_projects(request.user),
        "status_filter": status_filter,
    }

    return render(
        request,
        "site_checkbook/review_queue.html",
        context,
    )



@login_required
@require_POST
def delete_activity(request, activity_id):
    if not is_hr_reviewer(request.user):
        messages.error(request, "You are not allowed to delete reports.")
        return redirect("site_checkbook:dashboard")

    activity = get_object_or_404(
        SiteActivity,
        pk=activity_id,
    )

    activity.delete()

    messages.success(request, "Weekly report deleted successfully.")

    return redirect("site_checkbook:reviews")




@login_required
def create_checklist_submission(request, submission_id=None):
    """Create a checklist or correct a checklist returned by HR."""

    is_post = request.method == "POST"
    editing = submission_id is not None

    if editing:
        submission = get_object_or_404(
            ChecklistSubmission,
            pk=submission_id,
            engineer=request.user,
            status="returned",
        )
    else:
        submission = None

    submission_form = ChecklistSubmissionForm(
        request.POST if is_post else None,
        instance=submission,
        user=request.user,
    )

    if editing:
        submission_form.fields["checklist"].disabled = True

    checklist = submission.checklist if editing else None
    response_forms = []

    if is_post and not editing:
        checklist_id = request.POST.get("checklist")
        if checklist_id:
            checklist = Checklist.objects.filter(
                pk=checklist_id,
                is_active=True,
                department__is_active=True,
            ).first()
    elif not is_post and not editing:
        checklist_id = request.GET.get("checklist")
        if checklist_id:
            checklist = Checklist.objects.filter(
                pk=checklist_id,
                is_active=True,
                department__is_active=True,
            ).first()

    questions = (
        list(checklist.questions.all().order_by("order", "id"))
        if checklist else []
    )

    existing_responses = {
        response.question_id: response
        for response in ChecklistResponse.objects.filter(
            submission=submission
        )
    } if editing else {}

    if is_post and "load_checklist" in request.POST and not editing:
        if not submission_form.is_valid():
            messages.error(request, "Please check the inspection details.")
        elif not checklist:
            messages.error(request, "Please select a valid, active checklist.")
        elif not questions:
            messages.warning(
                request,
                "This checklist has no questions yet. Please contact HR.",
            )

    bind_answers = is_post and "submit_checklist" in request.POST

    for question in questions:
        response_form = ChecklistResponseForm(
            request.POST if bind_answers else None,
            instance=existing_responses.get(question.pk),
            prefix=f"question_{question.pk}",
        )
        response_form.fields["answer"].required = question.is_required
        response_forms.append((question, response_form))

    if bind_answers:
        print("POST LOCATION:", request.POST.get("current_location"))
        print("ALL POST DATA:", request.POST.dict())
        if not submission_form.is_valid():
            messages.error(
                request,
                "Please correct the inspection details before submitting.",
            )
        elif not checklist:
            messages.error(
                request,
                "Please select a valid checklist and load its questions.",
            )
        elif (
            submission_form.cleaned_data["checklist"].pk != checklist.pk
        ):
            messages.error(
                request,
                "The selected checklist does not match the loaded questions. "
                "Please load the questions again.",
            )
        elif not response_forms:
            messages.error(
                request,
                "This checklist has no questions to submit.",
            )
        elif all(form.is_valid() for _, form in response_forms):
            try:
                with transaction.atomic():
                    saved_submission = submission_form.save(commit=False)

                    if not editing:
                        saved_submission.engineer = request.user

                    saved_submission.status = "submitted"
                    saved_submission.review_comments = ""
                    saved_submission.reviewed_at = None
                    saved_submission.save()

                    for question, response_form in response_forms:
                        response = response_form.save(commit=False)
                        response.submission = saved_submission
                        response.question = question
                        response.save()

                    # Send notification after the database transaction commits.
                    transaction.on_commit(
                        lambda: send_submission_notification(
                            saved_submission,
                            request
                        )
                    )

                messages.success(
                    request,
                    "Your checklist has been submitted successfully for managements review.",
                )
                return redirect("site_checkbook:dashboard")

            except Exception:
                messages.error(
                    request,
                    "The checklist could not be saved. Please try again "
                    "and check the server error log if the problem continues.",
                )
        else:
            messages.error(
                request,
                "Please answer all required questions before submitting.",
            )

    return render(
        request,
        "site_checkbook/checklist_submission_form.html",
        {
            "submission_form": submission_form,
            "checklist": checklist,
            "response_forms": response_forms,
            "submission": submission,
            "is_editing": editing,
            "is_reviewer": is_hr_reviewer(request.user),
            "can_manage_projects": can_manage_projects(request.user),
        },
    )


@login_required
def edit_checklist_submission(request, submission_id):
    """Open a returned checklist for correction."""
    return create_checklist_submission(request, submission_id=submission_id)




@login_required
def edit_checklist(request, checklist_id):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    checklist = get_object_or_404(
        Checklist.objects.select_related("department").prefetch_related("questions"),
        pk=checklist_id,
    )

    departments = Department.objects.all().order_by("name")

    questions = list(
        checklist.questions.all().order_by("order", "id")
    )

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        description = request.POST.get("description", "").strip()
        department_id = request.POST.get("department", "")

        question_ids = request.POST.getlist("question_id")
        question_texts = request.POST.getlist("question_text")
        required_indexes = set(
            request.POST.getlist("question_required")
        )

        department = Department.objects.filter(
            pk=department_id
        ).first()

        rows = [
            {
                "id": question_ids[i] if i < len(question_ids) else "",
                "text": question_texts[i].strip(),
                "required": str(i) in required_indexes,
            }
            for i in range(len(question_texts))
        ]

        errors = []

        if not title:
            errors.append("Checklist title is required.")

        if not department:
            errors.append("Please select a valid department.")

        if not rows or not any(row["text"] for row in rows):
            errors.append("Add at least one inspection question.")

        if any(not row["text"] for row in rows):
            errors.append("Every question must have text.")

        existing_questions = {
            str(question.pk): question
            for question in questions
        }

        # Reject question IDs that do not belong to this checklist.
        for row in rows:
            if row["id"] and row["id"] not in existing_questions:
                errors.append(
                    "An invalid question was submitted. Please reload the page."
                )
                break

        if errors:
            for error in errors:
                messages.error(request, error)

            return render(
                request,
                "site_checkbook/edit_checklist.html",
                {
                    "checklist": checklist,
                    "departments": departments,
                    "question_rows": rows,
                },
            )

        try:
            with transaction.atomic():
                checklist.title = title
                checklist.description = description
                checklist.department = department
                checklist.save()

                retained_ids = set()

                for index, row in enumerate(rows, start=1):
                    question = existing_questions.get(row["id"])

                    if question is None:
                        question = ChecklistQuestion(
                            checklist=checklist
                        )

                    question.question_text = row["text"]
                    question.is_required = row["required"]
                    question.order = index
                    question.save()

                    retained_ids.add(question.pk)

                # Remove omitted questions only when no saved responses
                # depend on them. Preserve historical inspection data.
                protected_questions = []

                for question in questions:
                    if question.pk in retained_ids:
                        continue

                    if question.responses.exists():
                        protected_questions.append(question)
                    else:
                        question.delete()

            messages.success(
                request,
                "Checklist updated successfully."
            )

            if protected_questions:
                messages.warning(
                    request,
                    "Some removed questions were retained because "
                    "they are linked to existing inspection responses. "
                    "Your historical inspection records were preserved."
                )

            return redirect("site_checkbook:manage_checklists")

        except Exception:
            messages.error(
                request,
                "The checklist could not be updated. Please try again."
            )

            return render(
                request,
                "site_checkbook/edit_checklist.html",
                {
                    "checklist": checklist,
                    "departments": departments,
                    "question_rows": rows,
                },
            )

    question_rows = [
        {
            "id": question.pk,
            "text": question.question_text,
            "required": question.is_required,
        }
        for question in questions
    ]

    return render(
        request,
        "site_checkbook/edit_checklist.html",
        {
            "checklist": checklist,
            "departments": departments,
            "question_rows": question_rows,
        },
    )



from django.forms import inlineformset_factory
from .models import Department, Checklist, ChecklistQuestion
from .permissions import is_hr_reviewer


ChecklistQuestionFormSet = inlineformset_factory(
    Checklist,
    ChecklistQuestion,
    fields=("question_text", "is_required", "order"),
    extra=3,
    can_delete=True,
)


@login_required
def manage_checklists(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    departments = Department.objects.all().order_by("name")
    checklists = Checklist.objects.select_related(
        "department"
    ).prefetch_related("questions")

    return render(
        request,
        "site_checkbook/manage_checklists.html",
        {
            "departments": departments,
            "checklists": checklists,
            "is_reviewer": True,
            "can_manage_projects": can_manage_projects(request.user),
        },
    )


@login_required
def create_department(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()

        if name:
            department, created = Department.objects.get_or_create(
                name=name,
                defaults={"description": description, "is_active": True},
            )
            if created:
                messages.success(request, "Department created.")
            else:
                messages.warning(request, "That department already exists.")
        else:
            messages.error(request, "Enter a department name.")

    return redirect("site_checkbook:manage_checklists")


@login_required
def create_checklist_frontend(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        description = request.POST.get("description", "").strip()
        department_id = request.POST.get("department")

        department = Department.objects.filter(
            pk=department_id,
            is_active=True,
        ).first() if department_id else None

        if not title or not department:
            messages.error(
                request,
                "Enter a checklist title and select an active department.",
            )
            return redirect("site_checkbook:manage_checklists")

        checklist = Checklist.objects.create(
            title=title,
            description=description,
            department=department,
            is_active=True,
        )

        question_texts = request.POST.getlist("question_text")
        required_values = request.POST.getlist("question_required")

        order = 1
        for index, text_value in enumerate(question_texts):
            text_value = text_value.strip()
            if text_value:
                ChecklistQuestion.objects.create(
                    checklist=checklist,
                    question_text=text_value,
                    is_required=str(index) in required_values,
                    order=order,
                )
                order += 1

        messages.success(request, "Checklist and questions created.")
        return redirect("site_checkbook:manage_checklists")

    return redirect("site_checkbook:manage_checklists")




@login_required
def edit_project(request, pk):
    if not can_manage_projects(request.user):
        raise PermissionDenied

    project = get_object_or_404(Project, pk=pk)

    if request.method == "POST":
        form = ProjectForm(request.POST, instance=project)

        if form.is_valid():
            form.save()

            messages.success(
                request,
                f"Project {project.project_code} updated successfully.",
            )
            return redirect("site_checkbook:project_list")
    else:
        form = ProjectForm(instance=project)

    return render(
        request,
        "site_checkbook/project_form.html",
        {
            "form": form,
            "project": project,
            "is_reviewer": is_hr_reviewer(request.user),
            "can_manage_projects": True,
            "page_title": "Edit Project",
            "submit_text": "Save Changes",
        },
    )

def is_hr_reviewer(user):
    """
    Only HR, Supervisors and superusers can review engineer checklists.
    """
    return (
        user.is_authenticated
        and (
            user.is_superuser
            or user.groups.filter(name__in=["HR", "Supervisors"]).exists()
        )
    )


@login_required
def checklist_review_queue(request):
    """
    Show engineers' submitted checklists to HR and Supervisors.
    """
    if not is_hr_reviewer(request.user):
        messages.error(
            request,
            "You do not have permission to review inspection checklists."
        )
        return redirect("site_checkbook:dashboard")

    submissions = (
        ChecklistSubmission.objects
        .select_related(
            "checklist",
            "engineer",
            "project",
        )
        .order_by("-submitted_at", "-inspection_date", "-pk")
    )

    status_filter = request.GET.get("status", "submitted")

    valid_statuses = {"submitted", "reviewed", "returned", "all"}

    if status_filter not in valid_statuses:
        status_filter = "submitted"

    if status_filter != "all":
        submissions = submissions.filter(status=status_filter)

    context = {
        "submissions": submissions,
        "status_filter": status_filter,
        "pending_count": ChecklistSubmission.objects.filter(
            status="submitted"
        ).count(),
        "reviewed_count": ChecklistSubmission.objects.filter(
            status="reviewed"
        ).count(),
        "returned_count": ChecklistSubmission.objects.filter(
            status="returned"
        ).count(),
    }

    return render(
        request,
        "site_checkbook/checklist_review_queue.html",
        context,
    )


@login_required
def checklist_review_detail(request, submission_id):
    """
    Display one engineer's submitted checklist and its answers.
    """
    if not is_hr_reviewer(request.user):
        messages.error(
            request,
            "You do not have permission to review inspection checklists."
        )
        return redirect("site_checkbook:dashboard")

    submission = get_object_or_404(
        ChecklistSubmission.objects.select_related(
            "checklist",
            "engineer",
            "project",
        ),
        pk=submission_id,
    )

    responses = (
        ChecklistResponse.objects
        .filter(submission=submission)
        .select_related("question")
        .order_by("question__order", "question_id")
    )

    is_hr_user = (
        request.user.is_superuser
        or request.user.groups.filter(name="HR").exists()
    )

    is_supervisor = (
        not is_hr_user
        and request.user.groups.filter(name="Supervisors").exists()
    )

    context = {
        "submission": submission,
        "responses": responses,
        "is_hr_user": is_hr_user,
        "is_supervisor": is_supervisor,
    }

    return render(
        request,
        "site_checkbook/checklist_review_detail.html",
        context,
    )



@login_required
def download_checklist_pdf(request, submission_id):
    """
    Allow HR, Supervisors and superusers to download
    an engineer's submitted checklist as a PDF.
    """

    if not is_hr_reviewer(request.user):
        messages.error(
            request,
            "You do not have permission to download inspection checklists."
        )
        return redirect("site_checkbook:dashboard")

    submission = get_object_or_404(
        ChecklistSubmission.objects.select_related(
            "checklist",
            "checklist__department",
            "engineer",
            "project",
        ),
        pk=submission_id,
    )

    responses = (
        ChecklistResponse.objects
        .filter(submission=submission)
        .select_related("question")
        .order_by("question__order", "question_id")
    )

    # Create PDF in memory
    buffer = io.BytesIO()

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )

    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontSize=17,
        leading=22,
        textColor=colors.HexColor("#04245c"),
        alignment=TA_CENTER,
        spaceAfter=8,
    )

    heading_style = ParagraphStyle(
        "SectionHeading",
        parent=styles["Heading2"],
        fontSize=12,
        textColor=colors.HexColor("#04245c"),
        spaceBefore=12,
        spaceAfter=8,
    )

    normal_style = ParagraphStyle(
        "ReportNormal",
        parent=styles["Normal"],
        fontSize=9,
        leading=13,
    )

    question_style = ParagraphStyle(
        "QuestionStyle",
        parent=normal_style,
        fontSize=9,
        leading=13,
    )

    small_style = ParagraphStyle(
        "SmallStyle",
        parent=normal_style,
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#475569"),
    )

    def safe_text(value):
        """Safely format database text for ReportLab."""
        return escape(str(value or "—")).replace("\n", "<br/>")

    story = []

    # Report title
    story.append(
        Paragraph("DEUS MAGNUS", title_style)
    )
    story.append(
        Paragraph("SITE CHECKBOOK - INSPECTION REPORT", heading_style)
    )
    story.append(Spacer(1, 8))

    # Submission information
    engineer_name = (
        submission.engineer.get_full_name()
        or submission.engineer.username
    )

    submitted_at = (
        submission.submitted_at.strftime("%d %B %Y, %H:%M")
        if submission.submitted_at
        else "—"
    )

    inspection_date = (
        submission.inspection_date.strftime("%d %B %Y")
        if submission.inspection_date
        else "—"
    )

    department = (
        submission.checklist.department.name
        if submission.checklist.department
        else "—"
    )

    
    details = [
        [
            Paragraph("<b>Engineer</b>", normal_style),
            Paragraph(safe_text(engineer_name), normal_style),
            Paragraph("<b>Project</b>", normal_style),
            Paragraph(safe_text(submission.project.name), normal_style),
        ],
        [
            Paragraph("<b>Checklist</b>", normal_style),
            Paragraph(safe_text(submission.checklist.title), normal_style),
            Paragraph("<b>Department</b>", normal_style),
            Paragraph(safe_text(department), normal_style),
        ],
        [
            Paragraph("<b>Inspection Date</b>", normal_style),
            Paragraph(safe_text(inspection_date), normal_style),
            Paragraph("<b>Submitted At</b>", normal_style),
            Paragraph(safe_text(submitted_at), normal_style),
        ],
        [
            Paragraph("<b>Current Inspection Location</b>", normal_style),
            Paragraph(
                safe_text(submission.current_location or "Location not provided"),
                normal_style
            ),
            Paragraph("<b>Current Status</b>", normal_style),
            Paragraph(safe_text(submission.status.title()), normal_style),
        ],
     
    ]


    details_table = Table(
        details,
        colWidths=[28 * mm, 57 * mm, 28 * mm, 57 * mm],
    )

    details_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f4f7fb")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dbe3ed")),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#dbe3ed")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))

    story.append(details_table)
    story.append(Spacer(1, 15))

    # Inspection answers
    story.append(
        Paragraph("INSPECTION QUESTIONS AND ANSWERS", heading_style)
    )

    if responses.exists():

        for index, response in enumerate(responses, start=1):

            answer = response.answer or "No answer"

            if answer.lower() == "na":
                answer = "N/A"

            question_content = [
                Paragraph(
                    f"<b>{index}. {safe_text(response.question.question_text)}</b>",
                    question_style,
                ),
                Spacer(1, 4),
                Paragraph(
                    f"<b>Answer:</b> {safe_text(answer)}",
                    normal_style,
                ),
                Spacer(1, 3),
                Paragraph(
                    f"<b>Engineer Comment:</b> "
                    f"{safe_text(response.comments or 'No comment provided.')}",
                    small_style,
                ),
            ]

            if response.question.is_required:
                question_content.append(
                    Paragraph("<b>Required question</b>", small_style)
                )

            story.append(KeepTogether(question_content))
            story.append(Spacer(1, 10))

    else:
        story.append(
            Paragraph(
                "No saved responses were found for this submission.",
                normal_style,
            )
        )

    # managements review comments
    story.append(
        Paragraph(" MANAGEMENTS REVIEW COMMENTS", heading_style)
    )

    story.append(
        Paragraph(
            safe_text(
                submission.review_comments or "No management review comments recorded."
            ),
            normal_style,
        )
    )

    story.append(Spacer(1, 20))

    story.append(
        Paragraph(
            "Generated by Deus Magnus Site Checkbook",
            small_style,
        )
    )

    # Build the PDF
    document.build(story)

    pdf_data = buffer.getvalue()
    buffer.close()

    response = HttpResponse(
        pdf_data,
        content_type="application/pdf",
    )

    response["Content-Disposition"] = (
        f'attachment; filename="checklist-{submission.pk}.pdf"'
    )

    return response




@login_required
@require_POST
def review_checklist_submission(request, submission_id):
    """
    HR and Supervisors can review a checklist.
    Their comments are saved separately.
    """

    if not is_hr_reviewer(request.user):
        messages.error(
            request,
            "You do not have permission to review inspection checklists."
        )
        return redirect("site_checkbook:dashboard")

    is_hr_user = (
        request.user.is_superuser
        or request.user.groups.filter(name="HR").exists()
    )

    is_supervisor = (
        not is_hr_user
        and request.user.groups.filter(name="Supervisors").exists()
    )

    if not is_hr_user and not is_supervisor:
        messages.error(request, "You do not have permission to review.")
        return redirect("site_checkbook:dashboard")

    action = request.POST.get("action")

    if is_hr_user:
        review_comments = request.POST.get("review_comments", "").strip()
        comment_field = "review_comments"
    else:
        review_comments = request.POST.get(
            "supervisor_review_comments", ""
        ).strip()
        comment_field = "supervisor_review_comments"

    submission = get_object_or_404(
        ChecklistSubmission.objects.select_related(
            "checklist",
            "engineer",
            "project",
        ),
        pk=submission_id,
    )

    if action not in {"reviewed", "returned"}:
        messages.error(request, "Invalid checklist review action.")
        return redirect(
            "site_checkbook:checklist_review_detail",
            submission_id=submission.pk,
        )

    if action == "returned" and not review_comments:
        messages.error(
            request,
            "Please explain what the engineer needs to correct."
        )
        return redirect(
            "site_checkbook:checklist_review_detail",
            submission_id=submission.pk,
        )

    with transaction.atomic():
        submission.status = action
        setattr(submission, comment_field, review_comments)

        if is_hr_user:
            if action == "reviewed":
                submission.reviewed_at = timezone.now()
            else:
                submission.reviewed_at = None

            update_fields = [
                "status",
                "review_comments",
                "reviewed_at",
            ]
        else:
            update_fields = [
                "status",
                "supervisor_review_comments",
            ]

        submission.save(update_fields=update_fields)

    # Keep the existing HR email notification.
    if is_hr_user:
        engineer_email = submission.engineer.email

        if engineer_email:
            if action == "reviewed":
                subject = "Checklist Reviewed Successfully"

                message = f"""
Hello {submission.engineer.username},

Your site checklist has been reviewed successfully by HR.

Project: {submission.project.name}
Checklist: {submission.checklist.title}

Status: REVIEWED

Thank you.
Deus Magnus Site Checkbook
"""
            else:
                subject = "Checklist Returned for Correction"

                message = f"""
Hello {submission.engineer.username},

Your site checklist has been returned for correction by HR.

Project: {submission.project.name}
Checklist: {submission.checklist.title}

Managements Comments:
{review_comments}

Please log in to your Site Checkbook account,
make the necessary corrections and resubmit.

Thank you.
Deus Magnus Site Checkbook
"""

            try:
                send_mail(
                    subject=subject,
                    message=message,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[engineer_email],
                    fail_silently=False,
                )

                messages.success(
                    request,
                    f"Review saved and notification sent to {engineer_email}."
                )

            except Exception:
                messages.warning(
                    request,
                    "Review saved, but the email could not be sent. "
                    "Please check your email configuration."
                )
        else:
            messages.warning(
                request,
                "Review saved, but this engineer has no email address registered."
            )
    else:
        messages.success(request, "Supervisor review comments saved.")

    return redirect("site_checkbook:checklist_review_queue")


class CustomPasswordChangeView(PasswordChangeView):
    template_name = "site_checkbook/password_change_form.html"

    success_url = reverse_lazy(
        "site_checkbook:password_change_done"
    )

    def form_valid(self, form):
        response = super().form_valid(form)

        engineer = self.request.user

        if engineer.email:
            try:
                login_url = self.request.build_absolute_uri(
                    reverse("site_checkbook:login")
                )

                send_mail(
                    subject="Your Site Checkbook Password Has Been Changed",
                    message=f"""
Hello {engineer.get_full_name() or engineer.username},

Your Deus Magnus Site Checkbook password has been successfully changed.

If you made this change, no further action is required.

If you did not change your password, please contact the administrator immediately.

You can access your Site Checkbook account here:

{login_url}

Regards,
Deus Magnus Team
                    """,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[engineer.email],
                    fail_silently=False,
                )

                logger.info(
                    "Password change email sent to %s",
                    engineer.email,
                )

            except Exception:
                logger.exception(
                    "Could not send password change email to %s",
                    engineer.email,
                )

        return response
