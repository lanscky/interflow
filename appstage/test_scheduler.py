from django.conf import settings
from django.test import TestCase
from django.utils.module_loading import import_string
from django_celery_beat.models import CrontabSchedule, PeriodicTask

from project.celery import app


class SchedulerTests(TestCase):
    def test_tasks_load_without_the_modulo_rejected_by_mysql_connector(self):
        for hour in range(24):
            crontab = CrontabSchedule.objects.create(minute="0", hour=str(hour), timezone="Africa/Kinshasa")
            PeriodicTask.objects.create(name=f"h{hour}", task="x", crontab=crontab)
        scheduler = import_string(settings.CELERY_BEAT_SCHEDULER.replace(":", "."))(app=app, lazy=True)
        tasks = scheduler.enabled_models_qs()
        self.assertEqual(tasks.count(), 24)
        self.assertNotIn("%", str(tasks.query))
