from datetime import timedelta
from importlib import import_module
import re
from types import SimpleNamespace
from unittest.mock import patch

from django.core import mail
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from .models import (
    AffectationStage,
    Candidature,
    Company,
    CompanyInvitation,
    CompanySubscription,
    CompanyUser,
    Evaluation,
    Notification,
    OffreStage,
    PushDevice,
    StageWeeklyReport,
    Student,
    SubscriptionPlan,
    User,
)
from .tasks import send_push_notification


PASSWORD = "MotDePasseTest123!"


def make_member(company, email, role):
    user = User.objects.create_user(
        email=email,
        username=email.split("@", 1)[0],
        password=PASSWORD,
        role="company",
    )
    return CompanyUser.objects.create(user=user, company=company, role=role)


class CompanyTeamAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(
            name="Société d’essai", secteur="Tech", description="Fixture", team_verified=True
        )
        cls.admin = make_member(cls.company, "admin@example.test", "admin")
        cls.hr = make_member(cls.company, "rh@example.test", "hr")
        cls.outside = Company.objects.create(
            name="Autre société", secteur="Tech", description="Fixture", team_verified=True
        )
        cls.outside_admin = make_member(cls.outside, "outside@example.test", "admin")

    def invite(self, email, role):
        self.client.force_authenticate(self.admin.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/company-team/invitations/", {"email": email, "role": role}, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        messages = [message for message in mail.outbox if message.to == [email]]
        self.assertTrue(messages, "L’invitation doit parvenir à son destinataire.")
        link_token = re.search(r"/invitation-entreprise#token=([\w-]+)", messages[-1].body)
        self.assertIsNotNone(link_token, "L’e-mail doit contenir un lien d’invitation.")
        token = link_token.group(1)
        self.assertNotIn(token, repr(response.data))
        invitation = CompanyInvitation.objects.get(pk=response.data["id"], company=self.company, email=email)
        self.assertNotEqual(invitation.token_hash, token)
        return invitation, token

    def accept(self, token):
        return self.client.post(
            "/api/company-team/accept/",
            {"token": token, "password": PASSWORD, "first_name": "Lou", "last_name": "Test"},
            format="json",
        )

    def test_invites_all_roles_and_consumes_link_once(self):
        for role in ("admin", "hr", "supervisor"):
            with self.subTest(role=role):
                email = f"invite-{role}@example.test"
                invitation, token = self.invite(email, role)
                self.assertFalse(User.objects.filter(email=email).exists())
                self.client.force_authenticate(None)
                response = self.accept(token)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                membership = CompanyUser.objects.get(company=self.company, user__email=email)
                self.assertEqual(membership.role, role)
                self.assertTrue(membership.is_active)
                self.assertTrue(membership.user.check_password(PASSWORD))
                self.assertFalse(membership.user.is_staff)
                self.assertFalse(membership.user.is_superuser)
                invitation.refresh_from_db()
                self.assertIsNotNone(invitation.accepted_at)
                self.assertEqual(self.accept(token).status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(CompanyUser.objects.filter(user__email=email).count(), 1)

    def test_expired_and_revoked_invitations_are_refused(self):
        expired, token_expired = self.invite("expired@example.test", "hr")
        expired.expires_at = timezone.now() - timedelta(seconds=1)
        expired.save(update_fields=["expires_at"])
        revoked, token_revoked = self.invite("revoked@example.test", "admin")
        response = self.client.delete(f"/api/company-team/invitations/{revoked.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.client.force_authenticate(None)
        for token in (token_expired, token_revoked):
            self.assertEqual(self.accept(token).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email__in=[expired.email, revoked.email]).exists())

    def test_reinviting_an_address_invalidates_the_previous_link(self):
        email = "reinvited@example.test"
        original, first_token = self.invite(email, "admin")
        replacement, fresh_token = self.invite(email, "hr")
        original.refresh_from_db()
        self.assertIsNotNone(original.revoked_at)
        self.assertNotEqual(original.pk, replacement.pk)
        self.client.force_authenticate(None)
        self.assertEqual(self.accept(first_token).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.accept(fresh_token).status_code, status.HTTP_200_OK)
        self.assertEqual(CompanyUser.objects.get(user__email=email).role, "hr")

    def test_existing_account_requires_authentication_as_the_invited_address(self):
        email = "existing@example.test"
        account = User.objects.create_user(
            username="existing", email=email, role="company", password=PASSWORD
        )
        _, token = self.invite(email, "supervisor")
        self.client.force_authenticate(None)
        self.assertEqual(self.accept(token).status_code, status.HTTP_409_CONFLICT)
        self.client.force_authenticate(self.outside_admin.user)
        self.assertEqual(self.accept(token).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(account)
        response = self.client.post("/api/company-team/accept/", {"token": token}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(CompanyUser.objects.filter(company=self.company, user=account, role="supervisor").exists())

    def test_hr_cannot_invite_or_manage_members(self):
        self.client.force_authenticate(self.hr.user)
        self.assertEqual(self.client.get("/api/company-team/").status_code, status.HTTP_403_FORBIDDEN)
        invitation = self.client.post(
            "/api/company-team/invitations/", {"email": "new@example.test", "role": "admin"}, format="json"
        )
        self.assertEqual(invitation.status_code, status.HTTP_403_FORBIDDEN)
        change = self.client.patch(
            f"/api/company-team/members/{self.hr.pk}/", {"role": "admin"}, format="json"
        )
        self.assertEqual(change.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_manage_own_team_only(self):
        self.client.force_authenticate(self.admin.user)
        response = self.client.get("/api/company-team/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual({member["id"] for member in response.data["members"]}, {self.admin.pk, self.hr.pk})
        outside_change = self.client.patch(
            f"/api/company-team/members/{self.outside_admin.pk}/", {"is_active": False}, format="json"
        )
        self.assertIn(outside_change.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
        self.outside_admin.refresh_from_db()
        self.assertTrue(self.outside_admin.is_active)
        change = self.client.patch(
            f"/api/company-team/members/{self.hr.pk}/", {"role": "supervisor"}, format="json"
        )
        self.assertEqual(change.status_code, status.HTTP_200_OK, change.data)
        supervisors = self.client.get("/api/company-team/supervisors/")
        self.assertEqual(supervisors.status_code, status.HTTP_200_OK, supervisors.data)
        self.assertEqual([member["id"] for member in supervisors.data], [self.hr.pk])
        deactivation = self.client.patch(
            f"/api/company-team/members/{self.hr.pk}/", {"is_active": False}, format="json"
        )
        self.assertEqual(deactivation.status_code, status.HTTP_200_OK, deactivation.data)
        self.assertEqual(self.client.get("/api/company-team/supervisors/").data, [])

    def test_legacy_unverified_company_requires_review_before_inviting(self):
        self.company.team_verified = False
        self.company.save(update_fields=["team_verified"])
        self.client.force_authenticate(self.admin.user)
        response = self.client.post(
            "/api/company-team/invitations/", {"email": "new@example.test", "role": "admin"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(CompanyInvitation.objects.filter(company=self.company).exists())

    def test_reactivation_refuses_a_member_already_active_in_another_company(self):
        self.hr.is_active = False
        self.hr.save(update_fields=["is_active"])
        CompanyUser.objects.create(company=self.outside, user=self.hr.user, role="hr")
        self.client.force_authenticate(self.admin.user)
        response = self.client.patch(
            f"/api/company-team/members/{self.hr.pk}/", {"is_active": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.hr.refresh_from_db()
        self.assertFalse(self.hr.is_active)

    def test_last_active_admin_cannot_be_removed_or_demoted(self):
        self.client.force_authenticate(self.admin.user)
        for payload in ({"role": "hr"}, {"is_active": False}):
            with self.subTest(payload=payload):
                response = self.client.patch(
                    f"/api/company-team/members/{self.admin.pk}/", payload, format="json"
                )
                self.assertIn(response.status_code, {status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN})
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, "admin")
        self.assertTrue(self.admin.is_active)

    def test_last_active_admin_cannot_delete_own_user_account(self):
        self.client.force_authenticate(self.admin.user)
        direct = self.client.delete(f"/api/users/{self.admin.user_id}/")
        self.assertIn(direct.status_code, {status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN})
        dedicated = self.client.delete(
            "/api/users/delete-account/", {"password": PASSWORD}, format="json"
        )
        self.assertIn(dedicated.status_code, {status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    @patch("appstage.serializers.send_activation_email.delay")
    def test_registration_with_an_existing_company_name_does_not_add_member(self, _send_email):
        response = self.client.post(
            "/api/company-users/",
            {
                "user": {"username": "nouveau", "email": "nouveau@example.test", "password": PASSWORD},
                "company": {"name": self.company.name, "secteur": "Tech", "description": "Fixture"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertFalse(User.objects.filter(email="nouveau@example.test").exists())
        self.assertEqual(CompanyUser.objects.filter(company=self.company).count(), 2)

    @patch("appstage.serializers.send_activation_email.delay")
    def test_new_company_registration_establishes_first_admin(self, _send_email):
        response = self.client.post(
            "/api/company-users/",
            {
                "user": {"username": "nouveau", "email": "nouveau@example.test", "password": PASSWORD},
                "company": {"name": "Entreprise distincte", "secteur": "Tech", "description": "Fixture"},
                "role": "hr",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        membership = CompanyUser.objects.get(user__email="nouveau@example.test")
        self.assertEqual(membership.role, "admin")
        self.assertTrue(membership.company.team_verified)
        self.assertFalse(membership.user.is_staff)


class CompanyStageScopeTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(
            name="Entreprise stages", secteur="Tech", description="Fixture", team_verified=True
        )
        cls.hr = make_member(cls.company, "stages-rh@example.test", "hr")
        cls.supervisor = make_member(cls.company, "stages-sup@example.test", "supervisor")
        cls.other_supervisor = make_member(cls.company, "stages-other@example.test", "supervisor")
        cls.today = timezone.localdate()
        cls.monday = cls.today - timedelta(days=cls.today.weekday())
        cls.offer_data = {
            "title": "Stage Totinda",
            "type_contrat": "stage",
            "duration": "1 mois",
            "description": "Stage de test",
            "localisation": "Kinshasa",
            "niveau_requis": "L3",
            "start_date": cls.monday - timedelta(weeks=1),
            "end_date": cls.today + timedelta(days=30),
            "is_active": True,
        }
        cls.offer = OffreStage.objects.create(company=cls.company, **cls.offer_data)
        cls.stage, cls.report = cls.make_stage(cls.supervisor, "student-one@example.test")
        cls.other_stage, cls.other_report = cls.make_stage(cls.other_supervisor, "student-two@example.test")
        cls.plan = SubscriptionPlan.objects.create(name="Test", price=0, max_offres=4, duration_days=30)
        cls.subscription = CompanySubscription.objects.create(
            company=cls.company, plan=cls.plan, nbre_offres=4, end_date=timezone.now() + timedelta(days=30)
        )

    @classmethod
    def make_stage(cls, supervisor, email):
        user = User.objects.create_user(email=email, username=email.split("@", 1)[0], role="student")
        student = Student.objects.create(user=user, filiere="Info", niveau="L3")
        application = Candidature.objects.create(
            student=student, offre_stage=cls.offer, motivation="Apprendre", status="accepted"
        )
        stage = AffectationStage.objects.create(
            student=student, candidature=application, offre_stage=cls.offer, supervisor_member=supervisor,
            start_date=cls.offer.start_date, end_date=cls.offer.end_date, status="completed",
        )
        report = StageWeeklyReport.objects.create(
            affectation=stage, week_start=cls.monday, activities="Test", status="submitted"
        )
        return stage, report

    def test_supervisor_sees_own_stages_and_validates_assigned_reports(self):
        private_draft = StageWeeklyReport.objects.create(
            affectation=self.stage,
            week_start=self.monday - timedelta(weeks=1),
            activities="Notes privées",
            status="draft",
        )
        self.client.force_authenticate(self.supervisor.user)
        stages = self.client.get("/api/affectations-stage/")
        self.assertEqual(stages.status_code, status.HTTP_200_OK, stages.data)
        self.assertEqual([stage["id"] for stage in stages.data["results"]], [self.stage.pk])
        reports = self.client.get("/api/rapports-stage/")
        self.assertEqual(reports.status_code, status.HTTP_200_OK, reports.data)
        self.assertEqual([report["id"] for report in reports.data["results"]], [self.report.pk])
        draft = self.client.get(f"/api/rapports-stage/{private_draft.pk}/")
        self.assertIn(draft.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
        payload = {"status": "validated", "company_comment": "Bon travail."}
        not_assigned = self.client.patch(f"/api/rapports-stage/{self.other_report.pk}/", payload, format="json")
        self.assertIn(not_assigned.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
        assigned = self.client.patch(f"/api/rapports-stage/{self.report.pk}/", payload, format="json")
        self.assertEqual(assigned.status_code, status.HTTP_200_OK, assigned.data)
        self.report.refresh_from_db()
        self.assertEqual(self.report.validated_by, self.supervisor.user)

    def test_supervisor_can_publish_only_assigned_final_evaluation(self):
        self.client.force_authenticate(self.supervisor.user)
        payload = {"score": 8, "comments": "Travail satisfaisant."}
        other = self.client.post(
            "/api/evaluations/",
            {**payload, "candidature": self.other_stage.candidature_id},
            format="json",
        )
        self.assertEqual(other.status_code, status.HTTP_400_BAD_REQUEST)
        own = self.client.post(
            "/api/evaluations/", {**payload, "candidature": self.stage.candidature_id}, format="json"
        )
        self.assertEqual(own.status_code, status.HTTP_201_CREATED, own.data)
        self.assertEqual(Evaluation.objects.get().candidature_id, self.stage.candidature_id)
        certificate = self.client.get(f"/api/affectations-stage/{self.stage.pk}/attestation/")
        self.assertEqual(certificate.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.stage.certificates.exists())

    def test_supervisor_cannot_publish_recruiting_offers_or_change_subscription(self):
        self.client.force_authenticate(self.supervisor.user)
        publication = self.client.post("/api/offres-stage/", self.offer_data, format="json")
        self.assertEqual(publication.status_code, status.HTTP_403_FORBIDDEN)
        billing = self.client.patch(
            f"/api/company-subscriptions/{self.subscription.pk}/", {"plan_id": self.plan.pk}, format="json"
        )
        self.assertIn(billing.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
        applications = self.client.get("/api/candidatures/")
        if applications.status_code == status.HTTP_200_OK:
            self.assertEqual(applications.data["results"], [])
        else:
            self.assertIn(applications.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})

    def test_hr_can_publish_and_assign_a_supervisor(self):
        self.client.force_authenticate(self.hr.user)
        publication = self.client.post("/api/offres-stage/", self.offer_data, format="json")
        self.assertEqual(publication.status_code, status.HTTP_201_CREATED, publication.data)
        self.assertEqual(publication.data["company"], self.company.pk)
        assignment = self.client.patch(
            f"/api/affectations-stage/{self.stage.pk}/", {"supervisor_member": self.other_supervisor.pk},
            format="json",
        )
        self.assertEqual(assignment.status_code, status.HTTP_200_OK, assignment.data)
        self.stage.refresh_from_db()
        self.assertEqual(self.stage.supervisor_member_id, self.other_supervisor.pk)
        self.client.force_authenticate(self.supervisor.user)
        reassigned = self.client.get(f"/api/affectations-stage/{self.stage.pk}/")
        self.assertIn(reassigned.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})

    def test_hr_cannot_change_company_details_or_subscription(self):
        self.client.force_authenticate(self.hr.user)
        profile = self.client.patch(
            f"/api/companies/{self.company.pk}/", {"description": "Modification réservée"}, format="json"
        )
        self.assertEqual(profile.status_code, status.HTTP_403_FORBIDDEN)
        billing = self.client.patch(
            f"/api/company-subscriptions/{self.subscription.pk}/", {"plan_id": self.plan.pk}, format="json"
        )
        self.assertIn(billing.status_code, {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})

    def test_hr_cannot_assign_a_supervisor_from_another_company(self):
        other_company = Company.objects.create(
            name="Entreprise externe", secteur="Tech", description="Fixture", team_verified=True
        )
        outsider = make_member(other_company, "outside-supervisor@example.test", "supervisor")
        self.client.force_authenticate(self.hr.user)
        response = self.client.patch(
            f"/api/affectations-stage/{self.stage.pk}/", {"supervisor_member": outsider.pk}, format="json"
        )
        self.assertIn(
            response.status_code,
            {status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND},
        )
        self.stage.refresh_from_db()
        self.assertEqual(self.stage.supervisor_member_id, self.supervisor.pk)

    def test_report_notification_follows_current_stage_access(self):
        viewer = make_member(self.company, "stages-viewer@example.test", "viewer")
        self.client.force_authenticate(self.stage.student.user)
        submitted = self.client.post(
            "/api/rapports-stage/",
            {
                "affectation": self.stage.pk,
                "week_start": self.monday - timedelta(weeks=1),
                "activities": "Travail soumis",
                "status": "submitted",
            },
            format="json",
        )
        self.assertEqual(submitted.status_code, status.HTTP_201_CREATED, submitted.data)
        notifications = Notification.objects.filter(notification_type="report_submitted")
        self.assertEqual(
            set(notifications.values_list("recipient_id", flat=True)),
            {self.hr.user_id, self.supervisor.user_id},
        )
        self.assertFalse(notifications.filter(recipient=viewer.user).exists())
        notification = notifications.get(recipient=self.supervisor.user)
        self.client.force_authenticate(self.supervisor.user)
        detail_url = f"/api/notifications/{notification.pk}/"
        visible = self.client.get(detail_url)
        self.assertEqual(visible.status_code, status.HTTP_200_OK, visible.data)
        self.assertEqual(visible.data["data"]["stage_id"], self.stage.pk)
        self.assertEqual(self.client.get("/api/notifications/unread-count/").data["count"], 1)

        self.client.force_authenticate(self.hr.user)
        reassigned = self.client.patch(
            f"/api/affectations-stage/{self.stage.pk}/",
            {"supervisor_member": self.other_supervisor.pk},
            format="json",
        )
        self.assertEqual(reassigned.status_code, status.HTTP_200_OK, reassigned.data)
        self.client.force_authenticate(self.supervisor.user)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.post(f"{detail_url}mark-read/", {}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.get("/api/notifications/unread-count/").data["count"], 0)
        PushDevice.objects.create(
            user=self.supervisor.user, platform="android", expo_push_token="ExpoPushToken[scope-test]"
        )
        with patch("appstage.tasks.requests.post") as push_provider:
            self.assertEqual(send_push_notification(notification.pk), 0)
        push_provider.assert_not_called()


class CompanyTeamInitializationTests(APITestCase):
    def test_only_unambiguous_legacy_membership_becomes_admin(self):
        solo = Company.objects.create(name="Une adhésion", secteur="Tech", description="Fixture")
        ambiguous = Company.objects.create(name="Plusieurs membres", secteur="Tech", description="Fixture")
        overlap = Company.objects.create(name="Adhésion partagée", secteur="Tech", description="Fixture")
        read_only = Company.objects.create(name="Consultation seule", secteur="Tech", description="Fixture")
        solo_hr = make_member(solo, "solo@example.test", "hr")
        ambiguous_hr = make_member(ambiguous, "ambiguous-rh@example.test", "hr")
        ambiguous_other = make_member(ambiguous, "ambiguous-other@example.test", "hr")
        overlap_hr = CompanyUser.objects.create(user=ambiguous_hr.user, company=overlap, role="hr")
        viewer = make_member(read_only, "viewer@example.test", "viewer")

        migration = import_module("appstage.migrations.0030_initialize_company_teams").Migration
        old_state = MigrationLoader(connection).project_state([("appstage", "0029_company_team")])
        migration.operations[0].code(old_state.apps, SimpleNamespace(connection=connection))

        solo.refresh_from_db()
        solo_hr.refresh_from_db()
        self.assertTrue(solo.team_verified)
        self.assertEqual(solo_hr.role, "admin")
        for member in (ambiguous_hr, ambiguous_other, overlap_hr, viewer):
            with self.subTest(member=member.pk):
                original_role = member.role
                member.refresh_from_db()
                self.assertEqual(member.role, original_role)
                self.assertFalse(member.company.team_verified)
