from concurrent.futures import ThreadPoolExecutor
from threading import Event

from django.core.management.base import BaseCommand
from django.db import OperationalError, close_old_connections
from django.db.models import Q
from django.utils import timezone

from checks.models import Check, WorkerStatus
from checks.notifications import dispatch_pending


def scan_timeouts():
    now = timezone.now()
    active = Check.objects.filter(
        Q(next_scan__lte=now) | Q(next_scan=None),
        last_ping__isnull=False, down_since=None, paused_at=None,
    )
    # Finish reading each batch before updating the same SQLite table.
    count = 0
    last_id = 0
    while batch := list(active.filter(pk__gt=last_id).order_by("pk")[:500]):
        for check in batch:
            if check.mark_timeout(now, scanning=True):
                count += 1
        last_id = batch[-1].pk
    return count


def send_batch():
    close_old_connections()
    try:
        dispatch_pending()
    finally:
        close_old_connections()


class Command(BaseCommand):
    help = "每 5 秒检查超时任务并发送故障和恢复通知"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="只检查一次")

    def handle(self, *args, **options):
        if options["once"]:
            self.stdout.write(f"新增超时记录：{scan_timeouts()}")
            dispatch_pending()
            return

        self.run_loop(Event())

    def run_loop(self, stop):
        self.stdout.write("正在监控心跳和发送通知，每 5 秒检查一次。按 Ctrl+C 停止。")
        # Slow SMTP or HTTP requests must not block timeout detection.
        with ThreadPoolExecutor(max_workers=1) as sender:
            self.monitor(sender, stop)

    def monitor(self, sender, stop):
        delivery = None
        try:
            while not stop.is_set():
                close_old_connections()
                try:
                    count = scan_timeouts()
                    if count:
                        self.stdout.write(f"新增超时记录：{count}")
                    if delivery and delivery.done():
                        completed, delivery = delivery, None
                        completed.result()
                    if delivery is None:
                        delivery = sender.submit(send_batch)
                    WorkerStatus.objects.update_or_create(pk=1, defaults={"last_scan": timezone.now()})
                except OperationalError as error:
                    self.stderr.write(f"数据库访问失败，5 秒后重试。{error}")
                stop.wait(5)
        except KeyboardInterrupt:
            self.stdout.write("监控已停止。")
