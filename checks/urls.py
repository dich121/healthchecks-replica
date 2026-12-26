from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from . import dashboard

urlpatterns = [
    path("", dashboard.home, name="home"),
    path("login/", LoginView.as_view(template_name="checks/auth.html", redirect_authenticated_user=True), name="login"),
    path("register/", dashboard.register, name="register"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("projects/new/", dashboard.new_project, name="new_project"),
    path("p/<int:project_id>/", dashboard.overview, name="overview"),
    path("p/<int:project_id>/checks/", dashboard.checks, name="checks"),
    path("p/<int:project_id>/checks/new/", dashboard.edit_check, name="new_check"),
    path("p/<int:project_id>/checks/<int:pk>/", dashboard.detail, name="detail"),
    path("p/<int:project_id>/checks/<int:pk>/history/", dashboard.history, name="history"),
    path("p/<int:project_id>/checks/<int:pk>/edit/", dashboard.edit_check, name="edit_check"),
    path("p/<int:project_id>/checks/<int:pk>/pause/", dashboard.monitoring, name="pause"),
    path("p/<int:project_id>/checks/<int:pk>/resume/", dashboard.monitoring, name="resume"),
    path("p/<int:project_id>/channels/", dashboard.channels, name="channels"),
    path("p/<int:project_id>/channels/new/", dashboard.edit_channel, name="new_channel"),
    path("p/<int:project_id>/channels/<int:pk>/", dashboard.edit_channel, name="edit_channel"),
    path("p/<int:project_id>/notifications/", dashboard.notifications, name="notifications"),
]
