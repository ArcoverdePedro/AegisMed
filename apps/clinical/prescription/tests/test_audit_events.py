from datetime import timedelta
from decimal import Decimal

from auditlog.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import Drug, StockMovement
from ..stock_services import adjust_stock, create_lot, create_stock_item

User = get_user_model()

TEST_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=TEST_STORAGES)
class DrugCatalogAuditTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="rx-catalog-audit-admin",
            password="test-password",
            nivel_permissao="ADM",
        )
        self.viewer = User.objects.create_user(
            username="rx-catalog-audit-viewer",
            password="test-password",
            nivel_permissao="FUNC",
        )
        self.manager = User.objects.create_user(
            username="rx-catalog-audit-manager",
            password="test-password",
            nivel_permissao="FUNC",
        )
        view_permission = Permission.objects.get(
            codename="view_drug",
            content_type__app_label="prescription",
        )
        manage_permission = Permission.objects.get(
            codename="manage_drug_catalog",
            content_type__app_label="prescription",
        )
        self.viewer.user_permissions.add(view_permission)
        self.manager.user_permissions.add(view_permission, manage_permission)
        self.drugs = [
            Drug.objects.create(
                code=f"RX-AUDIT-DRUG-{index:02d}",
                name=f"Medicamento Auditoria {index:02d}",
                presentation="Apresentação sintética",
                dispense_unit="unidade",
            )
            for index in range(31)
        ]

    def test_catalog_page_audits_only_drugs_rendered_on_current_page(self):
        self.client.force_login(self.viewer)
        response = self.client.get(reverse("prescription:drug_catalog"))

        self.assertEqual(response.status_code, 200)
        drug_content_type = ContentType.objects.get_for_model(Drug)
        entries = LogEntry.objects.filter(
            content_type=drug_content_type,
            action=LogEntry.Action.ACCESS,
            actor=self.viewer,
        )
        self.assertEqual(entries.count(), 30)
        self.assertFalse(entries.filter(object_pk=str(self.drugs[-1].pk)).exists())

        response = self.client.get(reverse("prescription:drug_catalog") + "?page=2")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            LogEntry.objects.filter(
                content_type=drug_content_type,
                object_pk=str(self.drugs[-1].pk),
                action=LogEntry.Action.ACCESS,
                actor=self.viewer,
            ).exists()
        )

    def test_catalog_create_and_update_are_attributed_to_authenticated_actor(self):
        self.client.force_login(self.manager)
        create_response = self.client.post(
            reverse("prescription:drug_create"),
            data={
                "code": "RX-AUDIT-HTTP-CREATE",
                "name": "Medicamento Auditoria HTTP",
                "presentation": "Comprimido",
                "strength_text": "10 mg",
                "route_hint": "Oral",
                "dispense_unit": "unidade",
                "active": "on",
            },
        )

        self.assertEqual(create_response.status_code, 302)
        drug = Drug.objects.get(code="RX-AUDIT-HTTP-CREATE")
        drug_content_type = ContentType.objects.get_for_model(Drug)
        self.assertTrue(
            LogEntry.objects.filter(
                content_type=drug_content_type,
                object_pk=str(drug.pk),
                action=LogEntry.Action.CREATE,
                actor=self.manager,
            ).exists()
        )

        update_response = self.client.post(
            reverse("prescription:drug_update", kwargs={"pk": drug.pk}),
            data={
                "code": drug.code,
                "name": drug.name,
                "presentation": "Comprimido revestido",
                "strength_text": drug.strength_text,
                "route_hint": drug.route_hint,
                "dispense_unit": drug.dispense_unit,
                "active": "on",
            },
        )

        self.assertEqual(update_response.status_code, 302)
        self.assertTrue(
            LogEntry.objects.filter(
                content_type=drug_content_type,
                object_pk=str(drug.pk),
                action=LogEntry.Action.UPDATE,
                actor=self.manager,
            ).exists()
        )


@override_settings(STORAGES=TEST_STORAGES)
class PharmacyStockAuditTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="rx-stock-audit-admin",
            password="test-password",
            nivel_permissao="ADM",
        )
        self.viewer = User.objects.create_user(
            username="rx-stock-audit-viewer",
            password="test-password",
            nivel_permissao="FUNC",
        )
        view_permission = Permission.objects.get(
            codename="view_pharmacy_stock",
            content_type__app_label="prescription",
        )
        self.viewer.user_permissions.add(view_permission)
        self.drug = Drug.objects.create(
            code="RX-AUDIT-STOCK",
            name="Medicamento Sintético Auditoria",
            presentation="Apresentação sintética",
            dispense_unit="unidade",
        )
        self.stock = create_stock_item(
            actor=self.admin,
            drug_id=self.drug.pk,
            storage_location="Farmácia auditoria",
            minimum_level=Decimal("2"),
        )
        self.lot = create_lot(
            actor=self.admin,
            stock_item_id=self.stock.pk,
            lot_number="AUDIT-LOT-1",
            expires_on=timezone.localdate() + timedelta(days=60),
            initial_quantity=Decimal("5"),
        )

    def test_stock_page_audits_stock_and_lot_reads(self):
        self.client.force_login(self.viewer)
        response = self.client.get(reverse("prescription:pharmacy_stock"))

        self.assertEqual(response.status_code, 200)
        for instance in (self.stock, self.lot):
            content_type = ContentType.objects.get_for_model(instance.__class__)
            self.assertTrue(
                LogEntry.objects.filter(
                    content_type=content_type,
                    object_pk=str(instance.pk),
                    action=LogEntry.Action.ACCESS,
                    actor=self.viewer,
                ).exists()
            )

    def test_stock_adjustment_audit_excludes_free_text_reason(self):
        movement = adjust_stock(
            lot_id=self.lot.pk,
            actor=self.admin,
            quantity_delta=Decimal("-1"),
            reason="Justificativa livre que não deve ser copiada para auditlog genérico",
        )
        content_type = ContentType.objects.get_for_model(StockMovement)
        entry = LogEntry.objects.filter(
            content_type=content_type,
            object_pk=str(movement.pk),
            action=LogEntry.Action.CREATE,
        ).latest("timestamp")

        self.assertNotIn("reason", entry.changes or {})
