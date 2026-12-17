"""Ranking improvements regression tests (2026-10-27):
- generic preference demotion (only boost when relevance is real)
- task-query content overlap rerank
- relevance_norm exposed for the empty-result threshold
"""
import os, sqlite3, sys, tempfile, unittest
from unittest import mock

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER_DIR)
import server  # noqa: E402

SCHEMA = """
CREATE TABLE documents (
  id INTEGER PRIMARY KEY, uuid TEXT, type TEXT, content TEXT, key_facts TEXT,
  importance REAL, created_at REAL, last_access_at REAL, status TEXT,
  storage_tier TEXT, scope TEXT, workspace_id TEXT, session_id TEXT, domain TEXT,
  persona_id TEXT, library TEXT, has_sensitive INTEGER DEFAULT 0, access_count INTEGER DEFAULT 0
)"""


def make_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    now = 1000000.0
    rows = [
        # 1: high-relevance preference
        dict(id=1, type="preference", content="用户偏好中文回复", key_facts="", importance=0.9,
             created_at=now, last_access_at=now, status="active", storage_tier="active",
             scope="global", workspace_id=None, session_id=None, domain=None, persona_id=None, library=None),
        # 2: low-relevance generic preference (deep in the rank list)
        dict(id=2, type="preference", content="用户喜欢简洁", key_facts="", importance=0.9,
             created_at=now, last_access_at=now, status="active", storage_tier="active",
             scope="global", workspace_id=None, session_id=None, domain=None, persona_id=None, library=None),
        # 3: ordinary doc matching a task query
        dict(id=3, type="fact", content="重启前必须检查 running=0 并备份", key_facts="", importance=0.5,
             created_at=now, last_access_at=now, status="active", storage_tier="active",
             scope="global", workspace_id=None, session_id=None, domain=None, persona_id=None, library=None),
    ]
    for r in rows:
        conn.execute(
            "INSERT INTO documents (id,type,content,key_facts,importance,created_at,last_access_at,status,"
            "storage_tier,scope,workspace_id,session_id,domain,persona_id,library) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["id"], r["type"], r["content"], r["key_facts"], r["importance"], r["created_at"],
             r["last_access_at"], r["status"], r["storage_tier"], r["scope"], r["workspace_id"],
             r["session_id"], r["domain"], r["persona_id"], r["library"]),
        )
    conn.commit()
    return conn


class RankingImprovementsTest(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

        class _FakeConn:
            def __init__(self, c):
                self._c = c
            def execute(self, *a, **kw):
                return self._c.execute(*a, **kw)
            def close(self):
                pass

        _fc = _FakeConn(self.conn)

        def fake_get_conn():
            return _fc

        self.patches = [
            mock.patch.object(server, "get_conn", fake_get_conn),
            mock.patch.object(server, "cfg_float", lambda key, default: float(default)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.conn.close()

    def _fused(self):
        # doc 1 top, doc 2 rank 8 (norm tiny), doc 3 rank 5
        return [(1, 1.0 / 61), (3, 1.0 / 65), (2, 1.0 / 69)]

    def test_generic_preference_demoted_when_relevance_low(self):
        out = {r["id"]: r for r in server.apply_weighting(self._fused(), now=1000000.0)}
        pref_boost_high = 0.35 * 0.9
        self.assertGreater(out[1]["final_score"], out[2]["final_score"] + pref_boost_high * 0.1)

    def test_task_query_bonus(self):
        base = {r["id"]: r for r in server.apply_weighting(self._fused(), now=1000000.0, query="")}
        with_q = {r["id"]: r for r in server.apply_weighting(self._fused(), now=1000000.0, query="重启前检查流程")}
        self.assertGreater(with_q[3]["final_score"], base[3]["final_score"])

    def test_relevance_norm_exposed(self):
        out = server.apply_weighting(self._fused(), now=1000000.0)
        self.assertTrue(all("relevance_norm" in r for r in out))
        self.assertAlmostEqual(out[0]["relevance_norm"], 1.0, places=3)


if __name__ == "__main__":
    unittest.main()


class DedupeExactContentTest(unittest.TestCase):
    def test_duplicate_returns_existing_without_embedding(self):
        import server as srv

        class _Row(dict):
            def __getitem__(self, k):
                return dict.__getitem__(self, k)

        class _Cur:
            def fetchone(self):
                return _Row(id=99, uuid="u-99")

        class _Conn:
            def __init__(self):
                self.upd = []
            def execute(self, sql, params=()):
                if "SELECT id, uuid FROM documents" in sql:
                    return _Cur()
                self.upd.append((sql, params))
                return _Cur()
            def commit(self):
                pass
            def close(self):
                pass

        conn = _Conn()
        with mock.patch.object(srv, "get_conn", lambda: conn), \
             mock.patch.object(srv, "cfg_bool", lambda key, default: True if key == "fusion_strategy.dedupe_exact_content" else bool(default)), \
             mock.patch.object(srv, "embed_texts", side_effect=AssertionError("must not embed on duplicate")):
            res = srv.add_memory({"content": "项目代号 ALPHA-7731", "type": "fact", "scope": "session",
                                  "session_id": "s-1", "importance": 0.5})
        self.assertEqual(res.get("id"), 99)
        self.assertTrue(res.get("duplicate"))
        self.assertTrue(any("UPDATE documents SET importance" in u[0] for u in conn.upd))
