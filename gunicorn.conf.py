# Loaded automatically by gunicorn from the working directory (in addition to
# the CLI flags in render.yaml / Procfile).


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
