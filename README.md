# mis2018

## Christmas and New Year theme

Set `HOLIDAY_THEME=1` in the web app environment to enable the Christmas
wallpaper, snowfall, and seasonal accents across the site. Set it to `0`
or remove it to restore the standard theme.
Restart the web app after changing the setting.

## Local Celery worker

Celery uses local Redis by default at `redis://localhost:6379/0`, with task
results stored at `redis://localhost:6379/1`. Override these with
`CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` when needed.

Start Redis with `brew services start redis`, then run the worker in one
terminal:

```bash
.venv/bin/celery -A app.celery_app:celery worker --loglevel=info --pool=solo
```

In another terminal, send the smoke-test task:

```bash
.venv/bin/python -c "from app.tasks import ping; result = ping.delay(); print(result.get(timeout=10))"
```

The expected result is `{'status': 'pong'}`. The worker can be stopped with
Ctrl+C.

The `Procfile` defines the Heroku `worker` process. Before enabling it in a
Heroku app, attach a Redis service and scale `worker` to one dyno. Celery uses
Heroku's `REDIS_URL` automatically, or the explicit `CELERY_BROKER_URL` and
`CELERY_RESULT_BACKEND` config vars when set.
