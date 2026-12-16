from django.contrib import admin

from apps.clinical.pep.admin import InternalProfessionalAdmin

from .models import LabTest


@admin.register(LabTest)
class LabTestAdmin(InternalProfessionalAdmin):
    list_display = ["code", "name", "specimen_type", "active"]
    list_filter = ["active"]
    search_fields = ["code", "name"]
