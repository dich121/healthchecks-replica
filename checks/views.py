from django.db import DatabaseError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import Check, WorkerStatus


@never_cache
def health(request):
    try:
        online = WorkerStatus.online()
    except DatabaseError:
        return JsonResponse({"status": "database_unavailable"}, status=503)
    return JsonResponse({"status": "ok" if online else "worker_stale"}, status=200 if online else 503)


# Scripts use the unique URL, without a browser session or CSRF cookie.
@csrf_exempt
@never_cache
@require_http_methods(["GET", "POST"])
def ping(request, code):
    check = get_object_or_404(Check, code=code)
    check.record_ping()
    return HttpResponse("OK", content_type="text/plain")
