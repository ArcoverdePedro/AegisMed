from django.contrib import admin

from apps.clinical.pep.admin import InternalProfessionalAdmin

from .models import ImagingExam


@admin.register(ImagingExam)
class ImagingExamAdmin(InternalProfessionalAdmin):
    list_display = ["code", "name", "active"]
    list_filter = ["active"]
    search_fields = ["code", "name"]
