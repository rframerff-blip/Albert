"""Connections. The screen drops to the mm_ui role; jobs use the owner."""
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from money_machine.config import DB_NAME

SECRETS = Path.home() / ".config" / "hippocampus" / "secrets.env"


def connect():
    """Owner connection. Used by jobs and by ensure. Commits what the caller commits."""
    return psycopg.connect(dbname=DB_NAME, row_factory=dict_row)


def ui_password():
    return os.environ.get("MM_UI_PASSWORD", "").strip()


def connect_ui():
    """The screen's connection: mm_ui, which cannot insert into predictions.

    A password login is used when MM_UI_PASSWORD is set and the server accepts
    it. Otherwise the owner connection drops its privileges with SET ROLE, which
    works over the local peer socket.
    """
    password = ui_password()
    if password:
        try:
            return psycopg.connect(dbname=DB_NAME, user="mm_ui", password=password,
                                   host="127.0.0.1", connect_timeout=3, row_factory=dict_row)
        except psycopg.Error:
            pass
    conn = connect()
    conn.execute("SET ROLE mm_ui")
    return conn
