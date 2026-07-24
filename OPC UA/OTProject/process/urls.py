from django.urls import path

from . import api, views

app_name = "process"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("api/status/", api.status, name="api_status"),
    path("api/valve/", api.valve, name="api_valve"),
    path("api/pump/", api.pump, name="api_pump"),
    path("api/history/", api.history, name="api_history"),
]