import secrets
from datetime import timedelta
from urllib.parse import urlencode

from celery import shared_task
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import get_connection, send_mail
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .models import School, SchoolRegistration, SchoolRegistrationDocument, SchoolUser, User
from .team import token_hash

MAX_DOCUMENT_SIZE = 5 * 1024 * 1024
DOCUMENT_SIGNATURES = {
    b"%PDF-": "application/pdf",
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG\r\n\x1a\n": "image/png",
}
ACTIVATION_DAYS = 7


def document_content_type(header):
    return next((kind for signature, kind in DOCUMENT_SIGNATURES.items() if header.startswith(signature)), None)


def validate_document(value):
    if value.size > MAX_DOCUMENT_SIZE:
        raise serializers.ValidationError("Le document ne doit pas dépasser 5 Mo.")
    header = value.read(8)
    value.seek(0)
    if document_content_type(header) is None:
        raise serializers.ValidationError("Le document doit être un fichier PDF, JPEG ou PNG.")


class SchoolRegistrationThrottle(AnonRateThrottle):
    scope = "school_registration"
    rate = "5/hour"


class SchoolRegistrationInput(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.filter(is_active=True), required=False, allow_null=True,
    )
    legal_document = serializers.FileField(write_only=True, validators=[validate_document])
    nif_document = serializers.FileField(write_only=True, validators=[validate_document])

    class Meta:
        model = SchoolRegistration
        fields = [
            "school", "school_name", "first_name", "last_name", "job_title", "email", "telephone",
            "legal_document_type", "legal_document_number", "nif", "legal_document", "nif_document",
        ]

    def validate_email(self, value):
        value = value.lower()
        if SchoolRegistration.objects.filter(email=value, status=SchoolRegistration.Status.PENDING).exists():
            raise serializers.ValidationError("Une demande est déjà en cours d’examen pour cette adresse.")
        return value

    def validate(self, attrs):
        if bool(attrs.get("school")) == bool(attrs.get("school_name")):
            raise serializers.ValidationError({
                "school": "Sélectionnez un établissement ou saisissez son nom manuellement.",
            })
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        files = {kind: validated_data.pop(f"{kind}_document") for kind in ("legal", "nif")}
        registration = SchoolRegistration.objects.create(**validated_data)
        for kind, upload in files.items():
            content = upload.read()
            SchoolRegistrationDocument.objects.create(
                registration=registration, kind=kind,
                content_type=document_content_type(content[:8]), content=content,
            )
        return registration


class ActivationInput(serializers.Serializer):
    token = serializers.CharField(max_length=128)
    password = serializers.CharField(max_length=128, trim_whitespace=False)


def send_email(subject, message, recipient):
    send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [recipient], connection=get_connection(timeout=10))


email_task = shared_task(ignore_result=True, autoretry_for=(OSError,), retry_backoff=True, max_retries=3)


@email_task
def send_school_registration_alert(registration_id, admin_url):
    registration = SchoolRegistration.objects.select_related("school").get(pk=registration_id)
    send_email(
        "Nouvelle demande d’inscription d’un établissement",
        "Un établissement demande l’accès à Totinda.\n\n"
        f"Établissement : {registration.display_name}\n"
        f"Responsable : {registration.first_name} {registration.last_name} ({registration.job_title})\n"
        f"E-mail : {registration.email}\nTéléphone : {registration.telephone}\n\n"
        f"Contrôler les documents et décider : {admin_url}",
        settings.REVIEW_ALERT_EMAIL,
    )


@email_task
def send_school_registration_receipt(email):
    # Aucun texte saisi par le demandeur : l’adresse n’est pas encore vérifiée.
    send_email(
        "Votre demande d’inscription sur Totinda",
        "Nous avons reçu la demande d’inscription de votre établissement. Notre équipe va contrôler "
        "vos documents et vous répondra par e-mail.\n\n"
        "Si vous n’êtes pas à l’origine de cette demande, vous pouvez ignorer ce message.",
        email,
    )


