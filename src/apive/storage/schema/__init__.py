"""Versioned schema migrations each module owns (OSS ADR 0063).

``runner`` applies a module's migrations through an adapter's dialect,
``lock`` reads and writes its lock and sum files, ``retired`` checks its
declared removals, and ``sqlite`` is the dialect of the SQLite database.
``python -m apive.storage.schema`` regenerates the files of SQLite modules.
"""
