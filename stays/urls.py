from django.urls import path

from . import views

urlpatterns = [
    path("", views.stays_page, name="stays"),
]
