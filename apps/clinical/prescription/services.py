from auditlog.context import set_actor
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.clinical.pep.models import Encounter

from .models import Drug, MedicationRequest, MedicationRequestItem, MedicationSafetyReview
from .permissions import (
    can_cancel_prescription,
    can_prescribe_for_encounter,
    can_validate_prescription,
)
from .safety import record_medication_safety_review


class PrescriptionStateError(RuntimeError):
    """Conflito de estado seguro, sem detalhes internos ou PHI."""


class PrescriptionItemError(PrescriptionStateError):
    pass


class PrescriptionValidationError(PrescriptionStateError):
    def __init__(self, message, *, review_id=None):
        super().__init__(message)
        self.review_id = review_id


def _require_author(request, actor):
    if request.authored_by_id != actor.pk:
        raise PermissionDenied


def _require_prescribe_access(request, actor):
    if not can_prescribe_for_encounter(actor, request.encounter):
        raise PermissionDenied
    _require_author(request, actor)


def create_medication_request(*, encounter_id, actor, replaces_id=None):
    """Cria uma prescrição em DRAFT para um encontro aberto e autorizado."""
    with transaction.atomic():
        encounter = (
            Encounter.objects.select_for_update()
            .select_related("patient")
            .get(pk=encounter_id)
        )
        if not can_prescribe_for_encounter(actor, encounter):
            raise PermissionDenied
        if encounter.status != Encounter.Status.OPEN:
            raise PrescriptionStateError("A prescrição exige encontro aberto.")

        replaces = None
        if replaces_id:
            replaces = (
                MedicationRequest.objects.select_for_update()
                .select_related("encounter__patient")
                .get(pk=replaces_id)
            )
            if not can_prescribe_for_encounter(actor, replaces.encounter):
                raise PermissionDenied
            if replaces.encounter_id != encounter.pk:
                raise PrescriptionStateError(
                    "A prescrição substituída deve pertencer ao mesmo encontro."
                )
            if replaces.status == MedicationRequest.Status.DRAFT:
                raise PrescriptionStateError(
                    "Um rascunho deve ser editado diretamente, não substituído."
                )
            if replaces.replacements.exists():
                raise PrescriptionStateError(
                    "A prescrição informada já possui uma substituição."
                )

        with set_actor(actor):
            return MedicationRequest.objects.create(
                encounter=encounter,
                authored_by=actor,
                replaces=replaces,
            )


def add_medication_request_item(
    *,
    request_id,
    actor,
    drug_id,
    dose,
    dose_unit,
    route,
    frequency,
    sequence,
    duration_value=None,
    duration_unit="",
    instructions="",
):
    """Adiciona item somente enquanto a prescrição permanece em DRAFT."""
    with transaction.atomic():
        request = (
            MedicationRequest.objects.select_for_update()
            .select_related("encounter__patient")
            .get(pk=request_id)
        )
        _require_prescribe_access(request, actor)
        if request.status != MedicationRequest.Status.DRAFT:
            raise PrescriptionStateError(
                "Itens só podem ser alterados enquanto a prescrição está em rascunho."
            )
        if request.encounter.status != Encounter.Status.OPEN:
            raise PrescriptionStateError("O encontro não está mais aberto.")

        max_items = int(getattr(settings, "RX_MAX_ITEMS_PER_REQUEST", 50))
        if request.items.count() >= max_items:
            raise PrescriptionItemError(
                "A prescrição atingiu o limite máximo de itens permitido."
            )

        drug = Drug.objects.get(pk=drug_id)
        if not drug.active:
            raise PrescriptionItemError("Medicamento inativo não pode ser prescrito.")
        if request.items.filter(drug=drug).exists():
            raise PrescriptionItemError(
                "O mesmo medicamento não pode ser incluído duas vezes no mesmo rascunho."
            )

        with set_actor(actor):
            return MedicationRequestItem.objects.create(
                medication_request=request,
                drug=drug,
                dose=dose,
                dose_unit=dose_unit,
                route=route,
                frequency=frequency,
                duration_value=duration_value,
                duration_unit=duration_unit,
                instructions=instructions,
                sequence=sequence,
            )


