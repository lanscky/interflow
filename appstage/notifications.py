from django.db import transaction
from django.db.models import BigIntegerField, Count, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from .models import AffectationStage, CompanyUser, Notification
from .permissions import RECRUITMENT_ROLES, company_for_user, scope_company_stages


def visible_notifications(user):
    queryset = Notification.objects.filter(recipient=user)
    if user.role != 'company':
        return queryset
    if not company_for_user(user):
        return queryset.none()
    stages = scope_company_stages(AffectationStage.objects.all(), user).values('pk')
    return queryset.alias(stage_id=Cast(KeyTextTransform('stage_id', 'data'), BigIntegerField())).filter(
        ~Q(notification_type='report_submitted') | Q(stage_id__in=stages),
    )


def _queue_push(notification_id):
    try:
        from .tasks import send_push_notification
        send_push_notification.delay(notification_id)
    except Exception:
        # La notification interne reste disponible même si le broker est indisponible.
        return


def notify_user(user, notification_type, title, message, data=None, unique_key=None):
    notification, _ = Notification.objects.get_or_create(
        unique_key=unique_key,
        defaults={
            'recipient': user,
            'notification_type': notification_type,
            'title': title,
            'message': message,
            'data': data or {},
        },
    ) if unique_key else (Notification.objects.create(
        recipient=user,
        notification_type=notification_type,
        title=title,
        message=message,
        data=data or {},
    ), True)
    if _:
        transaction.on_commit(
            lambda: _queue_push(notification.id),
            robust=True,
        )
    return notification


def notify_company(stage, notification_type, title, message, data=None, unique_key_prefix=None):
    notifications = []
    relations = stage.offre_stage.company.companyuser_set.filter(
        is_active=True, user__is_active=True, user__role='company',
    ).filter(
        Q(role__in=RECRUITMENT_ROLES) |
        Q(role=CompanyUser.Role.SUPERVISOR, pk=stage.supervisor_member_id),
    ).annotate(
        active_memberships=Count('user__company_user', filter=Q(user__company_user__is_active=True)),
    ).filter(active_memberships=1).select_related('user')
    for relation in relations:
        key = f"{unique_key_prefix}:user:{relation.user_id}" if unique_key_prefix else None
        notifications.append(notify_user(
            relation.user, notification_type, title, message, data, key,
        ))
    return notifications
