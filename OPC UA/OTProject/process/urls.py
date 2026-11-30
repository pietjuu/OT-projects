from django.urls import path

from . import api, views

app_name = "process"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("api/status/", api.status, name="api_status"),
    path("api/history/", api.history, name="api_history"),
    path("api/events/", api.events, name="api_events"),
    path("api/valve/", api.valve, name="api_valve"),
    path("api/pump/", api.pump, name="api_pump"),
    path("api/mixer/", api.mixer, name="api_mixer"),
    path("api/settings/", api.settings, name="api_settings"),
    path("api/batch/start/", api.batch_start, name="api_batch_start"),
    path("api/batch/stop/", api.batch_stop, name="api_batch_stop"),
    path("api/estop/reset/", api.estop_reset, name="api_estop_reset"),
]
