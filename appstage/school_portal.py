from django.db import transaction
from django.db.models import Count, F, OuterRef, Prefetch, Q, Subquery
from django.shortcuts import get_object_or_404
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import (
    AffectationStage, Candidature, SchoolRecommendation, SchoolUser, StageCertificate, StageWeeklyReport,
    StudentSchoolAffiliation,
)
from .permissions import declared_school_students, scope_school_students
from .school_recommendation import (
    open_offers, origin_statistics, recommend, send_school_recommendation_email, with_application, with_origin,
)
from .serializers import AffectationStageSerializer

PENDING = "pending"
Status = StudentSchoolAffiliation.Status
MANAGER_ROLES = ("admin", "editor")


class AffiliationInput(serializers.Serializer):
    status = serializers.ChoiceField(choices=[PENDING, *Status.values])


class RecommendationInput(serializers.Serializer):
    offer = serializers.IntegerField(min_value=1)
    message = serializers.CharField(max_length=1000)


class StudentFilters(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True, max_length=100)
    affiliation = serializers.ChoiceField(choices=[PENDING, *Status.values], required=False)
    stage = serializers.ChoiceField(choices=["none", "upcoming", "in_progress", "completed"], required=False)


class PortalPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


def with_tracking(queryset):
    latest_stage = AffectationStage.objects.filter(student=OuterRef("pk")).exclude(
        status="cancelled",
    ).order_by("-assigned_on", "-pk")
    decision = StudentSchoolAffiliation.objects.filter(student=OuterRef("pk"), school=OuterRef("school"))
    return queryset.select_related("user").annotate(
        affiliation=Subquery(decision.values("status")[:1]),
        stage_status=Subquery(latest_stage.values("status")[:1]),
    )


def full_name(user):
    return " ".join(filter(None, [user.prenom, user.postnom, user.username]))


def student_row(student):
    row = {"id": student.pk, "name": full_name(student.user), "affiliation": student.affiliation or PENDING}
    if student.affiliation == Status.REJECTED:
        return row
    return {
        **row, "filiere": student.filiere, "niveau": student.niveau, "stage_status": student.stage_status,
        "applications": student.candidature_set.count(),
    }


def application_data(application):
    return {
        "id": application.pk,
        "offer_id": application.offre_stage_id,
        "offer": application.offre_stage.title,
        "company": application.offre_stage.company.name,
        "origin": application.origin,
        "status": application.status,
        "created_at": application.created_at,
        "reviewed_at": application.reviewed_at,
        "company_message": application.company_message,
    }


def stage_data(stage):
    progress = AffectationStageSerializer().get_progress(stage)
    evaluation = getattr(stage.candidature, "evaluation", None) if stage.candidature else None
    certificate = next(iter(stage.valid_certificates), None)
    return {
        "id": stage.pk,
        "offer": stage.offre_stage.title,
        "company": stage.offre_stage.company.name,
        "status": stage.status,
        "start_date": stage.start_date,
        "end_date": stage.end_date,
        "objectives": stage.objectives,
        "supervisor": stage.supervisor_name or "",
        "progress": {key: progress[key] for key in ("total_weeks", "validated_weeks", "missing_weeks", "percentage")},
        # Les brouillons restent privés à l’étudiant.
        "reports": [{
            "id": report.pk, "week_start": report.week_start, "status": report.status,
            "activities": report.activities, "learnings": report.learnings,
            "difficulties": report.difficulties, "company_comment": report.company_comment,
        } for report in stage.weekly_reports.all() if report.status != "draft"],
        "evaluation": {"score": evaluation.score, "comments": evaluation.comments} if evaluation else None,
        "certificate": certificate.reference if certificate else None,
    }


