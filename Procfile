web: gunicorn app.main:app --workers $WEB_CONCURRENCY --threads $THREADS ${PRELOAD_APP:+--preload}
clock: python app/jobs.py
worker: celery -A app.celery_app:celery worker --loglevel=info --concurrency=2
