from django.db.models import Q
from django_celery_beat.schedulers import DatabaseScheduler


class MySQLDatabaseScheduler(DatabaseScheduler):
    """Planificateur compatible avec mysql-connector.

    Ce pilote transmet « %% » tel quel à MySQL, ce qui rend invalide le préfiltrage horaire de
    django-celery-beat. Ce préfiltrage est une optimisation : les échéances restent respectées.
    """

    def _get_crontab_exclude_query(self):
        return Q()
