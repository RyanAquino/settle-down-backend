"""The Celery app the background scan worker runs, configured from Django settings.

Start a worker with ``celery -A settledown worker --pool prefork``. Settings
named ``CELERY_*`` configure it, and the tasks live in each app's ``tasks``
module, found by ``autodiscover_tasks``.
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settledown.settings")

app = Celery("settledown")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
