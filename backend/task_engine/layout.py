"""Durable, optimistic shared canvas saves, separate from executable graphs."""
from dependency_layout import CONFLICT_MESSAGE, LayoutConflict, empty, preserve_views, validate


class Layout:
    def __init__(self, store):
        self.store = store

    def read(self):
        with self.store.connect() as conn:
            row = conn.execute("SELECT layout,revision,updated_by FROM kumo_task_engine.dependency_layout WHERE key='dependencies'").fetchone()
        return dict(ok=True, **row) if row else empty()

    def save(self, body, actor):
        from psycopg.types.json import Jsonb
        revision, layout = validate(body)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT revision,layout FROM kumo_task_engine.dependency_layout WHERE key='dependencies' FOR UPDATE").fetchone()
            if (row['revision'] if row else 0) != revision:
                raise LayoutConflict(CONFLICT_MESSAGE)
            if row:
                preserve_views(row['layout'], layout)
            conn.execute('''INSERT INTO kumo_task_engine.dependency_layout(key,layout,revision,updated_by)
                VALUES('dependencies',%s,%s,%s) ON CONFLICT(key) DO UPDATE SET
                layout=excluded.layout,revision=excluded.revision,updated_by=excluded.updated_by,updated_at=clock_timestamp()''',
                (Jsonb(layout), revision + 1, actor))
        return dict(ok=True, revision=revision + 1, layout=layout, updated_by=actor)
