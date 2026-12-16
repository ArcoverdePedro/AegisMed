import uuid
from datetime import timedelta

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aegis_med.tests.helpers import make_user

from ..models import Drug, Lot, StockItem, StockMovement

TEST_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=TEST_STORAGES)
class LotReceiveViewTests(TestCase):
    def setUp(self):
        admin = make_user("rx-lot-admin", role="ADM")
        admin.is_superuser = True
        admin.save(update_fields=["is_superuser"])
        self.pharmacist = make_user("rx-lot-pharmacist", role="FUNC")
        self.pharmacist.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="prescription",
                codename__in=["view_pharmacy_stock", "manage_pharmacy_stock"],
            )
        )
        self.drug = Drug.objects.create(
            code="RX-LOT-001",
            name="Dipirona sintética",
            presentation="500 mg comprimido",
            dispense_unit="comprimido",
        )
        self.url = reverse("prescription:lot_receive")
        self.client.force_login(self.pharmacist)

    def payload(self, **overrides):
        data = {
            "operation_key": str(uuid.uuid4()),
            "drug": str(self.drug.pk),
            "storage_location": "  Farmácia   central ",
            "lot_number": " L2026A ",
            "expires_on": (timezone.localdate() + timedelta(days=180)).isoformat(),
            "quantity": "120",
            "entry_document": "NF 4512",
            "confirm": "on",
        }
        return data | overrides

    def test_requires_manage_stock_permission(self):
        viewer = make_user("rx-lot-viewer", role="FUNC")
        self.client.force_login(viewer)

        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.payload()).status_code, 403)
        self.assertFalse(Lot.objects.exists())

    def test_creates_stock_item_lot_and_receipt_movement(self):
        response = self.client.post(self.url, self.payload())

        self.assertRedirects(response, reverse("prescription:pharmacy_stock"))
        lot = Lot.objects.select_related("stock_item").get()
        self.assertEqual(lot.lot_number, "L2026A")
        self.assertEqual(lot.stock_item.storage_location, "Farmácia central")
        self.assertEqual(lot.quantity_available, 120)
        movement = StockMovement.objects.get(lot=lot)
        self.assertEqual(movement.movement_type, StockMovement.Type.RECEIPT)
        self.assertEqual(movement.actor, self.pharmacist)
        self.assertIn("NF 4512", movement.reason)

    def test_resubmit_with_same_operation_key_does_not_duplicate_stock(self):
        data = self.payload()
        self.client.post(self.url, data)
        response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Lot.objects.get().quantity_available, 120)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_reuses_existing_stock_item_and_rejects_duplicate_lot(self):
        self.client.post(self.url, self.payload())
        response = self.client.post(self.url, self.payload(quantity="10"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lote já cadastrado neste local")
        self.assertEqual(StockItem.objects.count(), 1)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_rejects_expired_lot(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        response = self.client.post(self.url, self.payload(expires_on=yesterday))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lote vencido não pode entrar no estoque")
        self.assertFalse(Lot.objects.exists())

    def test_inactive_drug_is_not_offered(self):
        self.drug.active = False
        self.drug.save()
        response = self.client.post(self.url, self.payload())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Lot.objects.exists())
