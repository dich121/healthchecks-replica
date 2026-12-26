from django.contrib import admin
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .models import Channel, Check, Flip, Notification, Ping, Project


admin.site.register(Project)


@admin.register(Check)
class CheckAdmin(admin.ModelAdmin):
    list_display = ("name", "project", "state", "period", "cron", "grace", "last_ping", "deadline", "history", "changes")
    readonly_fields = ("state", "last_ping", "deadline", "down_since", "history", "changes")
    list_filter = ("project",)

    @admin.display(description="当前状态")
    def state(self, obj):
        return obj.status

    @admin.display(description="超时检查时间")
    def deadline(self, obj):
        return obj.alert_after

    @admin.display(description="心跳记录")
    def history(self, obj):
        if not obj.pk:
            return "保存后可查看"
        url = reverse("admin:checks_ping_changelist")
        return format_html('<a href="{}?owner__id__exact={}">查看记录</a>', url, obj.pk)

    @admin.display(description="状态变化")
    def changes(self, obj):
        if not obj.pk:
            return "保存后可查看"
        url = reverse("admin:checks_flip_changelist")
        return format_html('<a href="{}?owner__id__exact={}">查看变化</a>', url, obj.pk)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj:
            context["ping_url"] = request.build_absolute_uri(obj.ping_path)
        return super().render_change_form(request, context, add, change, form_url, obj)

    def save_model(self, request, obj, form, change):
        if change:
            # A concurrent ping may have advanced last_ping while editing.
            obj.save(update_fields=form.changed_data)
        else:
            super().save_model(request, obj, form, change)

    def response_add(self, request, obj, post_url_continue=None):
        url = request.build_absolute_uri(obj.ping_path)
        self.message_user(request, format_html("心跳地址：<code>{}</code>", url))
        return super().response_add(request, obj, post_url_continue)


class ReadOnlyHistoryAdmin(admin.ModelAdmin):
    list_select_related = ("owner",)
    list_display_links = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ping)
class PingAdmin(ReadOnlyHistoryAdmin):
    list_display = ("owner", "received_at")


@admin.register(Flip)
class FlipAdmin(ReadOnlyHistoryAdmin):
    list_display = ("owner", "kind", "occurred_at")
    list_filter = ("kind",)


@admin.register(Channel)
class ChannelAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "project", "target", "enabled")
    list_filter = ("enabled", "kind", "project")
    list_select_related = ("project", "target")
    empty_value_display = "整个项目"

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "target":
            field.queryset = field.queryset.select_related("project")
            field.label_from_instance = lambda obj: f"{obj.project} / {obj.name}"
        return field


@admin.register(Notification)
class NotificationAdmin(ReadOnlyHistoryAdmin):
    list_display = ("queued_at", "flip", "channel_name", "status", "attempts", "next_attempt_at", "detail")
    list_display_links = ("queued_at",)
    list_select_related = ("flip__owner", "channel")
    list_filter = ("status", "flip__kind", "flip__owner__project")
    actions = ["retry_failed"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm("checks.change_notification")

    @admin.action(description="重新发送所选失败通知")
    def retry_failed(self, request, queryset):
        reset = queryset.filter(status=Notification.Status.FAILED).update(
            status=Notification.Status.QUEUED,
            attempts=0,
            next_attempt_at=timezone.now(),
            started_at=None,
            finished_at=None,
            detail="管理员已重新排队",
        )
        self.message_user(request, f"已重新排队 {reset} 条失败通知。")
