import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from celery import shared_task
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import get_connection, send_mail
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .models import Company, CompanyInvitation, CompanyUser, User
from .permissions import company_membership_for_user, company_usable_admins


class InvitationInput(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    role = serializers.ChoiceField(choices=CompanyUser.Role.choices)


class MemberInput(serializers.Serializer):
    role = serializers.ChoiceField(choices=CompanyUser.Role.choices, required=False)
    is_active = serializers.BooleanField(required=False)


class AcceptanceInput(serializers.Serializer):
    token = serializers.CharField(max_length=128)
    password = serializers.CharField(max_length=128, trim_whitespace=False, required=False)
    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False)


def member_data(member):
    user = member.user
    return {
        "id": member.pk,
        "email": user.email,
        "name": user.get_full_name() or " ".join(filter(None, [user.prenom, user.postnom])) or user.username,
        "role": member.role,
        "is_active": member.is_active,
    }


def invitation_data(invitation):
    return {
        "id": invitation.pk,
        "email": invitation.email,
        "role": invitation.role,
        "expires_at": serializers.DateTimeField().to_representation(invitation.expires_at),
    }


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@shared_task(ignore_result=True, autoretry_for=(OSError,), retry_backoff=True, max_retries=2)
def send_company_invitation_email(invitation_id, token):
    invitation = CompanyInvitation.objects.select_related("company").filter(
        pk=invitation_id,
        token_hash=token_hash(token),
        company__team_verified=True,
        accepted_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).first()
    if invitation is None:
        return

    site_url = (getattr(settings, "PUBLIC_SITE_URL", None) or "https://totinda.com").rstrip("/")
    link = f"{site_url}/invitation-entreprise#{urlencode({'token': token})}"
    send_mail(
        "Vous êtes invité à rejoindre une entreprise sur Totinda",
        f"L’entreprise {invitation.company.name} vous a invité à rejoindre son équipe.\n\n"
        f"Acceptez l’invitation avec ce lien valable 7 jours : {link}\n\n"
        "Si cette invitation ne vous concerne pas, vous pouvez ignorer ce message.",
        settings.DEFAULT_FROM_EMAIL,
        [invitation.email],
        connection=get_connection(timeout=10),
    )


class CompanyTeamViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def _company(self, request, roles=("admin",), lock=False):
        membership = company_membership_for_user(request.user)
        if membership is None or membership.role not in roles:
            raise PermissionDenied("Vous n’avez pas accès à la gestion de cette équipe.")
        company = membership.company
        if lock:
            company = get_object_or_404(Company.objects.select_for_update(), pk=company.pk)
            membership = CompanyUser.objects.filter(
                pk=membership.pk, company=company, is_active=True, user__is_active=True,
                user__role="company", role__in=roles,
            ).first()
            if membership is None:
                raise PermissionDenied("Vous n’avez pas accès à la gestion de cette équipe.")
        if not company.team_verified:
            raise PermissionDenied("La gestion d’équipe nécessite la validation de votre entreprise par Totinda.")
        return company

    @staticmethod
    def _pending_invitations(company, now):
        return CompanyInvitation.objects.filter(
            company=company, accepted_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now,
        )

    def list(self, request):
        company = self._company(request)
        members = CompanyUser.objects.filter(company=company).select_related("user").order_by("pk")
        invitations = self._pending_invitations(company, timezone.now()).order_by("-created_at", "-pk")
        return Response({
            "members": [member_data(member) for member in members],
            "invitations": [invitation_data(invitation) for invitation in invitations],
        })

    @action(detail=False, methods=["get"], url_path="supervisors")
    def supervisors(self, request):
        company = self._company(request, roles=("admin", "hr"))
        members = CompanyUser.objects.filter(
            company=company, role="supervisor", is_active=True, user__is_active=True, user__role="company",
        ).select_related("user").order_by("user__email", "pk")
        return Response([member_data(member) for member in members])

    @action(detail=False, methods=["post"], url_path="invitations")
    def invite(self, request):
        serializer = InvitationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].lower()
        role = serializer.validated_data["role"]

        with transaction.atomic():
            company = self._company(request, lock=True)
            if CompanyUser.objects.filter(company=company, user__email__iexact=email, is_active=True).exists():
                raise ValidationError("Cette adresse est déjà associée à un membre de l’équipe.")

            now = timezone.now()
            self._pending_invitations(company, now).filter(email=email).update(revoked_at=now)
            token = secrets.token_urlsafe(32)
            invitation = CompanyInvitation.objects.create(
                company=company, email=email, role=role,
                token_hash=token_hash(token),
                expires_at=now + timedelta(days=7),
            )
            transaction.on_commit(
                lambda: send_company_invitation_email.apply_async(
                    args=(invitation.pk, token),
                    argsrepr=f"({invitation.pk}, [masqué])",
                ),
                robust=True,
            )
        return Response(invitation_data(invitation), status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["delete"], url_path=r"invitations/(?P<invitation_id>[0-9]+)")
    def revoke_invitation(self, request, invitation_id):
        with transaction.atomic():
            company = self._company(request, lock=True)
            now = timezone.now()
            invitation = get_object_or_404(self._pending_invitations(company, now), pk=invitation_id)
            invitation.revoked_at = now
            invitation.save(update_fields=["revoked_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["patch"], url_path=r"members/(?P<member_id>[0-9]+)")
    def change_member(self, request, member_id):
        serializer = MemberInput(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            company = self._company(request, lock=True)
            members = CompanyUser.objects.filter(company=company)
            member = get_object_or_404(members.select_related("user"), pk=member_id)
            role = data.get("role", member.role)
            is_active = data.get("is_active", member.is_active)
            if role == member.role and is_active == member.is_active:
                return Response(member_data(member))
            if is_active and not member.is_active:
                User.objects.select_for_update().only("id").get(pk=member.user_id)
                if CompanyUser.objects.filter(user_id=member.user_id, is_active=True).exclude(pk=member.pk).exists():
                    raise ValidationError("Ce compte dispose déjà d’un accès actif à une entreprise.")
            if (
                member.role == "admin" and member.is_active and member.user.is_active
                and (role != "admin" or not is_active)
                and not company_usable_admins(company).exclude(user_id=member.user_id).exists()
            ):
                raise ValidationError("L’entreprise doit conserver au moins un administrateur actif.")

            member.role = role
            member.is_active = is_active
            member.save(update_fields=["role", "is_active"])
            now = timezone.now()
            self._pending_invitations(company, now).filter(email__iexact=member.user.email).update(revoked_at=now)
        return Response(member_data(member))

    @staticmethod
    def _new_account(data, email):
        required_fields = {
            field: "Ce champ est requis." for field in ("password", "first_name", "last_name") if field not in data
        }
        if required_fields:
            raise ValidationError(required_fields)
        first_name = data["first_name"]
        last_name = data["last_name"]
        user = User(
            email=email, username=f"{first_name} {last_name}"[:150],
            first_name=first_name, last_name=last_name, prenom=first_name, postnom=last_name,
            role="company",
        )
        password = data["password"]
        try:
            validate_password(password, user=user)
        except DjangoValidationError as exc:
            raise ValidationError({"password": exc.messages}) from exc
        user.set_password(password)
        with transaction.atomic():
            user.save(force_insert=True)
        return user

    @staticmethod
    def _account_exists():
        return Response({
            "code": "account_exists",
            "detail": "Connectez-vous avec l’adresse invitée, puis ouvrez à nouveau le lien.",
        }, status=status.HTTP_409_CONFLICT)

    @action(detail=False, methods=["post"], permission_classes=[AllowAny])
    def accept(self, request):
        serializer = AcceptanceInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        hashed_token = token_hash(data["token"])
        invalid = "Cette invitation est invalide, a expiré ou a déjà été utilisée."
        company_id = CompanyInvitation.objects.filter(token_hash=hashed_token).values_list("company_id", flat=True).first()
        if company_id is None:
            raise ValidationError(invalid)

        with transaction.atomic():
            company = Company.objects.select_for_update().filter(pk=company_id, team_verified=True).first()
            if company is None:
                raise ValidationError(invalid)
            now = timezone.now()
            invitation = self._pending_invitations(company, now).filter(token_hash=hashed_token).first()
            if invitation is None:
                raise ValidationError(invalid)

            if request.user.is_authenticated:
                user = User.objects.select_for_update().get(pk=request.user.pk)
                if not user.is_active or user.role != "company" or user.email.lower() != invitation.email:
                    raise PermissionDenied("Ce compte ne peut pas accepter cette invitation.")
            else:
                if User.objects.filter(email__iexact=invitation.email).exists():
                    return self._account_exists()
                try:
                    user = self._new_account(data, invitation.email)
                except IntegrityError:
                    if User.objects.filter(email__iexact=invitation.email).exists():
                        return self._account_exists()
                    raise

            memberships = list(CompanyUser.objects.filter(user=user).order_by("pk")[:2])
            if not memberships:
                CompanyUser.objects.create(company=company, user=user, role=invitation.role, is_active=True)
            elif len(memberships) == 1 and memberships[0].company_id == company.pk and not memberships[0].is_active:
                member = memberships[0]
                member.role = invitation.role
                member.is_active = True
                member.save(update_fields=["role", "is_active"])
            else:
                raise PermissionDenied("Ce compte est déjà rattaché à une entreprise.")

            invitation.accepted_at = now
            invitation.save(update_fields=["accepted_at"])
        return Response({"detail": "Vous avez rejoint l’équipe."})
