from itertools import batched

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, transaction

from checks.models import Channel, Check, Flip, Notification, Ping, Project


def key_map(model, *fields):
    target = {tuple(key): pk for pk, *key in model.objects.values_list("pk", *fields)}
    rows = model.objects.using("source").values_list("pk", *fields)
    return {pk: target[tuple(key)] for pk, *key in rows if tuple(key) in target}


class Command(BaseCommand):
    help = "将 HC_SQLITE_SOURCE 中的数据导入已建表的空 MySQL 数据库"

    def handle(self, **options):
        if connections["default"].vendor != "mysql" or "source" not in connections:
            raise CommandError("请配置 MySQL 目标和只读 HC_SQLITE_SOURCE。")
        tables = [
            Group, User, User.groups.through, Group.permissions.through,
            User.user_permissions.through, Project, Check, Ping, Flip, Channel,
            Notification, LogEntry,
        ]
        with transaction.atomic(using="source"), transaction.atomic():
            if any(model.objects.exists() for model in tables):
                raise CommandError("目标库已有数据，导入已停止。")
            if Notification.objects.using("source").filter(status__in=["queued", "retrying", "sending"]).exists():
                raise CommandError("源库仍有待发通知，请先处理完再迁移。")
            # Fresh migrations can assign different IDs to permissions and types.
            mapping = {
                "content_type_id": key_map(ContentType, "app_label", "model"),
                "permission_id": key_map(Permission, "content_type__app_label", "content_type__model", "codename"),
            }
            for model in tables:
                rows = model.objects.using("source").order_by("pk").values()
                count = 0
                for batch in batched(rows.iterator(), 500):
                    for row in batch:
                        for field, ids in mapping.items():
                            if row.get(field) is not None:
                                if row[field] not in ids:
                                    raise CommandError(f"{model._meta.label} 无法匹配 {field}")
                                row[field] = ids[row[field]]
                    model.objects.bulk_create([model(**row) for row in batch])
                    count += len(batch)
                if model.objects.count() != count:
                    raise CommandError(f"{model._meta.label} 记录数校验失败")
                self.stdout.write(f"{model._meta.label} {count}")
        self.stdout.write(self.style.SUCCESS("导入并核对完成，请重新登录。"))
