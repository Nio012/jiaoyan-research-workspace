from __future__ import annotations

from advisor.repositories.base import BaseRepository


class SchemaRepository(BaseRepository):
    def tables(self) -> list[str]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        return [str(row["name"]) for row in rows]

    def indexes(self) -> list[str]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        return [str(row["name"]) for row in rows]

    def applied_migrations(self) -> list[dict]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT version,name,applied_at FROM schema_migrations ORDER BY version").fetchall()
        return [dict(row) for row in rows]
