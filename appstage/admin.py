from django.contrib import admin
from django.contrib.auth.admin import UserAdmin 
from django.contrib.auth.forms import UserCreationForm
from django import forms
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.urls import path, reverse
from django.utils.html import format_html_join
from .company_verification import decide_verification
from .models import CompanyVerification, CompanyVerificationDocument
from .models import Partner, SchoolRecommendation, SchoolRegistration, SchoolRegistrationDocument, StudentSchoolAffiliation
from .school_registration import decide_registration, issue_activation_link
from .models import User, Student, SocialIdentity, School, SchoolUser, Company,CompanyUser, OffreStage, Candidature, AffectationStage, StageWeeklyReport, StageCertificate, Notification, PushDevice, Evaluation, Competence, Formation, CompanySubscription, SubscriptionPlan, Payment, Config
# Register your models here.


class PartnerAdminForm(forms.ModelForm):
    class Meta:
        model = Partner
        fields = '__all__'

    def clean_image(self):
        image = self.cleaned_data.get('image')
        if image and image.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Le logo ne doit pas dépasser 5 Mo.")
        return image


@admin.register(Partner)
class PartnerAdmin(admin.ModelAdmin):
    form = PartnerAdminForm
    list_display = ('name', 'position', 'is_active')
    list_editable = ('position', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('name',)
    ordering = ('position', 'id')


class OfficialDocumentsMixin:
    """Pièces conservées en base, téléchargeables seulement par le personnel habilité."""
    document_model = None

    def has_add_permission(self, request):
        return False

    @property
    def document_url_name(self):
        return f'appstage_{self.model._meta.model_name}_document'

    @admin.display(description="Pièces")
    def document_links(self, obj):
        return format_html_join(' · ', '<a href="{}">{}</a>', (
            (reverse(f'admin:{self.document_url_name}', args=[document.pk]), document.get_kind_display())
            for document in obj.documents.defer('content')
        ))

    def get_urls(self):
        return [
            path(
                'documents/<int:document_id>/', self.admin_site.admin_view(self.download_document),
                name=self.document_url_name,
            ),
            *super().get_urls(),
        ]

    def download_document(self, request, document_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        document = self.document_model.objects.filter(pk=document_id).first()
        if document is None:
            raise Http404
        extension = {'application/pdf': 'pdf', 'image/jpeg': 'jpg', 'image/png': 'png'}[document.content_type]
        return HttpResponse(bytes(document.content), content_type=document.content_type, headers={
            'Content-Disposition': f'attachment; filename="{document.kind}-{document.pk}.{extension}"',
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
        })


class CompanyVerificationForm(forms.ModelForm):
    decision = forms.ChoiceField(label="Décision", required=False)

    class Meta:
        model = CompanyVerification
        fields = ['rejection_reason']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Status = CompanyVerification.Status
        self.fields['decision'].choices = {
            Status.PENDING: [
                ('', 'Laisser en attente'), (Status.APPROVED, 'Vérifier l’entreprise'), (Status.REJECTED, 'Refuser'),
            ],
            Status.APPROVED: [('', 'Conserver le badge'), (Status.REJECTED, 'Retirer le badge')],
        }.get(self.instance.status, [('', '—')])

    def clean(self):
        data = super().clean()
        decision = data.get('decision')
        if decision == CompanyVerification.Status.REJECTED and not data.get('rejection_reason', '').strip():
            self.add_error('rejection_reason', "Indiquez le motif communiqué à l’entreprise.")
        if decision == CompanyVerification.Status.APPROVED and self.instance.company.name != self.instance.company_name:
            self.add_error('decision', "L’entreprise a changé de nom depuis sa demande. Refusez-la pour en recevoir une nouvelle.")
        return data


@admin.register(CompanyVerification)
class CompanyVerificationAdmin(OfficialDocumentsMixin, admin.ModelAdmin):
    form = CompanyVerificationForm
    document_model = CompanyVerificationDocument
    list_display = ('company_name', 'status', 'created_at', 'reviewed_at')
    list_filter = ('status',)
    search_fields = ('company_name', 'rccm', 'nif')
    details = (
        'company', 'company_name', 'rccm', 'nif', 'document_links', 'status', 'submitted_by', 'created_at',
        'reviewed_by', 'reviewed_at',
    )

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status == CompanyVerification.Status.REJECTED:
            return (*self.details, 'rejection_reason')
        return self.details

    def get_fields(self, request, obj=None):
        fields = [*self.details, 'rejection_reason']
        if obj and obj.status != CompanyVerification.Status.REJECTED and self.has_change_permission(request, obj):
            fields.append('decision')
        return fields

    def save_model(self, request, obj, form, change):
        decision = form.cleaned_data.get('decision')
        if decision and not decide_verification(obj, decision, request.user):
            self.message_user(request, "Cette demande a déjà été traitée.", level='warning')


class SchoolRegistrationForm(forms.ModelForm):
    decision = forms.ChoiceField(
        label="Décision", required=False,
        choices=[
            ('', 'Laisser en attente'),
            (SchoolRegistration.Status.APPROVED, 'Valider et envoyer le lien d’activation'),
            (SchoolRegistration.Status.REJECTED, 'Refuser'),
        ],
    )

    class Meta:
        model = SchoolRegistration
        fields = ['school', 'rejection_reason']

    def clean(self):
        data = super().clean()
        decision = data.get('decision')
        if decision == SchoolRegistration.Status.REJECTED and not data.get('rejection_reason', '').strip():
            self.add_error('rejection_reason', "Indiquez le motif communiqué à l’établissement.")
        if decision == SchoolRegistration.Status.APPROVED:
            if User.objects.filter(email__iexact=self.instance.email).exists():
                self.add_error('decision', "Un compte Totinda utilise déjà l’adresse du responsable.")
            if not data.get('school'):
                if not self.instance.school_name:
                    self.add_error('school', "Sélectionnez un établissement.")
                elif School.objects.filter(name__iexact=self.instance.school_name).exists():
                    self.add_error('school', "Cet établissement figure déjà au catalogue : sélectionnez-le.")
        return data


@admin.register(SchoolRegistration)
class SchoolRegistrationAdmin(OfficialDocumentsMixin, admin.ModelAdmin):
    form = SchoolRegistrationForm
    document_model = SchoolRegistrationDocument
    list_display = ('display_name', 'email', 'status', 'created_at', 'activated_at')
    list_filter = ('status',)
    search_fields = ('school__name', 'school_name', 'email', 'nif')
    list_select_related = ('school',)
    autocomplete_fields = ('school',)
    actions = ('resend_activation',)
    details = (
        'school_name', 'existing_accounts', 'first_name', 'last_name', 'job_title', 'email', 'telephone',
        'legal_document_type', 'legal_document_number', 'nif', 'document_links', 'status', 'created_at',
        'reviewed_by', 'reviewed_at', 'token_expires_at', 'activated_at',
    )

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status != SchoolRegistration.Status.PENDING:
            return (*self.details, 'school', 'rejection_reason')
        return self.details

    def get_fields(self, request, obj=None):
        fields = ['school', *self.details, 'rejection_reason']
        if obj and obj.status == SchoolRegistration.Status.PENDING and self.has_change_permission(request, obj):
            fields.append('decision')
        return fields

    @admin.display(description="Comptes déjà rattachés")
    def existing_accounts(self, obj):
        if not obj.school_id:
            return "—"
        return ", ".join(obj.school.schooluser_set.values_list('user__email', flat=True)) or "Aucun"

    def save_model(self, request, obj, form, change):
        decision = form.cleaned_data.get('decision')
        if not decision:
            super().save_model(request, obj, form, change)
        elif not decide_registration(obj, decision, request.user):
            self.message_user(request, "Cette demande a déjà été traitée.", level='warning')

    @admin.action(description="Renvoyer le lien d’activation", permissions=['change'])
    def resend_activation(self, request, queryset):
        registrations = queryset.filter(status=SchoolRegistration.Status.APPROVED, activated_at__isnull=True)
        for registration in registrations:
            issue_activation_link(registration)
        self.message_user(request, f"{len(registrations)} lien(s) d’activation envoyé(s).")


@admin.register(StudentSchoolAffiliation)
class StudentSchoolAffiliationAdmin(admin.ModelAdmin):
    list_display = ('student', 'school', 'status', 'decided_by', 'decided_at')
    list_filter = ('status',)
    search_fields = ('student__user__email', 'school__name')
    raw_id_fields = ('student', 'school', 'decided_by')


@admin.register(SchoolRecommendation)
class SchoolRecommendationAdmin(admin.ModelAdmin):
    list_display = ('student', 'school', 'offer', 'created_at', 'declined_at')
    search_fields = ('student__user__email', 'school__name', 'offer__title')
    raw_id_fields = ('student', 'school', 'offer', 'recommended_by')


class CustomUserAdmin(UserAdmin):
    add_form = UserCreationForm
    list_display = ('id', 'username', 'is_active', 'email', 'postnom', 'prenom', 'role')
    search_fields = ('username', 'email', 'postnom', 'prenom')
    list_filter = ('role',)
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'password1', 'password2', 'role','telephone','profile_picture'),  # Ajoutez le champ "role" ici
        }),
    )
    fieldsets = UserAdmin.fieldsets + (
        ('Informations personnalisées', {
            'fields': ('postnom', 'prenom','role', 'telephone','profile_picture'),
        }),
    )
class OffreStageAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'company', 'start_date', 'end_date')
    search_fields = ('title', 'company__name')
    list_filter = ('company', 'start_date', 'end_date') 
    ordering = ('-start_date',)

class CandidatureAdmin(admin.ModelAdmin):
    list_display = ('id', 'student', 'offre_stage', 'status', 'reviewed_at', 'created_at')
    search_fields = ('student__user__username', 'offre_stage__title')
    list_filter = ('status', 'created_at')
    ordering = ('-created_at',)

class SchoolAdmin(admin.ModelAdmin):
    list_display = ('name', 'sigle', 'category', 'ownership', 'territory', 'province', 'approval_status', 'is_active')
    search_fields = ('name', 'sigle', 'territory', 'province', 'registry_id')
    list_filter = ('category', 'ownership', 'province', 'approval_status', 'is_active')
    ordering = ('name', 'province', 'territory')

class AffectationStageAdmin(admin.ModelAdmin):
    list_display = ('id', 'student', 'offre_stage', 'status', 'start_date', 'end_date', 'assigned_on')
    search_fields = ('student__user__username', 'student__user__email', 'offre_stage__title')
    list_filter = ('status', 'start_date', 'end_date')
    ordering = ('-assigned_on',)

class StageWeeklyReportAdmin(admin.ModelAdmin):
    list_display = ('id', 'affectation', 'week_start', 'status', 'submitted_at', 'validated_at')
    search_fields = ('affectation__student__user__email', 'affectation__offre_stage__title')
    list_filter = ('status', 'week_start')
    ordering = ('-week_start',)
    
class CompanyAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'secteur', 'team_verified')
    search_fields = ('name', 'secteur')
    list_filter = ('team_verified',)
    ordering = ('name',)


class CompanyUserAdmin(admin.ModelAdmin):
    list_display = ('user', 'company', 'role', 'is_active')
    list_filter = ('role', 'is_active')
    search_fields = ('user__email', 'company__name')


class CompanySubscriptionAdmin(admin.ModelAdmin):
    list_display = ('id', 'company', 'plan', 'start_date', 'end_date','nbre_offres', 'next_plan', 'change_effective_date')
    search_fields = ('company__name', 'plan__name')
    ordering = ('-start_date',) 
class SubscriptionPlanAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'duration_days', 'max_offres','price')
    search_fields = ('name',)
    ordering = ('-id',)  
class PaymentAdmin(admin.ModelAdmin):
    list_display = ('id', 'company', 'amount', 'transaction_id', 'status', 'created_at')
    search_fields = ('company__name', 'transaction_id')
    list_filter = ('status', 'created_at')
    ordering = ('-created_at',) 
admin.site.register(User, CustomUserAdmin)
admin.site.register(Student, admin.ModelAdmin)  # Assuming StudentAdmin is not defined, using default ModelAdmin
admin.site.register(SocialIdentity, admin.ModelAdmin)
admin.site.register(School, SchoolAdmin)
admin.site.register(SchoolUser, admin.ModelAdmin)  # Assuming SchoolUserAdmin is not defined, using default ModelAdmin
admin.site.register(Company, CompanyAdmin)  # Assuming CompanyAdmin is not defined, using default ModelAdmin
admin.site.register(CompanyUser, CompanyUserAdmin)
admin.site.register(OffreStage, OffreStageAdmin)  # Using the defined OffreStageAdmin
admin.site.register(Candidature, CandidatureAdmin)  # Using the defined CandidatureAdmin
admin.site.register(AffectationStage, AffectationStageAdmin)
admin.site.register(StageWeeklyReport, StageWeeklyReportAdmin)
admin.site.register(StageCertificate, admin.ModelAdmin)
admin.site.register(Notification, admin.ModelAdmin)
admin.site.register(PushDevice, admin.ModelAdmin)
admin.site.register(Evaluation, admin.ModelAdmin)  # Assuming EvaluationAdmin is not defined, using default ModelAdmin
admin.site.register(Competence, admin.ModelAdmin)  # Assuming CompetenceAdmin is not defined, using default ModelAdmin
admin.site.register(Formation, admin.ModelAdmin)  # Assuming FormationAdmin is not defined, using default ModelAdmin
admin.site.register(CompanySubscription, CompanySubscriptionAdmin)  # Using the defined CompanySubscriptionAdmin
admin.site.register(SubscriptionPlan, SubscriptionPlanAdmin)  # Using the defined SubscriptionPlanAdmin
admin.site.register(Payment, PaymentAdmin)  # Using the defined PaymentAdmin
admin.site.register(Config, admin.ModelAdmin)  # Assuming ConfigAdmin is not defined, using default ModelAdmin
