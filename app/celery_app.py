import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from celery import Celery
from dotenv import load_dotenv


load_dotenv()

managed_redis_url = os.getenv('REDIS_URL') or os.getenv('REDIS_TLS_URL')
default_broker_url = managed_redis_url or 'redis://localhost:6379/0'
default_result_backend = managed_redis_url or 'redis://localhost:6379/1'


def _configure_redis_tls(redis_url, heroku_key_value_store=False):
    """Configure TLS for Redis URLs, accommodating Heroku KVS's self-signed cert."""
    parsed = urlsplit(redis_url)
    if parsed.scheme != 'rediss':
        return redis_url

    query = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == 'ssl_cert_reqs' for key, _value in query):
        # Heroku KVS presents a self-signed certificate chain. Its docs require
        # TLS but advise clients to disable certificate verification for KVS.
        cert_reqs = 'CERT_NONE' if heroku_key_value_store else 'CERT_REQUIRED'
        query.append(('ssl_cert_reqs', cert_reqs))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


broker_url = os.getenv('CELERY_BROKER_URL', default_broker_url)
result_backend_url = os.getenv('CELERY_RESULT_BACKEND', default_result_backend)
broker_uses_heroku_kvs = bool(managed_redis_url and broker_url == managed_redis_url)
backend_uses_heroku_kvs = bool(
    managed_redis_url and result_backend_url == managed_redis_url
)

celery = Celery(
    'my_mis2018',
    broker=_configure_redis_tls(broker_url, broker_uses_heroku_kvs),
    backend=_configure_redis_tls(result_backend_url, backend_uses_heroku_kvs),
)
celery.conf.update(
    accept_content=['json'],
    result_accept_content=['json'],
    task_serializer='json',
    result_serializer='json',
    task_track_started=True,
    result_expires=3600,
    broker_connection_retry=True,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        'max_retries': 5,
        'health_check_interval': 30,
        'socket_connect_timeout': 5,
        'socket_keepalive': True,
        'retry_on_timeout': True,
    },
    redis_backend_health_check_interval=30,
    redis_socket_connect_timeout=5,
    redis_socket_timeout=5,
    result_backend_always_retry=True,
    result_backend_max_retries=5,
    result_backend_base_sleep_between_retries_ms=100,
    result_backend_max_sleep_between_retries_ms=1000,
)

# Import tasks so the worker registers them when this module is loaded.
import app.tasks  # noqa: E402,F401
