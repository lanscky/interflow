from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Company, CompanyUser, CompanyVerification, CompanyVerificationDocument
from .permissions import company_for_user
from .school_registration import after_commit, document_content_type, email_task, send_email, validate_document

Status = CompanyVerification.Status


class VerificationInput(serializers.Serializer):
    rccm = serializers.CharField(max_length=100)
    nif = serializers.CharField(max_length=50)
    rccm_document = serializers.FileField(validators=[validate_document])
    nif_document = serializers.FileField(validators=[validate_document])


@email_task
def send_company_verification_alert(verification_id, admin_url):
    verification = CompanyVerification.objects.get(pk=verification_id)
    send_email(
        "Documents d’entreprise à contrôler",
        f"L’entreprise {verification.company_name} demande sa vérification.\n\n"
        f"Contrôler les documents et décider : {admin_url}",
        settings.REVIEW_ALERT_EMAIL,
    )


@email_task
def send_company_verification_decision(verification_id):
    verification = CompanyVerification.objects.select_related("submitted_by").get(pk=verification_id)
    if verification.submitted_by is None:
        return
    if verification.status == Status.APPROVED:
        body = "Le badge « Entreprise vérifiée » est maintenant visible par les étudiants."
    else:
        body = (
            f"L’entreprise n’est pas vérifiée. Motif : {verification.rejection_reason}\n\n"
            "Vous pouvez continuer à utiliser Totinda et envoyer de nouveaux documents."
        )
    send_email("Vérification de votre entreprise sur Totinda", body, verification.submitted_by.email)


@transaction.atomic
def decide_verification(verification, decision, reviewer):
    """Valide ou refuse une demande en attente, ou retire une validation."""
    current = CompanyVerification.objects.select_for_update().get(pk=verification.pk)
    allowed = {Status.PENDING: (Status.APPROVED, Status.REJECTED), Status.APPROVED: (Status.REJECTED,)}
    if decision not in allowed.get(current.status, ()):
        return False
    verification.status = decision
    verification.reviewed_by = reviewer
    verification.reviewed_at = timezone.now()
    verification.save()
    after_commit(send_company_verification_decision, verification.pk)
    return True


class CompanyVerificationViewSet(viewsets.ViewSet):
    """Démarche facultative : elle ne conditionne aucune fonction de l’espace entreprise."""
    permission_classes = [IsAuthenticated]

    def _company(self, request):
        company = company_for_user(request.user, {CompanyUser.Role.ADMIN})
        if company is None:
            raise PermissionDenied("Accès réservé aux administrateurs de l’entreprise.")
        return company

    @staticmethod
    def _state(company):
        latest = company.verifications.order_by("-pk").first()
        return {
            "is_verified": company.is_verified,
            "status": latest.status if latest else None,
            "rejection_reason": latest.rejection_reason if latest else "",
        }

    def list(self, request):
        return Response(self._state(self._company(request)))

    def create(self, request):
        company = self._company(request)
        serializer = VerificationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            company = Company.objects.select_for_update().get(pk=company.pk)
            if company.is_verified or company.verifications.filter(status=Status.PENDING).exists():
                raise ValidationError({"detail": "Votre entreprise est déjà vérifiée ou en cours de contrôle."})
            verification = CompanyVerification.objects.create(
                company=company, company_name=company.name, rccm=data["rccm"], nif=data["nif"],
                submitted_by=request.user,
            )
            for kind in ("rccm", "nif"):
                content = data[f"{kind}_document"].read()
                CompanyVerificationDocument.objects.create(
                    verification=verification, kind=kind,
                    content_type=document_content_type(content[:8]), content=content,
                )
            admin_url = request.build_absolute_uri(
                reverse("admin:appstage_companyverification_change", args=[verification.pk])
            )
            after_commit(send_company_verification_alert, verification.pk, admin_url)
        return Response(self._state(company), status=status.HTTP_201_CREATED)
