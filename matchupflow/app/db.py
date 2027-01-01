"""Lakebase (Postgres) access for the app.

In a Databricks App with a Lakebase resource attached, the platform sets PGHOST,
PGPORT, PGDATABASE, PGUSER and PGSSLMODE. The password is a short-lived OAuth token
for the app's service principal, so each new connection asks for a fresh one.

For local development, set MATCHUPFLOW_DSN to a plain Postgres connection string.
"""

from __future__ import annotations

import os

import pandas as pd
import psycopg
import streamlit as st
from psycopg_pool import ConnectionPool

ENDPOINT_NAME = os.environ.get(
    "LAKEBASE_ENDPOINT", "projects/matchupflow/branches/production/endpoints/primary"
)


class LakebaseConnection(psycopg.Connection):
    """psycopg connection that fetches a fresh Lakebase OAuth token on connect."""

    @classmethod
    def connect(cls, conninfo: str = "", **kwargs):
        w = _workspace_client()
        kwargs["password"] = w.postgres.generate_database_credential(endpoint=ENDPOINT_NAME).token
        return super().connect(conninfo, **kwargs)


@st.cache_resource
def _workspace_client():
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient()


@st.cache_resource
def _pool() -> ConnectionPool:
    dsn = os.environ.get("MATCHUPFLOW_DSN")
    if dsn:
        return ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    # Tokens last an hour; recycle connections well before that.
    return ConnectionPool(
        "",  # host, port, db, user and sslmode come from the PG* environment variables
        connection_class=LakebaseConnection,
        min_size=1,
        max_size=4,
        max_lifetime=45 * 60,
        open=True,
    )


def query(sql: str, params: tuple | None = None) -> pd.DataFrame:
    with _pool().connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [d.name for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)
