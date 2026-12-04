from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef
from .models import AffectationStage, Company, CompanyUser, SchoolUser, Student, StudentSchoolAffiliation


RECRUITMENT_ROLES = {CompanyUser.Role.ADMIN, CompanyUser.Role.HR}
STAGE_ROLES = RECRUITMENT_ROLES | {CompanyUser.Role.SUPERVISOR}


class IsStaffPermission(permissions.DjangoModelPermissions):

    # def has_permission(self, request, view):
    #     if not request.user.is_staff:
    #         return False
    #     return super().has_permission(request, view)

    perms_map = {
        'GET': ['%(app_label)s.view_%(model_name)s'],
        'OPTIONS': [],
        'HEAD': [],
        'POST': ['%(app_label)s.add_%(model_name)s'],
        'PUT': ['%(app_label)s.change_%(model_name)s'],
        'PATCH': ['%(app_label)s.change_%(model_name)s'],
        'DELETE': ['%(app_label)s.delete_%(model_name)s'],
    }


class IsCompanyAdmin(permissions.BasePermission):
    message = "Seul un administrateur de l’entreprise peut effectuer cette action."

    def has_permission(self, request, view):
        return company_for_user(request.user, {CompanyUser.Role.ADMIN}) is not None


def company_membership_for_user(user):
    if not getattr(user, "is_authenticated", False) or not user.is_active or user.role != "company":
        return None
    memberships = list(user.company_user.filter(is_active=True).select_related("company").order_by("pk")[:2])
    return memberships[0] if len(memberships) == 1 else None


def company_for_user(user, roles=None):
    membership = company_membership_for_user(user)
    if not membership or (roles is not None and membership.role not in roles):
        return None
    return membership.company


def scope_company_stages(queryset, user, stage_path=""):
    membership = company_membership_for_user(user)
    if not membership or membership.role not in STAGE_ROLES:
        return queryset.none()
    queryset = queryset.filter(**{f"{stage_path}offre_stage__company_id": membership.company_id})
    if membership.role == CompanyUser.Role.SUPERVISOR:
        queryset = queryset.filter(**{f"{stage_path}supervisor_member_id": membership.pk})
    return queryset


def has_company_stage_access(user, stage):
    return stage is not None and scope_company_stages(
        AffectationStage.objects.filter(pk=stage.pk), user,
    ).exists()


def declared_school_students(user):
    """Étudiants ayant déclaré l’école du compte, y compris ceux qu’elle a refusés."""
    if not getattr(user, "is_authenticated", False) or not user.is_active or user.role != "school":
        return Student.objects.none()
    schools = SchoolUser.objects.filter(user=user, is_active=True).values("school")
    return Student.objects.filter(school__in=schools, user__is_active=True)


def scope_school_students(user):
    """Étudiants dont l’école peut consulter le dossier."""
    return declared_school_students(user).exclude(Exists(StudentSchoolAffiliation.objects.filter(
        student=OuterRef("pk"), school=OuterRef("school"), status=StudentSchoolAffiliation.Status.REJECTED,
    )))


def company_usable_admins(company):
    other_active_membership = CompanyUser.objects.filter(
        user_id=OuterRef('user_id'), is_active=True,
    ).exclude(pk=OuterRef('pk'))
    return company.companyuser_set.filter(
        ~Exists(other_active_membership),
        is_active=True, user__is_active=True, user__role='company', role=CompanyUser.Role.ADMIN,
    )


def protect_last_company_admin(user):
    """À appeler dans une transaction qui supprime le compte."""
    company_ids = user.company_user.values_list("company_id", flat=True)
    companies = Company.objects.select_for_update().filter(pk__in=company_ids).order_by("pk")
    for company in companies:
        if (
            company_usable_admins(company).filter(user=user).exists()
            and not company_usable_admins(company).exclude(user=user).exists()
        ):
            raise PermissionDenied("Désignez un autre administrateur avant de supprimer ce compte.")


class IsRelatedObjectOwnerOrStaff(permissions.BasePermission):
    """Autorise les administrateurs et le propriétaire fonctionnel d'un objet."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_staff or user.is_superuser:
            return True

        # Un utilisateur doit pouvoir lire et modifier sa propre ressource User.
        # Les autres objets métiers exposent leur propriétaire via l'attribut
        # ``user``, mais ce n'est naturellement pas le cas du modèle User lui-même.
        if obj == user:
            return True

        owner = getattr(obj, "user", None)
        if owner == user:
            return True

        student = obj if obj.__class__.__name__ == "Student" else getattr(obj, "student", None)
        if student is not None and getattr(student, "user_id", None) == user.id:
            return True
        candidature = getattr(obj, "candidature", None)
        if candidature is not None and candidature.student.user_id == user.id:
            return True

        affectation = getattr(obj, "affectation", None)
        if affectation is not None and affectation.student.user_id == user.id:
            return True

        user_company = company_for_user(user)
        if student is not None and user_company is not None:
            if student.candidature_set.filter(offre_stage__company=user_company).exists():
                return True

        company = obj if obj.__class__.__name__ == "Company" else getattr(obj, "company", None)
        if company is None and hasattr(obj, "offre_stage"):
            company = obj.offre_stage.company
        if company is None and hasattr(obj, "candidature") and obj.candidature:
            company = obj.candidature.offre_stage.company
        if company is None and affectation is not None:
            company = affectation.offre_stage.company

        return company is not None and user_company == company
