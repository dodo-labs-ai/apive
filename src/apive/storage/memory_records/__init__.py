"""The Memory records that storage reads and writes.

The storage protocols and adapters name these types in their signatures, and
Memory tables and their storage code stay in the core until stage 2 of OSS
ADR 0062. They hold record types, their identities and the rules that check
them, and the audit writer that records Memory events through the database;
no Memory logic. The Memory module imports them, and nothing here imports
the Memory module.
"""
