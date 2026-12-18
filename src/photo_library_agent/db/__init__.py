"""SQLite persistence layer (LibraryDB) for M1.1."""

from photo_library_agent.db.schema import SCHEMA_VERSION, ensure_schema
from photo_library_agent.db.store import LibraryDB

__all__ = ["SCHEMA_VERSION", "LibraryDB", "ensure_schema"]
