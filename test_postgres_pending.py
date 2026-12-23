"""The stores being sent and the dead letter in Postgres, shared by the workers
(MEMMACHINE_STATE=redis; DEV.md, "Stores in Postgres").

Each test makes two or three MemMachineHook objects, one per worker, on one real
Redis, one real Postgres and one fake platform (test_hook.FakeMemMachine), each
test in a schema of its own, dropped after.

Needs both:
  MEMMACHINE_TEST_REDIS_URL=redis://127.0.0.1:6390/0 \\
  MEMMACHINE_TEST_POSTGRES_URL=postgresql://hooktest:hooktest@127.0.0.1:6391/hooktest \\
  uv run pytest -q test_postgres_pending.py
(skipped without them). The hook reaches Postgres through LiteLLM's prisma_client;
these tests through asyncpg, or, with MEMMACHINE_TEST_PG_DRIVER=prisma, through
Prisma's own client in a venv where LiteLLM's Prisma client is generated (TESTS.md).
"""
import asyncio
import json
import logging
import os
import sys
import time
import types

import httpx
import pytest

# test_hook first: it sets the settings memmachine_hook needs to load.
from test_hook import (REDIS_URL, FakeMemMachine, answer, call, delete_redis_keys, drain, pair, prompt_msgs,
                       refused, req, run)

import memmachine_hook as h

PG_URL = os.environ.get("MEMMACHINE_TEST_POSTGRES_URL", "")
DRIVER = os.environ.get("MEMMACHINE_TEST_PG_DRIVER", "asyncpg")
if DRIVER == "prisma":
    import prisma  # noqa: F401  (LiteLLM's generated client takes seconds to import: once, here)

pytestmark = pytest.mark.skipif(not (REDIS_URL and PG_URL),
                                reason="MEMMACHINE_TEST_REDIS_URL or MEMMACHINE_TEST_POSTGRES_URL is not set")


class AsyncpgDB:
    """query_raw / execute_raw, as Prisma's client (and so LiteLLM's writer_db) has
    them, on one asyncpg connection per event loop."""

    def __init__(self, url):
        self.url = url
        self._conn = None
        self._loop = None

    async def _connection(self):
        import asyncpg
        loop = asyncio.get_running_loop()
        if self._conn is None or self._loop is not loop:
            self._conn, self._loop = await asyncpg.connect(self.url), loop
        return self._conn

    async def query_raw(self, sql, *args):
        return [dict(row) for row in await (await self._connection()).fetch(sql, *args)]

    async def execute_raw(self, sql, *args):
        status = await (await self._connection()).execute(sql, *args)
        last = status.rsplit(" ", 1)[-1]
        return int(last) if last.isdigit() else 0

    async def close(self):
        if self._conn is not None and self._loop is asyncio.get_running_loop():
            await self._conn.close()
        self._conn = None


class PrismaDB:
    """Prisma's own client, the one LiteLLM's PrismaClient wraps (its writer_db)."""

    def __init__(self, url):
        self.url = url
        self._db = None

    async def _client(self):
        # Connected before the hook's first call, as LiteLLM connects its client at
        # startup: the hook's TIMEOUT is for a query, not for starting Prisma.
        if self._db is None:
            from prisma import Prisma
            self._db = Prisma(datasource={"url": self.url})
            await asyncio.shield(self._db.connect())
        return self._db

    async def query_raw(self, sql, *args):
        return await (await self._client()).query_raw(sql, *args)

    async def execute_raw(self, sql, *args):
        return await (await self._client()).execute_raw(sql, *args)

    async def close(self):
        if self._db is not None:
            await self._db.disconnect()
        self._db = None

    def stop(self):
        """After the test's event loop closed: stop the query engine (a child process)."""
        engine = getattr(self._db, "_internal_engine", None)
        if engine is not None:
            engine.close()
        self._db = None


def make_db():
    return PrismaDB(PG_URL) if DRIVER == "prisma" else AsyncpgDB(PG_URL)


