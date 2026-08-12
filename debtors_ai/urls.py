from django.contrib import admin
from django.urls import path

urlpatterns = [
    path("admin/", admin.site.urls),
    # The debtors app's own routes are added as the domain is ported across.
]
