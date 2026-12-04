from django.db import migrations
from django.db.models import Count


def initialize_company_teams(apps, schema_editor):
    Company = apps.get_model('appstage', 'Company')
    CompanyUser = apps.get_model('appstage', 'CompanyUser')
    database = schema_editor.connection.alias
    memberships = CompanyUser.objects.using(database)
    active = memberships.filter(is_active=True)
    eligible = active.filter(user__is_active=True, user__role='company')
    single_company = eligible.values('company_id').annotate(total=Count('pk')).filter(total=1)
    single_user = active.values('user_id').annotate(total=Count('pk')).filter(total=1)
    initial_admins = eligible.filter(
        company_id__in=single_company.values('company_id'),
        user_id__in=single_user.values('user_id'),
        role__in=('admin', 'hr'),
    ).values_list('pk', 'company_id')
    for membership_id, company_id in initial_admins.iterator(chunk_size=1000):
        memberships.filter(pk=membership_id).update(role='admin')
        Company.objects.using(database).filter(pk=company_id).update(team_verified=True)


class Migration(migrations.Migration):
    dependencies = [('appstage', '0029_company_team')]
    operations = [migrations.RunPython(initialize_company_teams, migrations.RunPython.noop)]
