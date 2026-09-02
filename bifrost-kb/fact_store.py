"""
BIFROST QuadStore — deterministic SPOC fact store backed by SQLite.
"""
import sqlite3
import threading
from typing import Optional


class QuadStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    object TEXT NOT NULL,
                    context TEXT NOT NULL DEFAULT '',
                    priority INTEGER NOT NULL DEFAULT 1,
                    source TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    created_at REAL DEFAULT (unixepoch('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_subject ON facts(subject);
                CREATE INDEX IF NOT EXISTS idx_predicate ON facts(predicate);
                CREATE INDEX IF NOT EXISTS idx_sp ON facts(subject, predicate);
                CREATE INDEX IF NOT EXISTS idx_context ON facts(context);
            """)
            # BIFROST 2026-09-02: migrate a pre-existing db written before `project` existed.
            # Those rows keep project='' and are therefore NEVER returned by a scoped search,
            # which is deliberate -- see the note on search().
            #
            # The ALTER and its index MUST come after the executescript above, not inside it:
            # against a legacy table CREATE INDEX ... ON facts(project) refers to a column that
            # does not exist yet, and the whole script fails with "no such column: project".
            # CREATE TABLE IF NOT EXISTS is a no-op on that table, so the column only ever
            # arrives via this ALTER.
            cols = [r[1] for r in conn.execute("PRAGMA table_info(facts)")]
            if "project" not in cols:
                conn.execute("ALTER TABLE facts ADD COLUMN project TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_project ON facts(project)")

    def _connect(self):
        return sqlite3.connect(self.db_path, check_same_thread=False)

    def add(self, subject: str, predicate: str, object_: str,
            context: str = "", priority: int = 1, source: str = "",
            project: str = "") -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO facts (subject,predicate,object,context,priority,source,project) "
                "VALUES (?,?,?,?,?,?,?)",
                (subject.strip(), predicate.strip(), object_.strip(),
                 context.strip(), priority, source.strip(), project.strip())
            )
            return cur.lastrowid

    def add_batch(self, facts: list[dict], source: str = "", project: str = "") -> int:
        """Insert multiple facts in a single transaction. Returns count inserted."""
        with self._lock, self._connect() as conn:
            rows = [
                (f["subject"].strip(), f["predicate"].strip(), f["object"].strip(),
                 f.get("context", "").strip(), f.get("priority", 1),
                 source or f.get("source", ""),
                 (project or f.get("project", "")).strip())
                for f in facts
            ]
            conn.executemany(
                "INSERT INTO facts (subject,predicate,object,context,priority,source,project) "
                "VALUES (?,?,?,?,?,?,?)",
                rows,
            )
            return len(rows)

    def query(self, subject: Optional[str] = None, predicate: Optional[str] = None,
              context: Optional[str] = None, priority: Optional[int] = None,
              limit: int = 20, project: Optional[str] = None) -> list[dict]:
        clauses, params = [], []
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        if subject:
            clauses.append("LOWER(subject) LIKE LOWER(?)")
            params.append(f"%{subject}%")
        if predicate:
            clauses.append("LOWER(predicate) LIKE LOWER(?)")
            params.append(f"%{predicate}%")
        if context:
            clauses.append("LOWER(context) LIKE LOWER(?)")
            params.append(f"%{context}%")
        if priority is not None:
            clauses.append("priority = ?")
            params.append(priority)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT subject,predicate,object,context,priority,source,project FROM facts {where} ORDER BY priority ASC, id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {"subject": r[0], "predicate": r[1], "object": r[2],
             "context": r[3], "priority": r[4], "source": r[5], "project": r[6]}
            for r in rows
        ]

    def search(self, query_str: str, limit: int = 10,
               project: Optional[str] = None) -> list[dict]:
        """Search across subject, predicate, and context fields.

        BIFROST 2026-09-02 -- PROJECT SCOPING. Passing `project` restricts the search to facts
        recorded for that project, and it FAILS CLOSED: rows written before the project column
        existed carry project='' and therefore match nothing, so legacy facts of unknown
        provenance can never surface in a scoped retrieval. They remain visible through an
        unscoped search (project=None), which is the admin/inspection surface.

        This matters because pipeline.py's retrieve_context() treats project isolation as a
        hard rule -- it refuses to fall back across collections and logs loudly when a
        collection is missing. An unscoped fact tier sitting ABOVE that, at similarity 1.0,
        would have quietly reintroduced exactly the cross-project leak that path forbids.
        Observed before the fix: a query against demo-ogden-city returned P1 facts sourced
        from EHN-Insurance-Broker-RFP.pdf.
        """
        terms = query_str.lower().split()
        results = []
        seen = set()
        for term in terms[:5]:
            if len(term) < 2:
                continue
            rows = (self.query(subject=term, limit=limit, project=project)
                    + self.query(predicate=term, limit=limit, project=project)
                    + self.query(context=term, limit=limit, project=project))
            for r in rows:
                key = (r["subject"], r["predicate"], r["object"])
                if key not in seen:
                    seen.add(key)
                    results.append(r)
        return sorted(results, key=lambda x: x["priority"])[:limit]

    def delete_by_source(self, source: str, project: Optional[str] = None) -> int:
        """Delete facts for one source document.

        TRACK 8 (2026-09-02): `project` is not optional in practice -- it is only defaulted
        so the legacy unscoped call still parses. Called WITHOUT a project this deletes every
        fact whose source matches in EVERY project, so re-indexing report.pdf into project A
        silently wipes project B's report.pdf facts. Callers that know their project MUST
        pass it. project="" is meaningful (the legacy unscoped rows) and is NOT treated as
        absent -- hence the `is None` test rather than a falsy one.
        """
        with self._lock, self._connect() as conn:
            if project is None:
                cur = conn.execute("DELETE FROM facts WHERE source = ?", (source,))
            else:
                cur = conn.execute(
                    "DELETE FROM facts WHERE source = ? AND project = ?", (source, project)
                )
            return cur.rowcount

    def delete_by_project(self, project: str) -> int:
        """Delete every fact belonging to one project.

        TRACK 8 (2026-09-02): facts were written on ingest and never deleted on teardown, so
        DELETE /projects/{name} dropped the chroma collection and left the facts behind --
        orphaned, and worse, they would resurface if a project of the same name were ever
        recreated. Refuses an empty project: '' is the legacy unscoped bucket (278 rows on
        Hearth as of this date), and a cascade that swept it would delete unrelated history.
        """
        if not project:
            raise ValueError("delete_by_project requires a non-empty project name")
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM facts WHERE project = ?", (project,))
            return cur.rowcount

    def count(self, priority: Optional[int] = None) -> int:
        with self._connect() as conn:
            if priority is not None:
                return conn.execute(
                    "SELECT COUNT(*) FROM facts WHERE priority=?", (priority,)
                ).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]

    def stats(self) -> dict:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            p1 = conn.execute("SELECT COUNT(*) FROM facts WHERE priority=1").fetchone()[0]
            p2 = conn.execute("SELECT COUNT(*) FROM facts WHERE priority=2").fetchone()[0]
            sources = conn.execute(
                "SELECT DISTINCT source FROM facts ORDER BY source"
            ).fetchall()
            predicates = conn.execute(
                "SELECT predicate, COUNT(*) FROM facts GROUP BY predicate ORDER BY COUNT(*) DESC"
            ).fetchall()
        return {
            "total_facts": total,
            "p1_facts": p1,
            "p2_facts": p2,
            "sources": [s[0] for s in sources],
            "predicates": {p[0]: p[1] for p in predicates},
        }
