# Loaded automatically by gunicorn from the working directory (in addition to
# the CLI flags in render.yaml / Procfile, which set workers/timeout/bind).

# Threads: the single sync worker served ONE request at a time, so a ~100 s
# deep-thinking AI call (daily briefing, AI suggestion, form check) made every
# tab wait about a minute. 8 threads let pages load while the AI thinks.
# Keep 1 worker: the built-in scheduler, rest-timer alerts and caches live
# in-process. (CLI flags would override these, but the start command doesn't
# set threads or worker class.)
worker_class = "gthread"
threads = 8


def post_worker_init(worker):
    """Start the built-in scheduler inside the worker process (not the
    --preload master, whose threads don't survive the fork)."""
    try:
        import bot
        import scheduler
        if scheduler.start(bot.flask_app):
            worker.log.info("Built-in scheduler started")
    except Exception as e:                      # never block the worker from serving
        worker.log.error(f"Could not start built-in scheduler: {e}")
