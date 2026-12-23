"""Rutas de la app informes. Montadas bajo /api/informes/ en config/urls.py."""
from django.urls import path

from apps.informes.views import ConsumoView

urlpatterns = [
    path("consumo/", ConsumoView.as_view(), name="informe-consumo"),
]
