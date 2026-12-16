from django.contrib import admin

from .models import Patient, PatientAccessGrant
from .permissions import is_internal_professional


class InternalProfessionalAdmin(admin.ModelAdmin):
    """Cadastros de apoio: alem da permissao Django, so profissional interno (nunca CLI)."""

    def has_view_permission(self, request, obj=None):
        return is_internal_professional(request.user) and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return is_internal_professional(request.user) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return is_internal_professional(request.user) and super().has_change_permission(
            request, obj
        )

    def has_delete_permission(self, request, obj=None):
        return is_internal_professional(request.user) and super().has_delete_permission(
            request, obj
        )


@admin.register(Patient)
class PatientAdmin(admin.ModelAdmin):
    list_display = ("id", "full_name", "identifier_type", "birth_date", "active", "created_at")
    list_filter = ("identifier_type", "sex", "active")
    search_fields = ("full_name", "identifier")
    readonly_fields = ("id", "created_at", "updated_at")


@admin.register(PatientAccessGrant)
class PatientAccessGrantAdmin(admin.ModelAdmin):
    list_display = ("id", "patient", "user", "granted_by", "expires_at", "created_at")
    search_fields = ("user__username", "granted_by__username")
    readonly_fields = ("id", "created_at")
