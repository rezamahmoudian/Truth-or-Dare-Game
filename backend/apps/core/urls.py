from django.urls import path

from apps.core import views

app_name = "core"

urlpatterns = [
    path("health/worker/", views.worker_health, name="worker-health"),
    path("health/", views.health, name="health"),
]
