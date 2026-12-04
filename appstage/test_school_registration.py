import re
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import (
    Candidature, Company, CompanyUser, OffreStage, School, SchoolRegistration, SchoolUser, Student, User,
)

PASSWORD = "MotDePasseTest123!"
URL = "/api/school-registrations/"
PDF = b"%PDF-1.4 contenu officiel"


class SchoolRegistrationTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.school = School.objects.create(name="Université d’essai Totinda")
        self.staff = User.objects.create_superuser(email="staff@example.test", username="staff", password=PASSWORD)

    def payload(self, **changes):
        data = {
            "school": self.school.pk, "first_name": "Aline", "last_name": "Mbuyi", "job_title": "Rectrice",
            "email": "Rectorat@example.test", "telephone": "+243810000000", "legal_document_type": "decree",
            "legal_document_number": "AM-001", "nif": "A1234567B",
            "legal_document": SimpleUploadedFile("arrete.pdf", PDF, "application/pdf"),
            "nif_document": SimpleUploadedFile("nif.png", b"\x89PNG\r\n\x1a\ncontenu", "image/png"),
        }
        data.update(changes)
        return {key: value for key, value in data.items() if value is not None}

    def submit(self, **changes):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, self.payload(**changes), format="multipart")

    def decide(self, registration, **data):
        self.client.force_login(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("admin:appstage_schoolregistration_change", args=[registration.pk]),
                {"school": registration.school_id or "", "rejection_reason": "", **data},
            )

    def approved_token(self):
        self.assertEqual(self.submit().status_code, 201)
        registration = SchoolRegistration.objects.get()
        response = self.decide(registration, decision="approved")
        self.assertEqual(response.status_code, 302)
        return re.search(r"/activation-ecole#token=([\w-]+)", mail.outbox[-1].body).group(1)

    def activate(self, token, password=PASSWORD):
        return self.client.post(f"{URL}activate/", {"token": token, "password": password}, format="json")

    def test_request_alerts_totinda_without_creating_an_account(self):
        response = self.submit()
        self.assertEqual(response.status_code, 201, response.data)
        registration = SchoolRegistration.objects.get()
        self.assertEqual(registration.status, "pending")
        self.assertEqual(registration.documents.count(), 2)
        self.assertFalse(User.objects.filter(email="rectorat@example.test").exists())
        alert, receipt = mail.outbox
        self.assertEqual(alert.to, ["contact@totinda.com"])
        self.assertIn(f"/admin/appstage/schoolregistration/{registration.pk}/change/", alert.body)
        self.assertEqual(alert.attachments, [])
        self.assertEqual(receipt.to, ["rectorat@example.test"])

    def test_request_survives_an_email_queue_failure(self):
        with patch("appstage.school_registration.send_school_registration_alert.apply_async", side_effect=OSError):
            self.assertEqual(self.submit().status_code, 201)
        self.assertTrue(SchoolRegistration.objects.exists())

    def test_invalid_requests_are_refused(self):
        cases = {
            "legal_document": {"legal_document": SimpleUploadedFile("a.pdf", b"<html>", "application/pdf")},
            "nif_document": {"nif_document": None},
            "nif": {"nif": ""},
            "school": {"school": None},
        }
        for field, changes in cases.items():
            with self.subTest(field=field):
                response = self.submit(**changes)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)
        self.assertFalse(SchoolRegistration.objects.exists())

    def test_public_request_cannot_choose_its_status_and_is_not_readable(self):
        self.submit(status="approved")
        self.assertEqual(SchoolRegistration.objects.get().status, "pending")
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_duplicate_pending_request_and_flood_are_refused(self):
        self.submit()
        self.assertIn("email", self.submit().data)
        for _ in range(3):
            self.submit()
        self.assertEqual(self.submit().status_code, 429)

    def test_approval_then_activation_opens_the_school_account_once(self):
        token = self.approved_token()
        self.assertFalse(User.objects.filter(email="rectorat@example.test").exists())
        self.assertEqual(self.activate(token, "123").status_code, 400)
        self.assertEqual(self.activate(token).status_code, 200)
        membership = SchoolUser.objects.get(school=self.school)
        self.assertEqual((membership.role, membership.user.role), ("admin", "school"))
        self.assertFalse(membership.user.is_staff)
        login = self.client.post("/api/token/", {"email": "rectorat@example.test", "password": PASSWORD}, format="json")
        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(self.activate(token).status_code, 400)

    def test_expired_link_is_refused_and_can_be_reissued(self):
        token = self.approved_token()
        SchoolRegistration.objects.update(token_expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.activate(token).status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("admin:appstage_schoolregistration_changelist"), {
                "action": "resend_activation", "_selected_action": [SchoolRegistration.objects.get().pk],
            })
        new_token = re.search(r"#token=([\w-]+)", mail.outbox[-1].body).group(1)
        self.assertEqual(self.activate(token).status_code, 400)
        self.assertEqual(self.activate(new_token).status_code, 200)

    def test_unlisted_school_is_added_only_on_approval(self):
        self.submit(school=None, school_name="Institut hors catalogue")
        self.assertFalse(School.objects.filter(name="Institut hors catalogue").exists())
        registration = SchoolRegistration.objects.get()
        self.assertEqual(self.decide(registration, decision="approved").status_code, 302)
        self.assertEqual(School.objects.get(name="Institut hors catalogue").contact_email, "")

    def test_approval_requires_catalogue_choice_and_free_email(self):
        self.submit(school=None, school_name=self.school.name)
        User.objects.create_user(email="rectorat@example.test", username="x", password=PASSWORD, role="student")
        response = self.decide(SchoolRegistration.objects.get(), decision="approved")
        self.assertEqual(set(response.context["adminform"].form.errors), {"school", "decision"})
        self.assertEqual(SchoolRegistration.objects.get().status, "pending")

    def test_rejection_requires_a_reason_and_informs_the_applicant(self):
        self.submit()
        registration = SchoolRegistration.objects.get()
        self.assertEqual(self.decide(registration, decision="rejected").status_code, 200)
        self.assertEqual(self.decide(registration, decision="rejected", rejection_reason="NIF illisible").status_code, 302)
        self.assertEqual(SchoolRegistration.objects.get().status, "rejected")
        self.assertIn("NIF illisible", mail.outbox[-1].body)

    def test_documents_are_reserved_for_authorised_staff(self):
        self.submit()
        document = SchoolRegistration.objects.get().documents.get(kind="legal")
        url = reverse("admin:appstage_schoolregistration_document", args=[document.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        limited = User.objects.create_user(email="l@example.test", username="l", password=PASSWORD, is_staff=True)
        self.client.force_login(limited)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.staff)
        response = self.client.get(url)
        self.assertEqual(response.content, PDF)
        self.assertIn("attachment", response["Content-Disposition"])


class SchoolStudentPrivacyTests(APITestCase):
    def setUp(self):
        school = School.objects.create(name="Université confidentialité")
        user = User.objects.create_user(email="s@example.test", username="s", password=PASSWORD, role="student")
        self.student = Student.objects.create(user=user, school=school, cv="cvs/prive.pdf")
        school_account = User.objects.create_user(email="e@example.test", username="e", password=PASSWORD, role="school")
        self.membership = SchoolUser.objects.create(user=school_account, school=school)

    def listing(self, user):
        self.client.force_authenticate(user)
        return self.client.get("/api/students/").data["results"]

    def test_school_sees_its_student_without_cv(self):
        (row,) = self.listing(self.membership.user)
        self.assertEqual(row["id"], self.student.pk)
        self.assertNotIn("cv", row)

    def test_student_and_recruiting_company_keep_the_cv(self):
        company = Company.objects.create(name="Recruteur", secteur="Tech", description="x")
        recruiter = User.objects.create_user(email="r@example.test", username="r", password=PASSWORD, role="company")
        CompanyUser.objects.create(user=recruiter, company=company, role="hr")
        today = timezone.localdate()
        offer = OffreStage.objects.create(
            company=company, title="Stage", description="x", start_date=today, end_date=today + timedelta(days=30),
        )
        Candidature.objects.create(student=self.student, offre_stage=offer, motivation="x")
        for user in (self.student.user, recruiter):
            with self.subTest(user=user.email):
                self.assertIn("prive.pdf", self.listing(user)[0]["cv"])

    def test_suspended_school_member_sees_no_student(self):
        self.membership.is_active = False
        self.membership.save()
        self.assertEqual(self.listing(self.membership.user), [])
