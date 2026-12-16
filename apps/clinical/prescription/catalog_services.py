from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from .models import Drug, Interaction
from .permissions import can_manage_reference_data


class CatalogStateError(RuntimeError):
    """Conflito de governança seguro, sem detalhes internos."""


def _require_catalog_management(actor):
    if not can_manage_reference_data(actor):
        raise PermissionDenied


def _reference_approval(*, actor, active):
    if not active:
        return None, None
    return actor, timezone.now()


def _normalize_drug_values(
    *,
    code,
    name,
    presentation,
    strength_text,
    route_hint,
    dispense_unit,
):
    return {
        "code": (code or "").strip().upper(),
        "name": " ".join((name or "").split()),
        "presentation": " ".join((presentation or "").split()),
        "strength_text": " ".join((strength_text or "").split()),
        "route_hint": " ".join((route_hint or "").split()),
        "dispense_unit": " ".join((dispense_unit or "").split()),
    }


def _require_new_reference_version_for_reactivation(reference):
    if reference.approved_at is not None and not reference.active:
        raise CatalogStateError(
            "Referência já aprovada e posteriormente desativada não pode ser reativada; cadastre uma nova versão."
        )


@transaction.atomic
def create_drug(
    *,
    actor,
    code,
    name,
    presentation,
    dispense_unit,
    strength_text="",
    route_hint="",
    active=True,
):
    _require_catalog_management(actor)
    return Drug.objects.create(
        code=code,
        name=name,
        presentation=presentation,
        strength_text=strength_text,
        route_hint=route_hint,
        dispense_unit=dispense_unit,
        active=active,
    )


@transaction.atomic
def update_drug(
    *,
    drug_id,
    actor,
    code,
    name,
    presentation,
    dispense_unit,
    strength_text="",
    route_hint="",
    active=True,
):
    """Atualiza catálogo sem reescrever significado histórico já prescrito."""
    _require_catalog_management(actor)
    drug = Drug.objects.select_for_update().get(pk=drug_id)
    incoming = _normalize_drug_values(
        code=code,
        name=name,
        presentation=presentation,
        strength_text=strength_text,
        route_hint=route_hint,
        dispense_unit=dispense_unit,
    )
    if drug.request_items.exists() and any(
        getattr(drug, field) != value for field, value in incoming.items()
    ):
        raise CatalogStateError(
            "Medicamento já utilizado em prescrição não pode ter seus dados clínicos reescritos; desative-o e cadastre uma nova referência."
        )

    for field, value in incoming.items():
        setattr(drug, field, value)
    drug.active = active
    drug.save()
    return drug


@transaction.atomic
def create_interaction_reference(
    *,
    actor,
    drug_a_id,
    drug_b_id,
    severity,
    blocking,
    summary,
    reference_source,
    reference_version,
    active=False,
):
    _require_catalog_management(actor)
    approved_by, approved_at = _reference_approval(actor=actor, active=active)
    interaction = Interaction(
        drug_a_id=drug_a_id,
        drug_b_id=drug_b_id,
        severity=severity,
        blocking=blocking,
        summary=summary,
        reference_source=reference_source,
        reference_version=reference_version,
        approved_by=approved_by,
        approved_at=approved_at,
        active=active,
    )
    interaction.save()
    return interaction


@transaction.atomic
def set_reference_active(model, *, pk, actor, active):
    """Ativa/desativa Interaction ou DoseRule; reativar exige nova versao aprovada."""
    _require_catalog_management(actor)
    reference = model.objects.select_for_update().get(pk=pk)
    if reference.active == active:
        return reference
    if active:
        _require_new_reference_version_for_reactivation(reference)
        reference.approved_by = actor
        reference.approved_at = timezone.now()
    reference.active = active
    reference.save()
    return reference
