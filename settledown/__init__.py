"""The project package, which loads the Celery app whenever Django starts.

Loading it here binds the shared tasks to it, so a web request publishes
through the configured broker.
"""

from settledown.celery import app as celery_app

__all__ = ("celery_app",)