@email_task
def send_school_registration_approval(registration_id, token):
    registration = SchoolRegistration.objects.select_related("school").filter(
        pk=registration_id, token_hash=token_hash(token), activated_at__isnull=True,
    ).first()
    if registration is None:
        return
    link = f"{settings.PUBLIC_SITE_URL}/activation-ecole#{urlencode({'token': token})}"
    send_email(
        "Votre établissement est validé sur Totinda",
        f"L’inscription de {registration.display_name} est validée.\n\n"
        f"Choisissez votre mot de passe avec ce lien valable {ACTIVATION_DAYS} jours : {link}",
        registration.email,
    )


@email_task
def send_school_registration_rejection(registration_id):
    registration = SchoolRegistration.objects.select_related("school").get(pk=registration_id)
    send_email(
        "Votre demande d’inscription sur Totinda",
        f"La demande de {registration.display_name} n’a pas été acceptée.\n\n"
        f"Motif : {registration.rejection_reason}\n\n"
        "Vous pouvez envoyer une nouvelle demande après correction.",
        registration.email,
    )


def after_commit(task, *args, **options):
    # robust : une panne du broker ne doit ni annuler ni masquer la demande enregistrée.
    transaction.on_commit(lambda: task.apply_async(args=args, **options), robust=True)


def issue_activation_link(registration):
    token = secrets.token_urlsafe(32)
    registration.token_hash = token_hash(token)
    registration.token_expires_at = timezone.now() + timedelta(days=ACTIVATION_DAYS)
    registration.save(update_fields=["token_hash", "token_expires_at"])
    after_commit(
        send_school_registration_approval, registration.pk, token, argsrepr=f"({registration.pk}, [masqué])",
    )


@transaction.atomic
def decide_registration(registration, decision, reviewer):
    """Applique une décision déjà validée par le formulaire d’administration."""
    current = SchoolRegistration.objects.select_for_update().get(pk=registration.pk)
    if current.status != SchoolRegistration.Status.PENDING:
        return False
    registration.status = decision
    registration.reviewed_by = reviewer
    registration.reviewed_at = timezone.now()
    if decision == SchoolRegistration.Status.APPROVED:
        if registration.school is None:
            # Le catalogue est public : ne pas y copier les coordonnées du responsable.
            registration.school = School.objects.create(name=registration.school_name)
        registration.save()
        issue_activation_link(registration)
    else:
        registration.save()
        after_commit(send_school_registration_rejection, registration.pk)
    return True


class SchoolRegistrationViewSet(viewsets.ViewSet):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get_throttles(self):
        return [SchoolRegistrationThrottle()] if self.action == "create" else []

    def create(self, request):
        serializer = SchoolRegistrationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            registration = serializer.save()
            admin_url = request.build_absolute_uri(
                reverse("admin:appstage_schoolregistration_change", args=[registration.pk])
            )
            after_commit(send_school_registration_alert, registration.pk, admin_url)
            after_commit(send_school_registration_receipt, registration.email)
        return Response({"detail": "Votre demande a été envoyée."}, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["post"])
    def activate(self, request):
        serializer = ActivationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        password = serializer.validated_data["password"]
        try:
            with transaction.atomic():
                registration = SchoolRegistration.objects.select_for_update().filter(
                    token_hash=token_hash(serializer.validated_data["token"]),
                    status=SchoolRegistration.Status.APPROVED, school__isnull=False,
                    activated_at__isnull=True, token_expires_at__gt=timezone.now(),
                ).first()
                if registration is None:
                    raise ValidationError({"detail": "Ce lien est invalide, a expiré ou a déjà été utilisé."})
                if User.objects.filter(email__iexact=registration.email).exists():
                    raise IntegrityError
                user = User(
                    email=registration.email,
                    username=f"{registration.first_name} {registration.last_name}"[:150],
                    first_name=registration.first_name, last_name=registration.last_name,
                    prenom=registration.first_name, postnom=registration.last_name,
                    telephone=registration.telephone, role="school",
                )
                try:
                    validate_password(password, user=user)
                except DjangoValidationError as exc:
                    raise ValidationError({"password": exc.messages}) from exc
                user.set_password(password)
                user.save()
                SchoolUser.objects.create(user=user, school=registration.school, role="admin")
                registration.activated_at = timezone.now()
                registration.save(update_fields=["activated_at"])
        except IntegrityError as exc:
            raise ValidationError({
                "detail": "Un compte utilise déjà cette adresse. Contactez Totinda.",
            }) from exc
        return Response({"detail": "Votre compte établissement est actif."})
