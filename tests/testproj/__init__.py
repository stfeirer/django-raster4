# This will make sure the app is always imported when
# Django starts so that shared_task will use this app.
# Celery is optional (the ``celery`` extra); without it the suite runs with
# synchronous parsing (RASTER_USE_CELERY=0, see settings.py).
try:
    from .celery import app as celery_app
except ImportError:
    celery_app = None

__all__ = ['celery_app']
