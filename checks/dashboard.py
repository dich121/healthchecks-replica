from datetime import UTC, timedelta
from functools import wraps
from itertools import chain

from django.contrib import messages
from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.db.models.functions import TruncHour
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .availability import availability
from .forms import ChannelForm, CheckForm, ProjectForm
from .models import Channel, Check, Flip, Notification, Ping, Project, WorkerStatus


def register(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = UserCreationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        login(request, form.save())
        return redirect("home")
    return render(request, "checks/auth.html", {"form": form, "register": True})


def projects_for(user):
    projects = Project.objects.select_related("owner").order_by("pk")
    return projects if user.is_superuser else projects.filter(owner=user)


@login_required
def home(request):
    projects = projects_for(request.user)
    project = projects.filter(pk=request.session.get("project")).first() or projects.first()
    if project:
        return redirect("overview", project.pk)
    return redirect("new_project")


@login_required
def new_project(request):
    projects = projects_for(request.user)
    project = projects.filter(pk=request.session.get("project")).first() or projects.first()
    data = request.POST if request.method == "POST" else None
    form = ProjectForm(data, instance=Project(owner=request.user))
    if form.is_valid():
        try:
            with transaction.atomic():
                created = form.save()
        except IntegrityError:
            form.add_error("name", "你已创建同名项目。")
        else:
            return redirect("overview", created.pk)
    return render(request, "checks/form.html", {
        "title": "新建项目", "form": form, "projects": projects, "project": project,
    })


def project_page(view):
    @login_required
    @wraps(view)
    def scoped(request, project_id, **kwargs):
        projects = projects_for(request.user)
        project = get_object_or_404(projects, pk=project_id)
        if request.headers.get("X-Dashboard-Refresh") != "1" and request.session.get("project") != project.pk:
            request.session["project"] = project.pk
        context = {
            "project": project, "projects": projects, "now": timezone.localtime(),
            "worker_online": WorkerStatus.online(), "email_preview": not settings.EMAIL_HOST,
        }
        return view(request, context, **kwargs)
    return scoped


def activity_chart(request, pings, now):
    daily = request.GET.get("range") == "7d"
    if daily:
        step, size = timedelta(days=1), 7
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        step, size = timedelta(hours=1), 24
        end = now.replace(minute=0, second=0, microsecond=0)
    start = end - step * (size - 1)
    buckets = pings.filter(received_at__gte=start, received_at__lte=now).annotate(
        bucket=TruncHour("received_at", tzinfo=UTC)
    ).values("bucket").annotate(total=Count("id")).order_by("bucket")
    # Group in UTC so MySQL works without preloaded named time zones.
    counts = {}
    for row in buckets:
        stamp = timezone.localtime(row["bucket"])
        if daily:
            stamp = stamp.replace(hour=0)
        counts[stamp] = counts.get(stamp, 0) + row["total"]
    points = []
    for i in range(size):
        stamp = start + step * i
        points.append({
            "label": stamp.strftime("%m/%d" if daily else "%H:%M"),
            "count": counts.get(stamp, 0),
        })
    return {"points": points, "daily": daily, "total": sum(counts.values())}


def timeline(pings, flips, limit):
    labels = {
        Flip.Kind.TIMEOUT: "任务超时", Flip.Kind.RECOVERY: "恢复正常",
        Flip.Kind.PAUSE: "暂停监控", Flip.Kind.RESUME: "恢复监控",
    }
    events = chain(
        ({"time": p.received_at, "check": p.owner, "kind": "ping", "label": "收到心跳"}
         for p in pings.select_related("owner")[:limit]),
        ({"time": f.occurred_at, "check": f.owner, "kind": f.kind,
          "label": labels[f.kind]}
         for f in flips.select_related("owner")[:limit]),
    )
    return sorted(events, key=lambda event: event["time"], reverse=True)[:limit]


@project_page
def overview(request, context):
    project = context["project"]
    checks = project.check_set.order_by(F("down_since").asc(nulls_last=True), "pk")
    stats = checks.aggregate(
        total=Count("pk"),
        pending=Count("pk", filter=Q(last_ping=None, paused_at=None)),
        paused=Count("pk", filter=Q(paused_at__isnull=False)),
        down=Count("pk", filter=Q(down_since__isnull=False)),
    )
    stats["up"] = stats["total"] - stats["pending"] - stats["down"] - stats["paused"]
    pings = Ping.objects.filter(owner__project=project)
    flips = Flip.objects.filter(owner__project=project)
    context.update(
        section="overview", title="监控概览", checks=checks[:6],
        **stats,
        chart=activity_chart(request, pings, context["now"]), events=timeline(pings, flips, 5),
    )
    return render(request, "checks/overview.html", context)


@project_page
def checks(request, context):
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "")
    items = context["project"].check_set.filter(name__icontains=query).order_by(
        F("down_since").asc(nulls_last=True), "pk"
    )
    if state == "down":
        items = items.filter(down_since__isnull=False)
    elif state == "up":
        items = items.filter(last_ping__isnull=False, down_since=None, paused_at=None)
    elif state == "pending":
        items = items.filter(last_ping=None, paused_at=None)
    elif state == "paused":
        items = items.filter(paused_at__isnull=False)
    page = Paginator(items, 25).get_page(request.GET.get("page"))
    context.update(section="checks", title="检查项", checks=page, page=page, q=query, state=state)
    return render(request, "checks/list.html", context)


