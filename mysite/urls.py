from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("aegis-admin/", admin.site.urls),
    path("", include("apps.pwa.urls")),
    path("", include("apps.clinical.pep.urls")),
    path("", include("apps.clinical.adt.urls")),
    path("", include("apps.clinical.prescription.urls")),
    path("", include("apps.clinical.nursing.urls")),
    path("", include("apps.interoperability.urls")),
    path("", include("apps.compliance.urls")),
    path("", include("apps.clinical.lis.urls")),
    path("", include("apps.clinical.ris.urls")),
    path("", include("apps.clinical.scheduling.urls")),
    path("", include("apps.admin.inventory.urls")),
    path("", include("apps.admin.hr.urls")),
    path("", include("apps.admin.indicators.urls")),
    path("", include("aegis_med.urls")),
]
