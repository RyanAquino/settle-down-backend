# Load the Celery app whenever Django starts, so shared tasks bind to it and a
# web request publishes through the configured broker.
from settledown.celery import app as celery_app

__all__ = ("celery_app",)