@project_page
def detail(request, context, pk):
    check = get_object_or_404(context["project"].check_set, pk=pk)
    context.update(
        section="checks", title=check.name, check=check,
        address=request.build_absolute_uri(check.ping_path),
        chart=activity_chart(request, check.pings, context["now"]),
        events=timeline(check.pings, check.flips, 30),
        uptime_week=availability(check, context["now"], 7),
        uptime_month=availability(check, context["now"], 30),
    )
    return render(request, "checks/detail.html", context)


@project_page
def history(request, context, pk):
    check = get_object_or_404(context["project"].check_set, pk=pk)
    changes = request.GET.get("type") == "changes"
    records = check.flips.all() if changes else check.pings.all()
    context.update(
        section="checks", title=check.name, check=check, changes=changes,
        page=Paginator(records, 30).get_page(request.GET.get("page")),
    )
    return render(request, "checks/history.html", context)


@require_POST
@project_page
def monitoring(request, context, pk):
    project = context["project"]
    check = get_object_or_404(project.check_set, pk=pk)
    check.set_paused(request.resolver_match.url_name == "pause")
    return redirect("detail", project.pk, check.pk)


@project_page
def edit_check(request, context, pk=None):
    project = context["project"]
    check = get_object_or_404(project.check_set, pk=pk) if pk else Check(project=project)
    form = CheckForm(request.POST if request.method == "POST" else None, instance=check)
    if form.is_valid():
        if pk:
            # Keep any heartbeats or state changes received during the edit.
            check.save(update_fields=form.changed_data)
        else:
            form.save()
        messages.success(request, "检查项已保存")
        return redirect("detail", project.pk, check.pk)
    context.update(section="checks", title="编辑检查项" if pk else "新建检查项", form=form)
    return render(request, "checks/form.html", context)


@project_page
def channels(request, context):
    items = context["project"].channel_set.select_related("target").order_by("name")
    context.update(section="channels", title="通知渠道", channels=items)
    return render(request, "checks/list.html", context)


@project_page
def edit_channel(request, context, pk=None):
    project = context["project"]
    permission = "checks.change_channel" if pk else "checks.add_channel"
    if not request.user.has_perm(permission):
        raise PermissionDenied
    channel = get_object_or_404(project.channel_set, pk=pk) if pk else Channel(project=project)
    form = ChannelForm(request.POST if request.method == "POST" else None, instance=channel)
    if form.is_valid():
        if not pk or form.has_changed():
            form.save()
        messages.success(request, "通知渠道已保存")
        return redirect("channels", project.pk)
    context.update(section="channels", title="编辑通知渠道" if pk else "新建通知渠道", form=form)
    return render(request, "checks/form.html", context)


@project_page
def notifications(request, context):
    items = Notification.objects.filter(flip__owner__project=context["project"]).select_related("flip__owner")
    status = request.GET.get("status", "")
    if status in Notification.Status.values:
        items = items.filter(status=status)
    target = request.GET.get("check", "")
    if target.isascii() and target.isdigit() and len(target) < 19:
        items = items.filter(flip__owner_id=int(target))
    page = Paginator(items, 25).get_page(request.GET.get("page"))
    context.update(
        section="notifications", title="通知记录", page=page,
        statuses=Notification.Status.choices, status=status, target=target,
        targets=context["project"].check_set.only("pk", "name").order_by("name"),
    )
    return render(request, "checks/list.html", context)
