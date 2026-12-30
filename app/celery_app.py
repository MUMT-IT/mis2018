import os

from celery import Celery
from dotenv import load_dotenv


load_dotenv()

managed_redis_url = os.getenv('REDIS_URL') or os.getenv('REDIS_TLS_URL')
default_broker_url = managed_redis_url or 'redis://localhost:6379/0'
default_result_backend = managed_redis_url or 'redis://localhost:6379/1'

celery = Celery(
    'my_mis2018',
    broker=os.getenv('CELERY_BROKER_URL', default_broker_url),
    backend=os.getenv('CELERY_RESULT_BACKEND', default_result_backend),
)
celery.conf.update(
    accept_content=['json'],
    result_accept_content=['json'],
    task_serializer='json',
    result_serializer='json',
    task_track_started=True,
    result_expires=3600,
)

# Import tasks so the worker registers them when this module is loaded.
import app.tasks  # noqa: E402,F401
