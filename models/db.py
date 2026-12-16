From 8bb35285aab8dc2476a068490f64abb7a5335092 Mon Sep 17 00:00:00 2001
From: MRAhmed <mrashiid.net@gmail.com>
Date: Wed, 16 Dec 2026 17:52:26 +0000
Subject: [PATCH] Fix 'connection pool exhausted': release leaked DB
 connections at end of every request, replace stale pooled connections, wait
 briefly for a free slot

---
 app.py       |  3 +-
 models/db.py | 81 ++++++++++++++++++++++++++++++++++++++++++++++------
 2 files changed, 74 insertions(+), 10 deletions(-)

diff --git a/app.py b/app.py
index 4a1d608..ea5a34d 100644
--- a/app.py
+++ b/app.py
@@ -50,7 +50,8 @@ def handle_exception(e):
     traceback.print_exc()
     return jsonify({'error': str(e)}), 500
 
-from models.db import init_db
+from models.db import init_db, release_request_conns
+app.teardown_request(release_request_conns)
 try:
     init_db()
 except Exception as e:
diff --git a/models/db.py b/models/db.py
index 7599ae0..7d4e6e5 100644
--- a/models/db.py
+++ b/models/db.py
@@ -7,8 +7,15 @@ from dotenv import load_dotenv
 load_dotenv()
 
 # ThreadedConnectionPool: safe across gunicorn gthread workers.
-# min=2 keeps warm connections ready; max=20 stays under Railway's PG limit.
+# min=2 keeps warm connections ready; max=20 per worker process stays well under
+# Railway's PG limit (4 workers x 20 = 80 of 500).
+import time
+from flask import has_request_context, g
+
 _pool = None
+POOL_WAIT_SECONDS = float(os.environ.get('DB_POOL_WAIT_SECONDS', '5'))
+IDLE_PING_SECONDS = 30   # re-check a pooled connection that has sat idle this long
+_last_used = {}          # id(raw connection) -> monotonic time it was last returned
 
 def _get_pool():
     global _pool
@@ -17,25 +24,36 @@ def _get_pool():
             minconn=2,
             maxconn=20,
             dsn=os.environ['DATABASE_URL'],
-            cursor_factory=psycopg2.extras.RealDictCursor
+            cursor_factory=psycopg2.extras.RealDictCursor,
+            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
         )
     return _pool
 
 class _PooledConn:
-    """Wraps a psycopg2 connection; close() returns it to the pool."""
-    __slots__ = ('_pool', '_conn')
+    """Wraps a psycopg2 connection; close() returns it to the pool (idempotent)."""
+    __slots__ = ('_pool', '_conn', '_released')
     def __init__(self, pool, conn):
         object.__setattr__(self, '_pool', pool)
         object.__setattr__(self, '_conn', conn)
+        object.__setattr__(self, '_released', False)
     def close(self):
+        # Idempotent: once returned, the raw connection may already be lent to
+        # another request, so a second close() must never touch it again.
+        if object.__getattribute__(self, '_released'):
+            return
+        object.__setattr__(self, '_released', True)
         pool = object.__getattribute__(self, '_pool')
         conn = object.__getattribute__(self, '_conn')
         try:
             if not conn.closed:
                 conn.rollback()
-            pool.putconn(conn)
+            _last_used[id(conn)] = time.monotonic()
+            pool.putconn(conn)   # a closed/broken connection is dropped by the pool
         except Exception:
-            pass
+            try:
+                pool.putconn(conn, close=True)
+            except Exception:
+                pass
     def __getattr__(self, name):
         return getattr(object.__getattribute__(self, '_conn'), name)
     def __setattr__(self, name, value):
@@ -45,15 +63,60 @@ class _PooledConn:
     def __exit__(self, *args):
         self.close()
 
+def _checkout(pool):
+    """pool.getconn() that waits briefly for a free slot instead of failing at once."""
+    deadline = time.monotonic() + POOL_WAIT_SECONDS
+    while True:
+        try:
+            return pool.getconn()
+        except psycopg2.pool.PoolError:
+            if time.monotonic() >= deadline:
+                raise
+            time.sleep(0.05)
+
 def get_conn():
-    """Get a pooled connection. close() returns it to the pool automatically."""
+    """Get a pooled connection. close() returns it to the pool automatically.
+
+    Inside a Flask request, every connection handed out is also released by
+    release_request_conns() when the request ends, so a code path that forgets
+    conn.close() (early return, exception) can no longer leak pool slots."""
     pool = _get_pool()
-    return _PooledConn(pool, pool.getconn())
+    for _ in range(3):
+        raw = _checkout(pool)
+        # Replace connections that died while idle (Postgres restart, credential
+        # rotation, network drop) instead of handing them to a request.
+        stale = raw.closed
+        if not stale and time.monotonic() - _last_used.get(id(raw), 0) > IDLE_PING_SECONDS:
+            try:
+                c = raw.cursor(); c.execute('SELECT 1'); c.close(); raw.rollback()
+            except Exception:
+                stale = True
+        if not stale:
+            break
+        try:
+            pool.putconn(raw, close=True)
+        except Exception:
+            pass
+    wrapper = _PooledConn(pool, raw)
+    if has_request_context():
+        if not hasattr(g, '_db_conns'):
+            g._db_conns = []
+        g._db_conns.append(wrapper)
+    return wrapper
+
+def release_request_conns(exc=None):
+    """Flask teardown hook: return any connection this request failed to close."""
+    for w in getattr(g, '_db_conns', []):
+        w.close()
+    g._db_conns = []
 
 def put_conn(conn):
     """Return a connection to the pool."""
     try:
-        _get_pool().putconn(conn)
+        if isinstance(conn, _PooledConn):
+            conn.close()
+        else:
+            _get_pool().putconn(conn)
     except Exception:
         pass
 
-- 
2.34.1
