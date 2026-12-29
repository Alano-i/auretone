"""Shared test setup."""

from __future__ import annotations

from http.server import HTTPServer

# The mock servers get a dozen connections at once; the default backlog of 5 resets some of them on a busy machine.
HTTPServer.request_queue_size = 128
