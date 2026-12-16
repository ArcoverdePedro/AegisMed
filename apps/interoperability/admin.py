from django import forms
from django.contrib import admin

from aegis_med.models import CustomUser
from apps.clinical.pep.admin import InternalProfessionalAdmin

from .models import LaboratorySource


class LaboratorySourceForm(forms.ModelForm):
    class Meta:
        model = LaboratorySource
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["operators"].queryset = CustomUser.objects.filter(
            nivel_permissao__in=["ADM", "FUNC"]
        )


@admin.register(LaboratorySource)
class LaboratorySourceAdmin(InternalProfessionalAdmin):
    form = LaboratorySourceForm
    list_display = ["code", "active"]
    list_filter = ["active"]
    filter_horizontal = ["operators"]
