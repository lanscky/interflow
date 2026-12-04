"""Recommandations d’étudiants par leur école.

Une recommandation vise un couple étudiant–offre. Elle est rapprochée de la candidature à la
lecture : déposer une candidature reste inchangé, quel que soit le client utilisé.
"""
from celery import shared_task
from django.conf import settings
from django.core.mail import get_connection, send_mail
from django.db.models import Case, CharField, Count, F, OuterRef, Q, Subquery, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Candidature, OffreStage, SchoolRecommendation

ORIGINS = ("alone", "recommended", "supported")


def open_offers():
    return OffreStage.objects.filter(is_active=True, end_date__gte=timezone.localdate())


def with_origin(applications):
    """alone : venu seul ; recommended : recommandé avant de postuler ; supported : soutenu après."""
    recommended_at = SchoolRecommendation.objects.filter(
        student=OuterRef("student"), offer=OuterRef("offre_stage"), school=OuterRef("student__school"),
        declined_at__isnull=True,
    ).values("created_at")[:1]
    return applications.annotate(recommended_at=Subquery(recommended_at)).annotate(origin=Case(
        When(recommended_at__isnull=True, then=Value("alone")),
        When(recommended_at__lte=F("created_at"), then=Value("recommended")),
        default=Value("supported"), output_field=CharField(),
    ))


def origin_statistics(students):
    rows = with_origin(Candidature.objects.filter(student__in=students)).order_by().values("origin").annotate(
        applications=Count("pk", distinct=True),
        accepted=Count("pk", filter=Q(status="accepted"), distinct=True),
        stages=Count("affectation", filter=~Q(affectation__status="cancelled"), distinct=True),
        certificates=Count(
            "affectation", distinct=True,
            filter=Q(affectation__certificates__isnull=False, affectation__certificates__revoked_at__isnull=True),
        ),
    )
    found = {row["origin"]: row for row in rows}
    empty = {"applications": 0, "accepted": 0, "stages": 0, "certificates": 0}
    return [found.get(origin, {"origin": origin, **empty}) for origin in ORIGINS]


def with_application(recommendations):
    application = Candidature.objects.filter(
        student=OuterRef("student"), offre_stage=OuterRef("offer"),
    ).order_by("pk")
    return recommendations.select_related("student__user", "school", "offer__company").annotate(
        application_status=Subquery(application.values("status")[:1]),
        stage_status=Subquery(application.values("affectation__status")[:1]),
    )


def recommend(student, offer_id, message, author):
    application = Candidature.objects.filter(student=student, offre_stage_id=offer_id).first()
    if application is None:
        get_object_or_404(open_offers(), pk=offer_id)
    elif application.status != "pending":
        raise ValidationError({"detail": "L’entreprise a déjà répondu à cette candidature."})
    recommendation, created = SchoolRecommendation.objects.get_or_create(
        student=student, offer_id=offer_id,
        defaults={"school_id": student.school_id, "message": message, "recommended_by": author},
    )
    if not created:
        raise ValidationError({"detail": "Cet étudiant a déjà fait l’objet d’une recommandation pour cette offre."})
    return recommendation


@shared_task(ignore_result=True, autoretry_for=(OSError,), retry_backoff=True, max_retries=3)
def send_school_recommendation_email(recommendation_id):
    item = with_application(SchoolRecommendation.objects.filter(
        pk=recommendation_id, declined_at__isnull=True,
    )).first()
    if item is None:
        return
    applications_url = f"{settings.PUBLIC_SITE_URL}/interns/my-applications"
    if item.application_status:
        body = f"{item.school.name} soutient votre candidature"
        step = "Votre candidature et la recommandation sont visibles par l’entreprise."
    else:
        body = f"{item.school.name} vous recommande"
        step = (
            "Pour en profiter, postulez depuis le site ou l’application mobile : "
            f"{settings.PUBLIC_SITE_URL}/interns/internshiphs/{item.offer_id}\n"
            "L’entreprise ne voit rien tant que vous n’avez pas postulé."
        )
    send_mail(
        "Votre établissement vous recommande sur Totinda",
        f"{body} pour l’offre « {item.offer.title} » de {item.offer.company.name}.\n\n{step}\n\n"
        f"Vous pouvez retirer cette recommandation : {applications_url}",
        settings.DEFAULT_FROM_EMAIL, [item.student.user.email], connection=get_connection(timeout=10),
    )


class StudentRecommendationViewSet(viewsets.ViewSet):
    """Recommandations reçues par l’étudiant connecté et encore utiles."""
    permission_classes = [IsAuthenticated]

    def _recommendations(self, request):
        if request.user.role != "student":
            raise PermissionDenied("Accès réservé aux étudiants.")
        return with_application(SchoolRecommendation.objects.filter(
            student__user=request.user, declined_at__isnull=True,
        )).filter(
            Q(application_status="pending") | Q(application_status__isnull=True, offer__in=open_offers()),
        ).order_by("-created_at", "-pk")

    def list(self, request):
        return Response([{
            "id": item.pk, "school": item.school.name, "message": item.message, "offer_id": item.offer_id,
            "offer": item.offer.title, "company": item.offer.company.name, "applied": bool(item.application_status),
        } for item in self._recommendations(request)])

    @action(detail=True, methods=["post"])
    def decline(self, request, pk=None):
        if not str(pk).isdigit():
            raise ValidationError({"detail": "Identifiant invalide."})
        item = get_object_or_404(self._recommendations(request), pk=pk)
        SchoolRecommendation.objects.filter(pk=item.pk).update(declined_at=timezone.now())
        return Response(status=status.HTTP_204_NO_CONTENT)
