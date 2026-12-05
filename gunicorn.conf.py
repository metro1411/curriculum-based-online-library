"""Gunicorn settings, read automatically from the working directory.

Sized for Render's free plan (512 MB RAM, shared CPU): one worker process with
a few threads. Command-line flags (Render's start command) override these.
"""

import logging
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = int(os.environ.get("WEB_CONCURRENCY", "1"))
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", "4"))

# The first start publishes the bundled prospectus (about 1,500 modules) while
# the worker loads; on a remote database that takes longer than the 30-second
# default, so allow two minutes. Requests are capped by the same limit.
timeout = 120
# Let in-flight requests finish on deploys and restarts.
graceful_timeout = 30
# Longer than the host's load-balancer idle timeout, so reused connections are not cut.
keepalive = 75

# No preload: each worker opens its own database pool after it starts.
preload_app = False
# Heartbeat files in memory, not on the (slow) container disk.
worker_tmp_dir = "/dev/shm" if os.path.isdir("/dev/shm") else None

accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info")
access_log_format = '%(h)s "%(r)s" %(s)s %(b)s %(M)sms'


class _SkipHealthProbes(logging.Filter):
    """Render and the keep-alive job poll /health often; keep them out of the access log."""

    def filter(self, record):
        return '"GET /health' not in record.getMessage()


def post_worker_init(worker):
    logging.getLogger("gunicorn.access").addFilter(_SkipHealthProbes())
