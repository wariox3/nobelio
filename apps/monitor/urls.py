"""Rutas de la app monitor. Montadas bajo /api/monitor/ en config/urls.py."""
from django.urls import path

from apps.monitor.views import MonitorView

urlpatterns = [
    path("", MonitorView.as_view(), name="monitor"),
]
