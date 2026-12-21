"""Centralized branding constants and hardened SQLite connection helper for LyDeck."""
import os
import sqlite3

APP_NAME = os.getenv("APP_NAME", "LyDeck")
APP_SLUG = os.getenv("APP_SLUG", "lydeck")
LEGACY_SLUGS = ("docker-manger",)


def is_panel_project(project):
    name = str(project or "").strip().lower()
    prefixes = (f"{APP_SLUG}-", *(f"{s}-" for s in LEGACY_SLUGS))
    exact = {APP_SLUG, *LEGACY_SLUGS}
    return name in exact or name.startswith(prefixes)


def connect_db(path, timeout=5.0, factory=None):
    kwargs = {"timeout": timeout}
    if factory is not None:
        kwargs["factory"] = factory
    conn = sqlite3.connect(path, **kwargs)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError:
        pass
    return conn
