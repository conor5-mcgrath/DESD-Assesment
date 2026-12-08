"""PostgreSQL connection configuration for marketplace workers."""

from __future__ import annotations

import os

import psycopg


def connect() -> psycopg.Connection:
    """Open the configured orders database connection.

    The URL is provided by the local environment rather than embedded in the
    worker code. See README.md for the local Docker Compose setup.
    """
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("Set DATABASE_URL to connect the marketplace workers")
    return psycopg.connect(database_url)
