import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from celery import Celery
from dotenv import load_dotenv


load_dotenv()

managed_redis_url = os.getenv('REDIS_URL') or os.getenv('REDIS_TLS_URL')
default_broker_url = managed_redis_url or 'redis://localhost:6379/0'
default_result_backend = managed_redis_url or 'redis://localhost:6379/1'


def _require_tls_certificate_verification(redis_url):
    """Set Celery's required SSL option for Heroku's rediss:// URLs."""
    parsed = urlsplit(redis_url)
    if parsed.scheme != 'rediss':
        return redis_url

    query = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == 'ssl_cert_reqs' for key, _value in query):
        query.append(('ssl_cert_reqs', 'CERT_REQUIRED'))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


celery = Celery(
    'my_mis2018',
    broker=_require_tls_certificate_verification(
        os.getenv('CELERY_BROKER_URL', default_broker_url)
    ),
    backend=_require_tls_certificate_verification(
        os.getenv('CELERY_RESULT_BACKEND', default_result_backend)
    ),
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