class SchoolPortalViewSet(viewsets.ViewSet):
    """Suivi par l’établissement. Il agit seulement sur les rattachements et ses recommandations."""
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.user.role != "school" or not SchoolUser.objects.filter(user=request.user, is_active=True).exists():
            raise PermissionDenied("Accès réservé aux établissements.")

    @staticmethod
    def _require_manager(request, school_id):
        if not SchoolUser.objects.filter(
            user=request.user, school_id=school_id, is_active=True, role__in=MANAGER_ROLES,
        ).exists():
            raise PermissionDenied("Votre rôle permet uniquement la consultation.")

    @action(detail=False, methods=["get"])
    def summary(self, request):
        students = with_tracking(scope_school_students(request.user))
        return Response(students.aggregate(
            students=Count("pk"),
            to_confirm=Count("pk", filter=Q(affiliation__isnull=True)),
            without_stage=Count("pk", filter=Q(stage_status__isnull=True)),
            in_progress=Count("pk", filter=Q(stage_status="in_progress")),
            completed=Count("pk", filter=Q(stage_status="completed")),
        ))

    @action(detail=False, methods=["get"])
    def students(self, request):
        serializer = StudentFilters(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        filters = serializer.validated_data
        affiliation, stage = filters.get("affiliation"), filters.get("stage")
        if affiliation == Status.REJECTED:
            students = with_tracking(declared_school_students(request.user)).filter(affiliation=affiliation)
        else:
            students = with_tracking(scope_school_students(request.user))
            if affiliation:
                students = students.filter(affiliation=None if affiliation == PENDING else affiliation)
            if stage:
                students = students.filter(stage_status=None if stage == "none" else stage)
        for word in filters.get("search", "").split():
            students = students.filter(
                Q(user__username__icontains=word) | Q(user__prenom__icontains=word) | Q(user__postnom__icontains=word)
            )
        paginator = PortalPagination()
        page = paginator.paginate_queryset(students.order_by("user__username", "pk"), request)
        return paginator.get_paginated_response([student_row(student) for student in page])

    @action(detail=False, methods=["get"], url_path=r"students/(?P<student_id>[0-9]+)")
    def student(self, request, student_id):
        student = get_object_or_404(with_tracking(scope_school_students(request.user)), pk=student_id)
        applications = with_origin(Candidature.objects.filter(student=student)).select_related("offre_stage__company")
        stages = AffectationStage.objects.filter(student=student).select_related(
            "offre_stage__company", "candidature__evaluation",
        ).prefetch_related(
            Prefetch("weekly_reports", queryset=StageWeeklyReport.objects.order_by("-week_start")),
            Prefetch(
                "certificates", queryset=StageCertificate.objects.filter(revoked_at__isnull=True).order_by("-version"),
                to_attr="valid_certificates",
            ),
        )
        return Response({
            **student_row(student),
            "email": student.user.email,
            "telephone": student.user.telephone or "",
            "application_list": [application_data(item) for item in applications.order_by("-created_at", "-pk")],
            "stages": [stage_data(stage) for stage in stages.order_by("-assigned_on", "-pk")],
        })

    @action(detail=False, methods=["post"], url_path=r"students/(?P<student_id>[0-9]+)/affiliation")
    def affiliation(self, request, student_id):
        serializer = AffiliationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        decision = serializer.validated_data["status"]
        student = get_object_or_404(declared_school_students(request.user), pk=student_id)
        self._require_manager(request, student.school_id)
        key = {"student": student, "school_id": student.school_id}
        with transaction.atomic():
            if decision == PENDING:
                StudentSchoolAffiliation.objects.filter(**key).delete()
            else:
                StudentSchoolAffiliation.objects.update_or_create(
                    **key, defaults={"status": decision, "decided_by": request.user},
                )
            if decision == Status.REJECTED:
                SchoolRecommendation.objects.filter(**key).delete()
        return Response({"id": student.pk, "affiliation": decision})

    @action(detail=False, methods=["get"])
    def offers(self, request):
        offers = open_offers().select_related("company").order_by("-published_at", "-pk")
        for word in request.query_params.get("search", "")[:100].split():
            offers = offers.filter(Q(title__icontains=word) | Q(company__name__icontains=word))
        return Response([
            {"id": offer.pk, "title": offer.title, "company": offer.company.name} for offer in offers[:20]
        ])

    @action(detail=False, methods=["post"], url_path=r"students/(?P<student_id>[0-9]+)/recommendations")
    def recommend(self, request, student_id):
        serializer = RecommendationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        student = get_object_or_404(scope_school_students(request.user), pk=student_id)
        self._require_manager(request, student.school_id)
        with transaction.atomic():
            recommendation = recommend(student, data["offer"], data["message"], request.user)
            transaction.on_commit(
                lambda: send_school_recommendation_email.apply_async(args=(recommendation.pk,)), robust=True,
            )
        return Response({"id": recommendation.pk}, status=201)

    def _recommendations(self, request):
        students = scope_school_students(request.user)
        return with_application(SchoolRecommendation.objects.filter(
            student__in=students, school=F("student__school"),
        ))

    @action(detail=False, methods=["get"])
    def recommendations(self, request):
        paginator = PortalPagination()
        page = paginator.paginate_queryset(self._recommendations(request).order_by("-created_at", "-pk"), request)
        return paginator.get_paginated_response([{
            "id": item.pk, "student_id": item.student_id, "student": full_name(item.student.user),
            "offer": item.offer.title, "company": item.offer.company.name, "created_at": item.created_at,
            "status": "declined" if item.declined_at else item.application_status or "proposed",
            "stage_status": item.stage_status,
        } for item in page])

    @action(detail=False, methods=["get"], url_path="recommendations/statistics")
    def recommendation_statistics(self, request):
        return Response(origin_statistics(scope_school_students(request.user)))

    @action(detail=False, methods=["delete"], url_path=r"recommendations/(?P<recommendation_id>[0-9]+)")
    def withdraw_recommendation(self, request, recommendation_id):
        item = get_object_or_404(self._recommendations(request), pk=recommendation_id)
        self._require_manager(request, item.school_id)
        # Une recommandation retirée par l’étudiant reste enregistrée : elle ne peut pas être refaite.
        if item.declined_at or item.application_status not in (None, "pending"):
            raise serializers.ValidationError({"detail": "Cette recommandation ne peut plus être annulée."})
        SchoolRecommendation.objects.filter(pk=item.pk).delete()
        return Response(status=204)