def drop_schema(schema):
    async def go():
        db = AsyncpgDB(PG_URL) if DRIVER != "prisma" else PrismaDB(PG_URL)
        try:
            await db.execute_raw(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await db.close()
    asyncio.run(go())


@pytest.fixture
def mm():
    return FakeMemMachine()


@pytest.fixture
def names():
    """This test's Redis prefix and Postgres schema."""
    tag = os.urandom(4).hex()
    yield f"hooktest-{tag}", f"hooktest_{tag}"
    delete_redis_keys(f"hooktest-{tag}")
    drop_schema(f"hooktest_{tag}")


@pytest.fixture
def workers(mm, names, tmp_path, monkeypatch):
    """Makes n workers inside the test's event loop; `transport` replaces the fake
    platform for all of them."""
    monkeypatch.setattr(h, "STORE_RETRY_DELAY", 0)
    prefix, schema = names
    dbs = []

    def make(n=2, transport=None, db=None):
        hooks = []
        for i in range(n):
            store = h.RedisTurnStore(REDIS_URL, prefix=prefix, timeout=2.0, cluster=False, heartbeat=0)
            conn = db or make_db()
            dbs.append(conn)
            rows = h.PostgresPending(db=conn, schema=schema, worker=lambda s=store: s.worker_id)
            hooks.append(h.MemMachineHook(transport=transport or httpx.MockTransport(mm), store=store,
                                          pending=rows, dead_letter=tmp_path / f"dead-{i}.jsonl",
                                          sweep_interval=0, model_limit=lambda model: (1_000_000, "gpt-4o")))
        return hooks
    yield make
    for conn in dbs:
        if isinstance(conn, PrismaDB):
            conn.stop()


class Gate:
    """The fake platform, holding every store until `opened` is set: a store in flight."""

    def __init__(self, mm):
        self.mm = mm
        self.opened = asyncio.Event()
        self.waiting = asyncio.Event()

    async def __call__(self, request):
        if request.url.path == "/v2/memories":
            self.waiting.set()
            await self.opened.wait()
        return await self.mm(request)


async def one_turn(hook, prompt="Q", cid="c1", pid="p1"):
    await call(hook, req(prompt_msgs(prompt), pid=pid, cid=cid))
    await answer(hook, "A", pid=pid, cid=cid)


class TestStoreRows:
    def test_a_stored_turn_leaves_no_row(self, workers, mm, tmp_path):
        async def go():
            (w1,) = workers(1)
            await one_turn(w1)
            await drain(w1)
            return await w1.pending_rows.counts()
        assert run(go()) == {}
        assert mm.stored_pairs() == [("Q", "A")]
        assert not list(tmp_path.iterdir())          # no pending file, no dead-letter file

    def test_a_store_being_sent_has_its_row_with_its_key(self, workers, mm):
        async def go():
            gate = Gate(mm)
            (w1,) = workers(1, transport=httpx.MockTransport(gate))
            await one_turn(w1)
            await gate.waiting.wait()
            during = await w1.pending_rows.counts()
            rows = await w1.pending_rows._run(
                "query_raw", f"SELECT idempotency_key AS key, owner FROM {w1.pending_rows.table}")
            gate.opened.set()
            await drain(w1)
            return during, rows, w1.store.worker_id, await w1.pending_rows.counts()
        during, rows, me, after = run(go())
        assert during == {"sending": 1} and after == {}
        assert rows == [{"key": mm.store_keys[0], "owner": me}]

    def test_spent_retries_make_it_dead_letter_in_postgres(self, workers, mm, tmp_path):
        mm.store_statuses = [429] * (h.STORE_RETRIES + 1)     # retried, without the backoff

        async def go():
            (w1,) = workers(1)
            await one_turn(w1)
            await drain(w1)
            return await w1.pending_rows.dead_letter()
        dead = run(go())
        assert [(reason, p.prompt, p.idempotency_key) for reason, p in dead] == \
            [("rate_limited", "Q", mm.store_keys[0])]
        assert not list(tmp_path.iterdir())

    def test_a_refusal_by_name_leaves_no_row(self, workers, mm):
        mm.store_statuses = [(403, refused("quota-exceeded"))]

        async def go():
            (w1,) = workers(1)
            await one_turn(w1)
            await drain(w1)
            return await w1.pending_rows.counts()
        assert run(go()) == {}


class TestLapsedStores:
    def test_a_gone_workers_store_is_resent_with_its_key_and_body(self, workers, mm, caplog):
        """The worker sending it was killed mid-send (its task cancelled, no
        heartbeat): another worker's sweep sends it again, the same key and body."""
        async def go():
            gate = Gate(mm)
            w1, w2 = workers(2, transport=httpx.MockTransport(gate))
            await one_turn(w1)
            await gate.waiting.wait()
            for task in list(w1.stores):
                task.cancel()                       # w1 is gone
            await asyncio.sleep(0)
            mm.stores.clear(), mm.store_keys.clear()
            gate.opened.set()
            first_key = (await w1.pending_rows._run(
                "query_raw", f"SELECT idempotency_key AS key FROM {w1.pending_rows.table}"))[0]["key"]
            w2.pending_rows.LAPSE_AFTER = 0
            await w2.sweep()
            await drain(w2)
            return first_key, await w2.pending_rows.counts()
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        key, after = run(go())
        assert mm.store_keys == [key] and mm.stored_pairs() == [("Q", "A")] and after == {}
        assert "category=resent_lapsed" in caplog.text

    def test_a_running_workers_store_is_left_to_it(self, workers, mm):
        async def go():
            gate = Gate(mm)
            w1, w2 = workers(2, transport=httpx.MockTransport(gate))
            await w1.store.heartbeat()
            await one_turn(w1)
            await gate.waiting.wait()
            w2.pending_rows.LAPSE_AFTER = 0
            await w2.sweep()
            resent = len(w2.stores)
            gate.opened.set()
            await drain(w1)
            return resent, await w1.pending_rows.counts()
        resent, after = run(go())
        assert resent == 0 and len(mm.store_keys) == 1 and after == {}

    def test_a_store_held_past_owner_max_is_taken_though_its_worker_runs(self, workers, mm, caplog):
        async def go():
            gate = Gate(mm)
            w1, w2 = workers(2, transport=httpx.MockTransport(gate))
            await w1.store.heartbeat()
            await one_turn(w1)
            await gate.waiting.wait()
            w2.pending_rows.LAPSE_AFTER = 0
            w2.pending_rows.OWNER_MAX = 0
            await w2.sweep()
            gate.opened.set()
            await drain(w1)
            await drain(w2)
            return await w1.pending_rows.counts()
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        assert run(go()) == {}
        assert len(set(mm.store_keys)) == 1 and len(mm.store_keys) == 2   # resent with its key
        assert "owner_running=True" in caplog.text

    def test_two_workers_sweeping_at_once_resend_it_once(self, workers, mm):
        async def go():
            gate = Gate(mm)
            w1, w2, w3 = workers(3, transport=httpx.MockTransport(gate))
            await one_turn(w1)
            await gate.waiting.wait()
            for task in list(w1.stores):
                task.cancel()
            await asyncio.sleep(0)
            mm.store_keys.clear()
            gate.opened.set()
            for w in (w2, w3):
                w.pending_rows.LAPSE_AFTER = 0
            await asyncio.gather(w2.sweep(), w3.sweep())
            await drain(w2)
            await drain(w3)
        run(go())
        assert len(mm.store_keys) == 1

    def test_a_slow_owner_whose_store_was_taken_writes_no_dead_letter(self, workers, mm, caplog):
        """w1 runs but lost its heartbeat (cut off from Redis, say); w2 takes the
        store over and stores it; w1's own send then fails for good: the row was
        w2's, so w1 writes no dead letter."""
        async def go():
            gate = Gate(mm)
            w1, = workers(1, transport=httpx.MockTransport(gate))
            w2, = workers(1)
            await one_turn(w1)
            await gate.waiting.wait()
            w2.pending_rows.LAPSE_AFTER = 0
            await w2.sweep()
            await drain(w2)                         # stored by w2: its row is gone
            mm.store_statuses = [422]               # w1's send: refused, not retried
            gate.opened.set()
            await drain(w1)
            return await w1.pending_rows.counts()
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        counts = run(go())
        assert counts == {}
        assert len(mm.stored) == 1 and len(set(mm.store_keys)) == 1
        assert "category=taken_over" in caplog.text

    def test_one_first_sent_over_a_day_ago_becomes_dead_letter_not_resent(self, workers, mm, monkeypatch):
        async def go():
            gate = Gate(mm)
            w1, w2 = workers(2, transport=httpx.MockTransport(gate))
            await one_turn(w1)
            await gate.waiting.wait()
            for task in list(w1.stores):
                task.cancel()
            await asyncio.sleep(0)
            monkeypatch.setattr(h, "IDEMPOTENCY_WINDOW", 0)
            w2.pending_rows.LAPSE_AFTER = 0
            await w2.sweep()
            return len(w2.stores), await w2.pending_rows.dead_letter()
        sent, dead = run(go())
        assert sent == 0 and [reason for reason, _ in dead] == ["past_idempotency_window"]


class TestPostgresFails:
    def test_no_postgres_the_store_goes_on_and_the_dead_letter_falls_back_to_the_file(self, workers, mm,
                                                                                       tmp_path, caplog):
        mm.store_statuses = [200, *[429] * (h.STORE_RETRIES + 1)]

        async def go():
            w1, = workers(1, db=AsyncpgDB("postgresql://hooktest:hooktest@127.0.0.1:1/none"))
            await one_turn(w1, "Q1", "c1", "p1")
            await drain(w1)
            await one_turn(w1, "Q2", "c2", "p2")
            await drain(w1)
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        run(go())
        assert mm.stored_pairs() == [("Q1", "A")]
        dead = [json.loads(line) for line in (tmp_path / "dead-0.jsonl").read_text().splitlines()]
        assert [(d["prompt"], d["reason"]) for d in dead] == [("Q2", "rate_limited")]
        pending = [r.getMessage() for r in caplog.records if "operation=pending" in r.getMessage()]
        assert ["category=unavailable" in m for m in pending][:1] == [True]
        assert sum("category=unavailable" in m for m in pending) == 1      # logged once

    def test_before_litellm_connects_its_database_there_is_none(self, mm, monkeypatch):
        monkeypatch.delitem(sys.modules, "litellm.proxy.proxy_server", raising=False)
        rows = h.PostgresPending()
        with pytest.raises(h.PendingUnavailable, match="no_database"):
            run(rows.counts())

    def test_it_uses_litellms_prisma_client_writer(self, names, monkeypatch):
        """The proxy's module-level prisma_client, looked up on each call, its writer."""
        db = make_db()
        proxy = types.ModuleType("litellm.proxy.proxy_server")
        proxy.prisma_client = types.SimpleNamespace(writer_db=db, db=None)
        monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", proxy)
        rows = h.PostgresPending(schema=names[1])

        async def go():
            try:
                return await rows.counts()
            finally:
                await db.close()
        assert run(go()) == {}


class TestSchema:
    def test_the_table_is_in_the_hooks_own_schema(self, names):
        schema = names[1]

        async def go():
            db = make_db()
            try:
                rows = [h.PostgresPending(db=make_db(), schema=schema) for _ in range(3)]
                await asyncio.gather(*(r.counts() for r in rows))       # three workers set up at once
                for r in rows:
                    await r._db.close()
                return await db.query_raw(
                    "SELECT table_schema AS s, table_name AS t FROM information_schema.tables "
                    "WHERE table_name = 'pending' AND table_schema IN ($1::text, 'public')", schema)
            finally:
                await db.close()
        assert run(go()) == [{"s": schema, "t": "pending"}]

    def test_the_hook_keeps_its_rows_in_postgres_with_the_redis_store(self, monkeypatch, tmp_path):
        monkeypatch.setattr(h, "STATE", "redis")
        store = h.RedisTurnStore(REDIS_URL, prefix="unused", cluster=False, heartbeat=0)
        hook = h.MemMachineHook(store=store, dead_letter=tmp_path / "dead.jsonl", sweep_interval=0)
        assert isinstance(hook.pending_rows, h.PostgresPending)
        assert hook.pending_rows.worker() == store.worker_id
        assert h.MemMachineHook(dead_letter=tmp_path / "d2.jsonl", sweep_interval=0,
                                store=h.LocalTurnStore()).pending_rows is None


class TestReplay:
    def test_replay_resends_the_dead_letter_and_keeps_what_fails(self, workers, mm):
        async def go():
            (w1,) = workers(1)
            rows = w1.pending_rows
            pairs = [pair(f"p{i}", f"Q{i}", f"A{i}") for i in range(4)]
            for i, p in enumerate(pairs):
                p.idempotency_key, p.first_sent = f"k{i}", time.time() - 60
            pairs[3].first_sent = time.time() - h.IDEMPOTENCY_WINDOW - 60     # past the window
            for p in pairs:
                await rows.dead(p, "upstream", unrecorded=True)
            mm.store_statuses = [200, 503, (403, refused("binding-not-held"))]
            result = await h.replay_postgres(rows, transport=httpx.MockTransport(mm))
            left = await rows.dead_letter()
            mm.store_statuses = []
            again = await h.replay_postgres(rows, transport=httpx.MockTransport(mm))
            return result, left, again, await rows.counts()
        result, left, again, after = run(go())
        assert result == (1, 1, 2)                    # stored, left, dropped (refused, past the window)
        assert [(p.prompt, p.idempotency_key) for _, p in left] == [("Q1", "k1")]
        assert again == (1, 0, 0) and after == {}
        assert mm.store_keys == ["k0", "k1", "k2", "k1"]

    @pytest.mark.skipif(DRIVER != "prisma", reason="the replay command connects through Prisma")
    def test_the_replay_command_connects_through_prisma(self, workers, mm, names, monkeypatch):
        async def go():
            (w1,) = workers(1)
            p = pair("p1", "Q1", "A1")
            p.idempotency_key, p.first_sent = "k1", time.time()
            await w1.pending_rows.dead(p, "upstream", unrecorded=True)
        run(go())
        monkeypatch.setenv("DATABASE_URL", PG_URL)
        monkeypatch.setattr(h, "PG_SCHEMA", names[1])
        replay = h.replay_postgres
        monkeypatch.setattr(h, "replay_postgres",
                            lambda rows: replay(rows, transport=httpx.MockTransport(mm)))
        assert run(h._replay_postgres_cli()) == (1, 0, 0)
        assert mm.store_keys == ["k1"]
