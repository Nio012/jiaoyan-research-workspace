from __future__ import annotations

from advisor.web.db import ResearchDatabase


class BaseRepository:
    def __init__(self, db: ResearchDatabase):
        self.db = db
