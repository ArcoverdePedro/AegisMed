from django.contrib import admin

from apps.clinical.pep.admin import InternalProfessionalAdmin

from .models import InventoryItem, StockLocation, Supplier


@admin.register(InventoryItem)
class InventoryItemAdmin(InternalProfessionalAdmin):
    list_display = ["code", "name", "unit", "active"]
    list_filter = ["active"]
    search_fields = ["code", "name"]


@admin.register(StockLocation)
class StockLocationAdmin(InventoryItemAdmin):
    list_display = ["code", "name", "active"]


@admin.register(Supplier)
class SupplierAdmin(InventoryItemAdmin):
    list_display = ["document", "name", "active"]
    search_fields = ["document", "name"]
