from datetime import timedelta

from django.core import mail
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import (
    AffectationStage, Candidature, Company, CompanyUser, Evaluation, OffreStage, School, SchoolRecommendation,
    SchoolUser, StageCertificate, StageWeeklyReport, Student, StudentSchoolAffiliation, User,
)

PORTAL = "/api/school-portal/"


def make_user(name, role):
    return User.objects.create_user(email=f"{name}@example.test", username=name, password="x", role=role)


class SchoolPortalTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Université suivi")
        cls.other_school = School.objects.create(name="Université voisine")
        cls.member = SchoolUser.objects.create(user=make_user("ecole", "school"), school=cls.school, role="admin")
        cls.outsider = SchoolUser.objects.create(
            user=make_user("voisine", "school"), school=cls.other_school, role="admin",
        )
        cls.student = Student.objects.create(user=make_user("aline", "student"), school=cls.school, cv="cvs/prive.pdf")
        cls.idle = Student.objects.create(user=make_user("benoit", "student"), school=cls.school)
        company = Company.objects.create(name="Entreprise", secteur="Tech", description="x")
        cls.recruiter = make_user("rh", "company")
        CompanyUser.objects.create(user=cls.recruiter, company=company, role="hr")
        today = timezone.localdate()
        monday = today - timedelta(days=today.weekday())
        offers = [OffreStage.objects.create(
            company=company, title=title, description="x", start_date=today, end_date=today + timedelta(days=30),
        ) for title in ("Refusée", "Acceptée")]
        Candidature.objects.create(
            student=cls.student, offre_stage=offers[0], motivation="texte-motivation", status="rejected",
            company_message="Profil trop junior", letter_of_support="letters/privee.pdf",
        )
        accepted = Candidature.objects.create(
            student=cls.student, offre_stage=offers[1], motivation="x", status="accepted",
        )
        stage = AffectationStage.objects.create(
            candidature=accepted, student=cls.student, offre_stage=offers[1], status="completed",
            start_date=monday - timedelta(days=14), end_date=monday,
        )
        for index, status in enumerate(("draft", "submitted", "validated")):
            StageWeeklyReport.objects.create(
                affectation=stage, week_start=monday - timedelta(weeks=index), activities=f"rapport-{status}",
                status=status,
            )
        Evaluation.objects.create(candidature=accepted, score=8, comments="Bon travail")
        StageCertificate.objects.create(affectation=stage, version=1, revoked_at=timezone.now())
        cls.certificate = StageCertificate.objects.create(affectation=stage, version=2)

    def setUp(self):
        self.client.force_authenticate(self.member.user)

    def decide(self, student, status):
        return self.client.post(f"{PORTAL}students/{student.pk}/affiliation/", {"status": status}, format="json")

    def ids(self, **params):
        return [row["id"] for row in self.client.get(f"{PORTAL}students/", params).data["results"]]

    def test_detail_shows_the_journey_without_private_documents(self):
        response = self.client.get(f"{PORTAL}students/{self.student.pk}/")
        self.assertEqual(response.status_code, 200)
        statuses = {item["offer"]: item["status"] for item in response.data["application_list"]}
        self.assertEqual(statuses, {"Refusée": "rejected", "Acceptée": "accepted"})
        (stage,) = response.data["stages"]
        self.assertEqual({report["status"] for report in stage["reports"]}, {"submitted", "validated"})
        self.assertEqual(stage["evaluation"]["score"], 8)
        self.assertEqual(stage["certificate"], self.certificate.reference)
        body = response.content.decode()
        for private in ("prive.pdf", "privee.pdf", "rapport-draft", "texte-motivation"):
            self.assertNotIn(private, body)

    def test_summary_and_filters_agree(self):
        self.assertEqual(self.client.get(f"{PORTAL}summary/").data, {
            "students": 2, "to_confirm": 2, "without_stage": 1, "in_progress": 0, "completed": 1,
        })
        self.assertEqual(self.ids(stage="none"), [self.idle.pk])
        self.assertEqual(self.ids(stage="completed"), [self.student.pk])
        self.assertEqual(self.ids(search="alin"), [self.student.pk])
        self.assertEqual(self.client.get(f"{PORTAL}students/", {"stage": "x"}).status_code, 400)

    def test_other_school_and_other_roles_have_no_access(self):
        self.client.force_authenticate(self.outsider.user)
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.client.get(f"{PORTAL}students/{self.student.pk}/").status_code, 404)
        self.assertEqual(self.decide(self.student, "verified").status_code, 404)
        for user in (self.student.user, self.recruiter):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(f"{PORTAL}students/").status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"{PORTAL}students/").status_code, 401)

    def test_suspended_member_and_viewer_limits(self):
        SchoolUser.objects.filter(pk=self.member.pk).update(role="viewer")
        self.assertEqual(len(self.ids()), 2)
        self.assertEqual(self.decide(self.student, "verified").status_code, 403)
        SchoolUser.objects.filter(pk=self.member.pk).update(role="admin", is_active=False)
        self.assertEqual(self.client.get(f"{PORTAL}summary/").status_code, 403)

    def test_confirmation_is_visible_to_the_recruiter_for_that_school_only(self):
        self.assertEqual(self.decide(self.student, "verified").status_code, 200)
        self.client.force_authenticate(self.recruiter)
        url = f"/api/students/{self.student.pk}/"
        self.assertTrue(self.client.get(url).data["school_verified"])
        Student.objects.filter(pk=self.student.pk).update(school=self.other_school)
        self.assertFalse(self.client.get(url).data["school_verified"])

    def test_rejection_closes_the_file_but_is_reversible(self):
        self.assertEqual(self.decide(self.student, "rejected").status_code, 200)
        self.assertEqual(self.client.get(f"{PORTAL}students/{self.student.pk}/").status_code, 404)
        self.assertEqual(self.ids(), [self.idle.pk])
        (row,) = self.client.get(f"{PORTAL}students/", {"affiliation": "rejected"}).data["results"]
        self.assertEqual(set(row), {"id", "name", "affiliation"})
        self.assertNotIn(self.student.pk, [r["id"] for r in self.client.get("/api/students/").data["results"]])
        self.assertEqual(self.decide(self.student, "pending").status_code, 200)
        self.assertFalse(StudentSchoolAffiliation.objects.exists())
        self.assertEqual(len(self.ids()), 2)

    def test_rejected_student_can_still_apply(self):
        User.objects.filter(pk=self.student.user_id).update(
            prenom="Aline", postnom="Mbuyi", telephone="+243810000000",
        )
        Student.objects.filter(pk=self.student.pk).update(filiere="Informatique", niveau="Licence 3")
        self.decide(self.student, "rejected")
        today = timezone.localdate()
        offer = OffreStage.objects.create(
            company=Company.objects.get(), title="Nouvelle", description="x", start_date=today,
            end_date=today + timedelta(days=30),
        )
        self.client.force_authenticate(User.objects.get(pk=self.student.user_id))
        response = self.client.post("/api/candidatures/", {"offre_stage": offer.pk, "motivation": "Motivée"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)


class SchoolRecommendationTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Université recommandation")
        cls.member = SchoolUser.objects.create(user=make_user("ecole", "school"), school=cls.school, role="editor")
        user = make_user("aline", "student")
        User.objects.filter(pk=user.pk).update(prenom="Aline", postnom="Mbuyi", telephone="+243810000000")
        cls.student = Student.objects.create(
            user=User.objects.get(pk=user.pk), school=cls.school, filiere="Informatique", niveau="Licence 3",
        )
        company = Company.objects.create(name="Entreprise", secteur="Tech", description="x")
        cls.recruiter = make_user("rh", "company")
        CompanyUser.objects.create(user=cls.recruiter, company=company, role="hr")
        today = timezone.localdate()
        cls.offer, cls.second, cls.expired = [OffreStage.objects.create(
            company=company, title=title, description="x", start_date=today - timedelta(days=40),
            end_date=today + timedelta(days=days),
        ) for title, days in (("Offre A", 30), ("Offre B", 30), ("Expirée", -1))]

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def recommend(self, offer):
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_user(self.member.user).post(
                f"{PORTAL}students/{self.student.pk}/recommendations/",
                {"offer": offer.pk, "message": "Très sérieuse"}, format="json",
            )

    def apply(self, offer):
        response = self.as_user(self.student.user).post(
            "/api/candidatures/", {"offre_stage": offer.pk, "motivation": "Motivée"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response

    def seen_by_recruiter(self):
        rows = self.as_user(self.recruiter).get("/api/candidatures/").data["results"]
        return {row["offre_title"]: row["school_recommendation"] for row in rows}

    def statistics(self):
        rows = self.as_user(self.member.user).get(f"{PORTAL}recommendations/statistics/").data
        return {row["origin"]: row["applications"] for row in rows}

    def test_proposal_is_private_until_the_student_applies_normally(self):
        self.assertEqual(self.recommend(self.offer).status_code, 201)
        self.assertEqual(mail.outbox[-1].to, [self.student.user.email])
        self.assertEqual(self.seen_by_recruiter(), {})
        self.assertFalse(Candidature.objects.exists())
        self.apply(self.offer)
        seen = self.seen_by_recruiter()["Offre A"]
        self.assertEqual((seen["school"], seen["before_application"]), (self.school.name, True))
        self.assertEqual(self.statistics(), {"alone": 0, "recommended": 1, "supported": 0})

    def test_alone_and_supported_applications_are_distinguished(self):
        self.apply(self.offer)
        self.apply(self.second)
        self.recommend(self.second)
        seen = self.seen_by_recruiter()
        self.assertIsNone(seen["Offre A"])
        self.assertFalse(seen["Offre B"]["before_application"])
        self.assertEqual(self.statistics(), {"alone": 1, "recommended": 0, "supported": 1})

    def test_student_can_remove_it_for_good(self):
        self.recommend(self.offer)
        self.apply(self.offer)
        (item,) = self.as_user(self.student.user).get("/api/school-recommendations/").data
        url = f"/api/school-recommendations/{item['id']}/decline/"
        self.assertEqual(self.as_user(self.recruiter).post(url).status_code, 403)
        self.assertEqual(self.as_user(self.student.user).post(url).status_code, 204)
        self.assertIsNone(self.seen_by_recruiter()["Offre A"])
        self.assertEqual(self.recommend(self.offer).status_code, 400)
        pk = SchoolRecommendation.objects.get().pk
        self.assertEqual(self.client.delete(f"{PORTAL}recommendations/{pk}/").status_code, 400)

    def test_tracking_follows_the_company_decision(self):
        self.recommend(self.offer)
        read = lambda: self.as_user(self.member.user).get(f"{PORTAL}recommendations/").data["results"][0]
        self.assertEqual(read()["status"], "proposed")
        application = self.apply(self.offer).data["id"]
        self.assertEqual(read()["status"], "pending")
        response = self.as_user(self.recruiter).patch(
            f"/api/candidatures/{application}/", {"status": "accepted", "company_message": "Oui"}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(read()["status"], "accepted")
        self.assertIsNotNone(read()["stage_status"])
        self.assertEqual(self.recommend(self.offer).status_code, 400)

    def test_refused_recommendations(self):
        self.assertEqual(self.recommend(self.expired).status_code, 404)
        self.assertEqual(self.recommend(self.offer).status_code, 201)
        self.assertEqual(self.recommend(self.offer).status_code, 400)
        SchoolUser.objects.filter(pk=self.member.pk).update(role="viewer")
        self.assertEqual(self.recommend(self.second).status_code, 403)
        SchoolUser.objects.filter(pk=self.member.pk).update(school=School.objects.create(name="Autre"))
        self.assertEqual(self.recommend(self.second).status_code, 404)

    def test_rejecting_the_affiliation_removes_recommendations(self):
        self.recommend(self.offer)
        self.client.post(f"{PORTAL}students/{self.student.pk}/affiliation/", {"status": "rejected"}, format="json")
        self.assertFalse(SchoolRecommendation.objects.exists())
