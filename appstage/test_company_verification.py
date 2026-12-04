from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import Company, CompanyUser, CompanyVerification, OffreStage, Student, User

URL = "/api/company-verification/"
PDF = b"%PDF-1.4 rccm"


class CompanyVerificationTests(APITestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Kin Tech", secteur="Tech", description="x", team_verified=True)
        self.admin, self.hr = [self.member(role) for role in ("admin", "hr")]
        self.staff = User.objects.create_superuser(email="staff@example.test", username="staff", password="x")
        self.student = User.objects.create_user(email="s@example.test", username="s", password="x", role="student")

    def member(self, role):
        user = User.objects.create_user(email=f"{role}@example.test", username=role, password="x", role="company")
        CompanyUser.objects.create(user=user, company=self.company, role=role)
        return user

    def submit(self, user=None, **changes):
        self.client.force_authenticate(user or self.admin)
        data = {
            "rccm": "CD/KIN/RCCM/1", "nif": "A1",
            "rccm_document": SimpleUploadedFile("r.pdf", PDF), "nif_document": SimpleUploadedFile("n.pdf", PDF),
            **changes,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, data, format="multipart")

    def decide(self, decision, reason=""):
        self.client.force_authenticate(None)
        self.client.force_login(self.staff)
        url = reverse("admin:appstage_companyverification_change", args=[CompanyVerification.objects.latest("pk").pk])
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, {"decision": decision, "rejection_reason": reason})

    def badge(self):
        self.client.force_authenticate(self.student)
        return self.client.get(f"/api/companies/{self.company.pk}/").data["is_verified"]

    def test_badge_appears_only_after_the_documents_are_checked(self):
        self.assertFalse(self.badge())
        self.assertEqual(self.submit().status_code, 201)
        self.assertEqual(mail.outbox[-1].to, ["contact@totinda.com"])
        self.assertFalse(self.badge())
        self.assertEqual(self.submit().status_code, 400)
        self.assertEqual(self.decide("approved").status_code, 302)
        self.assertEqual(mail.outbox[-1].to, [self.admin.email])
        self.assertTrue(self.badge())

    def test_mobile_offer_list_shows_the_badge(self):
        Student.objects.create(user=self.student)
        today = timezone.localdate()
        OffreStage.objects.create(company=self.company, title="Stage", description="x", start_date=today, end_date=today)
        self.submit()
        for decision, expected in ((None, False), ("approved", True)):
            if decision:
                self.decide(decision)
            self.client.force_authenticate(self.student)
            (offer,) = self.client.get("/api/offres-stage/offresactives/").data
            self.assertIs(offer["entreprise_verifiee"], expected)

    def test_company_cannot_verify_itself(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(f"/api/companies/{self.company.pk}/", {"is_verified": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.badge())

    def test_renaming_removes_the_badge_until_a_new_check(self):
        self.submit()
        self.decide("approved")
        self.client.force_authenticate(self.admin)
        self.client.patch(f"/api/companies/{self.company.pk}/", {"name": "Grande Banque"}, format="json")
        self.assertFalse(self.badge())
        self.assertEqual(self.submit().status_code, 201)
        self.assertEqual(self.decide("approved").status_code, 302)
        self.assertTrue(self.badge())

    def test_request_is_not_approved_under_another_name(self):
        self.submit()
        Company.objects.update(name="Grande Banque")
        self.assertEqual(self.decide("approved").status_code, 200)
        self.assertEqual(CompanyVerification.objects.get().status, "pending")

    def test_refusal_and_withdrawal_require_a_reason(self):
        self.submit()
        self.assertEqual(self.decide("rejected").status_code, 200)
        self.decide("rejected", "NIF illisible")
        self.assertIn("NIF illisible", mail.outbox[-1].body)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(URL).data["rejection_reason"], "NIF illisible")
        self.submit()
        self.decide("approved")
        self.decide("rejected", "RCCM expiré")
        self.assertFalse(self.badge())

    def test_only_company_admins_submit_valid_documents(self):
        for user in (self.hr, self.student):
            self.assertEqual(self.submit(user).status_code, 403)
        response = self.submit(nif_document=SimpleUploadedFile("n.pdf", b"<html>"))
        self.assertIn("nif_document", response.data)

    def test_documents_are_private(self):
        self.submit()
        document = CompanyVerification.objects.get().documents.get(kind="rccm")
        url = reverse("admin:appstage_companyverification_document", args=[document.pk])
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).content, PDF)