def remove_medication_request_item(*, request_id, item_id, actor):
    """Remove item apenas do rascunho do próprio prescritor."""
    with transaction.atomic():
        request = (
            MedicationRequest.objects.select_for_update()
            .select_related("encounter__patient")
            .get(pk=request_id)
        )
        _require_prescribe_access(request, actor)
        if request.status != MedicationRequest.Status.DRAFT:
            raise PrescriptionStateError("Itens submetidos não podem ser removidos.")
        item = request.items.select_for_update().get(pk=item_id)
        with set_actor(actor):
            item.delete()


def submit_medication_request(*, request_id, actor):
    """Faz a transição DRAFT -> SUBMITTED e congela a edição comum."""
    with transaction.atomic():
        request = (
            MedicationRequest.objects.select_for_update()
            .select_related("encounter__patient")
            .get(pk=request_id)
        )
        _require_prescribe_access(request, actor)
        if request.status != MedicationRequest.Status.DRAFT:
            raise PrescriptionStateError("A prescrição não está em rascunho.")
        if request.encounter.status != Encounter.Status.OPEN:
            raise PrescriptionStateError("O encontro não está mais aberto.")
        if not request.items.exists():
            raise PrescriptionItemError(
                "Inclua pelo menos um medicamento antes de submeter a prescrição."
            )

        request.status = MedicationRequest.Status.SUBMITTED
        request.submitted_at = timezone.now()
        with set_actor(actor):
            request.save(update_fields=["status", "submitted_at", "updated_at"])
        return request


def validate_medication_request(
    *,
    request_id,
    actor,
    manual_allergy_review_confirmed,
):
    """Recalcula safety gates e valida somente se os bloqueios permitirem."""
    blocked_message = None
    review = None
    with transaction.atomic():
        request = (
            MedicationRequest.objects.select_for_update()
            .select_related("encounter__patient")
            .get(pk=request_id)
        )
        if not can_validate_prescription(actor, request):
            raise PermissionDenied
        if request.status != MedicationRequest.Status.SUBMITTED:
            raise PrescriptionStateError("A validação exige prescrição submetida.")

        review = record_medication_safety_review(
            medication_request=request,
            actor=actor,
            manual_allergy_review_confirmed=manual_allergy_review_confirmed,
        )
        if review.allergy_status != MedicationSafetyReview.AllergyStatus.REVIEW_CONFIRMED:
            blocked_message = (
                "A fonte estruturada de alergias está indisponível; confirme a revisão manual antes de validar."
            )
        elif review.blocking_findings:
            blocked_message = "A prescrição possui achado de segurança bloqueante."
        else:
            request.status = MedicationRequest.Status.VALIDATED
            request.validated_by = actor
            request.validated_at = timezone.now()
            with set_actor(actor):
                request.save(
                    update_fields=[
                        "status",
                        "validated_by",
                        "validated_at",
                        "updated_at",
                    ]
                )

    if blocked_message:
        raise PrescriptionValidationError(blocked_message, review_id=review.pk)
    return request, review


def cancel_medication_request(*, request_id, actor, reason):
    """Cancela sem apagar histórico e sem executar estorno implícito de estoque."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise PrescriptionStateError("Informe o motivo do cancelamento.")

    with transaction.atomic():
        request = (
            MedicationRequest.objects.select_for_update()
            .select_related("encounter__patient")
            .get(pk=request_id)
        )
        if request.status == MedicationRequest.Status.CANCELLED:
            return request
        if request.status == MedicationRequest.Status.DRAFT:
            _require_prescribe_access(request, actor)
        elif not can_cancel_prescription(actor, request):
            raise PermissionDenied

        request.status = MedicationRequest.Status.CANCELLED
        request.cancelled_by = actor
        request.cancelled_at = timezone.now()
        request.cancellation_reason = reason
        with set_actor(actor):
            request.save(
                update_fields=[
                    "status",
                    "cancelled_by",
                    "cancelled_at",
                    "cancellation_reason",
                    "updated_at",
                ]
            )
        return request
