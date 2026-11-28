"""Gunicorn settings. Logs use the same JSON dictConfig as Django."""

import os

from spending.logging import logging_config

bind = f"0.0.0.0:{os.environ.get('PORT', '8080')}"
workers = 2
threads = 4
timeout = 120
accesslog = None  # TraceMiddleware logs one line per request.
logconfig_dict = logging_config(os.environ.get("LOG_LEVEL", "INFO"), "json")
# The control socket defaults to a path under $HOME, which the non-root app user can't write.
control_socket_disable = True
