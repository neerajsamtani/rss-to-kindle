"""Gunicorn settings for the container image."""

import os

# Tailscale Serve mode binds to loopback so only the in-container proxy can reach the app.
bind = os.environ.get("WEB_BIND", "0.0.0.0:8000")
# One worker keeps the in-process job queue to a single serial worker.
workers = 1
worker_class = "sync"
timeout = 210
graceful_timeout = 210
errorlog = "-"
