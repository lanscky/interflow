from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .company_verification import CompanyVerificationViewSet
from .school_portal import SchoolPortalViewSet
from .school_recommendation import StudentRecommendationViewSet
from .school_registration import SchoolRegistrationViewSet
from .team import CompanyTeamViewSet
from .views import (
    UserViewSet, StudentViewSet, SchoolViewSet, SchoolUserViewSet,
    CompanyViewSet, CompanyUserViewSet, OffreStageViewSet,
    CandidatureViewSet, AffectationStageViewSet, StageWeeklyReportViewSet, StageCertificateViewSet, NotificationViewSet, PushDeviceViewSet, EvaluationViewSet,
    FormationViewSet, CompetenceViewSet,SubscriptionViewSet,CompanySubscriptionViewSet,PaymentViewSet,ConfigViewSet,
    GoogleLoginView, PlatformStatsView, PartnerViewSet,
)

router = DefaultRouter()
router.register(r'users', UserViewSet)
router.register(r'students', StudentViewSet)
router.register(r'schools', SchoolViewSet)
router.register(r'school-users', SchoolUserViewSet)
router.register(r'school-portal', SchoolPortalViewSet, basename='school-portal')
router.register(r'school-recommendations', StudentRecommendationViewSet, basename='school-recommendation')
router.register(r'school-registrations', SchoolRegistrationViewSet, basename='school-registration')
router.register(r'companies', CompanyViewSet)
router.register(r'company-users', CompanyUserViewSet)
router.register(r'company-team', CompanyTeamViewSet, basename='company-team')
router.register(r'company-verification', CompanyVerificationViewSet, basename='company-verification')
router.register(r'offres-stage', OffreStageViewSet)
router.register(r'candidatures', CandidatureViewSet)
router.register(r'affectations-stage', AffectationStageViewSet)
router.register(r'rapports-stage', StageWeeklyReportViewSet)
router.register(r'attestations', StageCertificateViewSet, basename='attestations')
router.register(r'notifications', NotificationViewSet, basename='notifications')
router.register(r'push-devices', PushDeviceViewSet, basename='push-devices')
router.register(r'evaluations', EvaluationViewSet)
router.register(r'formations', FormationViewSet)
router.register(r'competences', CompetenceViewSet)
router.register(r'subscription', SubscriptionViewSet, basename='subscription')
router.register(r'company-subscriptions', CompanySubscriptionViewSet, basename='company-subscription')
router.register(r'payments', PaymentViewSet, basename='payment')
router.register(r'config', ConfigViewSet, basename='config')
router.register(r'partners', PartnerViewSet, basename='partner')

urlpatterns = [
    path('auth/google/', GoogleLoginView.as_view(), name='google-login'),
    path('public/stats/', PlatformStatsView.as_view(), name='platform-stats'),
    path('', include(router.urls)),
]
