"""Several LiteLLM workers sharing the hook's state in Redis (MEMMACHINE_STATE=redis;
DEV.md, "Where a turn is kept").

Each test makes two or three MemMachineHook objects, one per worker, on one real
Redis and one fake platform (test_hook.FakeMemMachine). A request's pre-call and
its success callback run on the same worker, as in LiteLLM; the requests of one
turn land on different workers, as behind a load balancer.

Needs a Redis: MEMMACHINE_TEST_REDIS_URL=redis://127.0.0.1:6390/0 uv run pytest -q test_redis_state.py
(skipped without it). Each test uses keys of its own, deleted after.
"""
import asyncio
import logging
import os

import httpx
import pytest

# test_hook first: it sets the settings memmachine_hook needs to load.
from test_hook import (AGENT_CALL, REDIS_URL, TOOL_CALL, FakeMemMachine, agent_step, answer, call,
                       delete_redis_keys, drain, memory_blocks, notification_msg, ok, prompt_msgs, req, run,
                       tool_step)

import memmachine_hook as h

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="MEMMACHINE_TEST_REDIS_URL is not set")


@pytest.fixture
def mm():
    return FakeMemMachine()


@pytest.fixture
def prefix():
    name = f"hooktest-{os.urandom(4).hex()}"
    yield name
    delete_redis_keys(name)


@pytest.fixture
def workers(mm, prefix, tmp_path, monkeypatch):
    """Makes n workers (inside the test's event loop: a Redis client belongs to one)."""
    monkeypatch.setattr(h, "STORE_RETRY_DELAY", 0)

    def make(n=2, **store_options):
        hooks = []
        for i in range(n):
            store = h.RedisTurnStore(REDIS_URL, prefix=prefix, timeout=store_options.get("timeout", 2.0),
                                     cluster=False, heartbeat=0)
            hooks.append(h.MemMachineHook(transport=httpx.MockTransport(mm), store=store,
                                          dead_letter=tmp_path / f"dead-{i}.jsonl", sweep_interval=0,
                                          model_limit=lambda model: (1_000_000, "gpt-4o")))
        return hooks
    return make


def block_of(messages):
    found = memory_blocks(messages)
    return messages[found[0]]["content"] if found else None


class TestOneTurnAcrossWorkers:
    def test_a_tool_turn_is_searched_once_stored_once_with_one_block(self, workers, mm):
        """Today's hook, one state per worker, loses this turn: the tool step on the
        second worker finds no open turn (no_open_turn)."""
        async def go():
            w1, w2, w3 = workers(3)
            first = req(prompt_msgs("Fix the test"), cid="c1")
            await call(w1, first)
            await answer(w1, "Let me run it.", tool_calls=TOOL_CALL, cid="c1")
            second = req(tool_step(prompt_msgs("Fix the test")), cid="c2")
            await call(w2, second)
            await answer(w2, "Let me look again.", tool_calls=TOOL_CALL, cid="c2")
            third = req(tool_step(tool_step(prompt_msgs("Fix the test"))), cid="c3")
            await call(w3, third)
            await answer(w3, "Fixed.", cid="c3")
            for w in (w1, w2, w3):
                await drain(w)
            return [block_of(r["messages"]) for r in (first, second, third)]
        blocks = run(go())
        assert blocks[0] and blocks == [blocks[0]] * 3            # the same block, byte for byte
        assert len(mm.searches) == 1 and mm.stored_pairs() == [("Fix the test", "Fixed.")]

    def test_a_request_on_another_worker_waits_for_the_search(self, workers, mm):
        mm.search_delay = 0.3

        async def go():
            w1, w2 = workers()
            first = req(prompt_msgs("Q"), cid="c1")
            retry = req(prompt_msgs("Q"), cid="c2")      # the client retries; it lands elsewhere
            await asyncio.gather(call(w1, first), call(w2, retry))
            return block_of(first["messages"]), block_of(retry["messages"])
        one, two = run(go())
        assert one and one == two and len(mm.searches) == 1

    def test_a_search_past_its_lease_counts_as_failed_for_the_turn(self, workers, mm, caplog):
        """The worker running the search is stuck (or gone): the others go on without
        memory, and the turn is not stored, as its search was not served (#1561)."""
        mm.search_delay = 1.0

        async def go():
            w1, w2 = workers()
            w2.search_lease = 0.2
            first = req(prompt_msgs("Q"), cid="c1")
            opening = asyncio.ensure_future(call(w1, first))
            await asyncio.sleep(0.05)
            second = req(prompt_msgs("Q"), cid="c2")
            await call(w2, second)
            await opening                                 # the late result is not taken in
            await answer(w2, "A", cid="c2")
            await drain(w1)
            await drain(w2)
            return block_of(second["messages"])
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        assert run(go()) is None
        assert "category=lease_lapsed" in caplog.text
        assert len(mm.searches) == 1 and mm.stored_pairs() == []

    def test_only_one_worker_stores_a_turn(self, workers, mm):
        """Two replies that each end the turn, on two workers at once (a client that
        sent its last request twice): one store."""
        async def go():
            w1, w2 = workers()
            await call(w1, req(prompt_msgs("Q"), cid="c1"))
            await call(w2, req(prompt_msgs("Q"), cid="c2"))
            await asyncio.gather(answer(w1, "A1", cid="c1"), answer(w2, "A2", cid="c2"))
            await drain(w1)
            await drain(w2)
        run(go())
        assert len(mm.stored_pairs()) == 1 and len(mm.searches) == 1


class TestBackgroundAgentAcrossWorkers:
    PROMPT = "Explore calc.py in the background"

    def test_the_report_on_another_worker_joins_its_turn(self, workers, mm):
        async def go():
            w1, w2 = workers()
            await call(w1, req(prompt_msgs(self.PROMPT), cid="c1"))
            await answer(w1, "", tool_calls=AGENT_CALL, cid="c1")
            await call(w2, req(agent_step(prompt_msgs(self.PROMPT)), cid="c2"))
            await answer(w2, "The agent is running.", cid="c2")
            await drain(w2)
            held = mm.stored_pairs()
            report = req([*agent_step(prompt_msgs(self.PROMPT)),
                          {"role": "assistant", "content": "The agent is running."}, notification_msg("t2")],
                         pid="p1-r", cid="c3")
            await call(w1, report)
            await answer(w1, "The agent found add and sub.", pid="p1-r", cid="c3")
            await drain(w1)
            return held, report["messages"]
        held, messages = run(go())
        assert held == [] and memory_blocks(messages) == [0]
        assert len(mm.searches) == 1
        assert mm.stored_pairs() == [(self.PROMPT, "The agent found add and sub.")]


class TestSharedBackoff:
    def test_one_workers_failure_backs_off_every_worker(self, workers, mm):
        mm.search_status = 503

        async def go():
            w1, w2 = workers()
            await call(w1, req(prompt_msgs("Q1"), pid="p1", cid="c1"))
            mm.search_status = 200
            second = req(prompt_msgs("Q2"), pid="p2", cid="c2")
            await call(w2, second)                        # backed off: no call, no memory
            return block_of(second["messages"]), await w2.backoff.state()
        block, (left, probe) = run(go())
        assert block is None and len(mm.searches) == 1
        assert 0 < left <= h.BACKOFF_BASE and probe is False

    def test_one_probe_for_the_whole_cluster(self, workers, mm, prefix):
        async def go():
            w1, w2, w3 = workers(3)
            r = w1.store.redis
            await r.hset(f"{prefix}:backoff", mapping={"f": 1, "u": 0})   # a backoff that has just expired
            gates = [await w.backoff.may_call(f"t{i}") for i, w in enumerate((w1, w2, w3))]
            _, probe = await w1.backoff.state()
            await w2.backoff.called("t1", None) if gates[1] else await w1.backoff.called("t0", None)
            return gates, probe, await w3.backoff.state()
        gates, probe, after = run(go())
        assert sorted(gates) == [False, False, True] and probe is True
        assert after == (0.0, False)                      # the probe found the platform well: over


class TestWorkersComeAndGo:
    def test_a_gone_workers_request_keeps_no_turn_open(self, workers, mm, monkeypatch):
        """Its worker stopped sending heartbeats (killed, say): the sweep forgets the
        turn once idle, though the request never reported; its reply, if it comes
        after all, changes nothing."""
        monkeypatch.setattr(h, "SESSION_IDLE", 0.2)
        monkeypatch.setattr(h, "REQUEST_MAX", 100)

        async def go():
            w1, w2 = workers()
            await call(w1, req(prompt_msgs("Q"), cid="c1"))      # w1 sends no heartbeat
            await asyncio.sleep(0.3)
            await w2.sweep()
            gone = await w2.store.count()
            await answer(w1, "A", cid="c1")
            await drain(w1)
            return gone
        assert run(go()) == 0
        assert mm.stored_pairs() == []

    def test_a_running_workers_request_keeps_its_turn(self, workers, mm, monkeypatch):
        monkeypatch.setattr(h, "SESSION_IDLE", 0.2)
        monkeypatch.setattr(h, "REQUEST_MAX", 100)

        async def go():
            w1, w2 = workers()
            await w1.store.heartbeat()
            await call(w1, req(prompt_msgs("Q"), cid="c1"))
            await asyncio.sleep(0.3)
            await w2.sweep()
            kept = await w2.store.count()
            await answer(w1, "A", cid="c1")
            await drain(w1)
            return kept
        assert run(go()) == 1
        assert mm.stored_pairs() == [("Q", "A")]


class TestRedisFails:
    def test_no_redis_means_no_memory_and_the_request_goes_on(self, mm, tmp_path, caplog):
        async def go():
            store = h.RedisTurnStore("redis://127.0.0.1:1/0", prefix="unreachable", timeout=0.2,
                                     cluster=False, heartbeat=0)
            hook = h.MemMachineHook(transport=httpx.MockTransport(mm), store=store,
                                    dead_letter=tmp_path / "dead.jsonl", sweep_interval=0,
                                    model_limit=lambda model: (1_000_000, "gpt-4o"))
            datas = [req(prompt_msgs(f"Q{i}"), pid=f"p{i}", cid=f"c{i}") for i in range(5)]
            before = [list(d["messages"]) for d in datas]
            for d in datas:
                assert await call(hook, d) is d
            for i in range(5):
                await answer(hook, f"A{i}", pid=f"p{i}", cid=f"c{i}")
            return before == [d["messages"] for d in datas]
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        assert run(go()) is True
        assert mm.searches == [] and mm.stored == []
        errors = [r.getMessage() for r in caplog.records if "operation=state" in r.getMessage()]
        # The outage is logged once, then the pause; not once per request.
        assert [("category=unavailable" in e, "category=paused" in e) for e in errors] == \
            [(True, False), (False, True)]
        assert "category=bug" not in caplog.text


class TestOneSweepAndTheLimits:
    def test_one_worker_sweeps_each_round(self, workers, monkeypatch):
        async def go():
            ws = workers(3)
            looked = []
            for i, w in enumerate(ws):
                original = w.store.idle_candidates

                async def counted(before, _i=i, _original=original):
                    looked.append(_i)
                    return await _original(before)
                w.store.idle_candidates = counted
                w.sweep_interval = 0.3                  # the lock lives 0.27 s
            await asyncio.gather(*(w.sweep() for w in ws))
            first = list(looked)
            await asyncio.sleep(0.35)                   # the lock lapsed: whoever comes first sweeps
            await ws[2].sweep()
            return first, looked[len(first):]
        first, then = run(go())
        assert len(first) == 1 and then == [2]

    def test_a_persons_limit_counts_their_turns_on_every_worker(self, workers, monkeypatch, caplog):
        monkeypatch.setattr(h, "MAX_SESSIONS_PER_PERSON", 2)

        async def go():
            w1, w2, w3 = workers(3)
            await call(w1, req(prompt_msgs("Q1"), sid="s1", cid="c1"))
            await call(w2, req(prompt_msgs("Q2"), sid="s2", cid="c2"))
            await call(w3, req(prompt_msgs("Q3"), sid="s3", cid="c3"))
            turns = await w1.store.load_many([r[0] for r in await w1.store.usage()])
            return sorted(t.session_id for t in turns), await w1.store.person_usage("alice@corp.com")
        caplog.set_level(logging.WARNING, logger="memmachine_hook.errors")
        sessions, usage = run(go())
        assert sessions == ["s2", "s3"] and len(usage) == 2     # the dropped turn's size is gone too
        assert "limit='person'" in caplog.text

    def test_the_sweep_keeps_a_keys_limit_and_the_total_across_workers(self, workers, monkeypatch, prefix):
        monkeypatch.setattr(h, "MAX_SESSIONS_PER_KEY", 2)

        async def go():
            w1, w2 = workers()
            for i, w in enumerate((w1, w2, w1)):
                await call(w, req(prompt_msgs(f"Q{i}"), sid=f"s{i}", cid=f"c{i}"))
            await call(w2, req(prompt_msgs("B"), sid="b", cid="cb"), user="bob")
            rows = await w1.store.usage()
            await w2.sweep()
            after = await w1.store.load_many([r[0] for r in await w1.store.usage()])
            meta = await w1.store.redis.hlen(f"{prefix}:meta")
            return rows, sorted((t.user, t.session_id) for t in after), meta
        rows, after, meta = run(go())
        assert all(size > 1024 and key and person for _, size, key, person in rows)
        assert after == [("alice@corp.com", "s1"), ("alice@corp.com", "s2"), ("bob@corp.com", "b")]
        assert meta == 3


class TestTheReviewFixesOnASharedStore:
    """What the single-worker tests (test_hook.py) check of call ids, retries and
    agents' reports, on the shared store."""

    def test_a_turn_is_found_by_its_agents_own_id_on_another_worker(self, workers):
        async def go():
            w1, w2 = workers(2)
            turn = w1.new_turn(h.Identity("k", "alice@corp.com", False), "claude-code", "s1", "p1", "Q", 0.0)
            assert await w1.store.create(turn, ("cc", "k", "p1"))
            turn.launches["toolu_1"], turn.agents["agent-9"] = False, "toolu_1"
            assert await w1.store.save(turn)
            mine = await w2.store.by_launch("alice@corp.com", {"agent-9"})
            other = await w2.store.by_launch("bob@corp.com", {"agent-9"})
            return mine.id == turn.id and mine.agents == {"agent-9": "toolu_1"}, other
        assert run(go()) == (True, None)

    def test_a_retry_that_succeeds_after_a_failed_attempt_is_stored(self, workers, mm):
        async def go():
            w1, _ = workers(2)
            data = req(prompt_msgs("Q"), cid="c1")
            await call(w1, data)
            await w1.async_log_failure_event(ok("", cid="c1")[0], None, None, None)
            running = len((await w1.store.load(w1.calls["c1"])).calls)
            await answer(w1, "A", cid="c1")
            await drain(w1)
            return running
        assert run(go()) == 0           # the failed attempt is off the turn
        assert mm.stored_pairs() == [("Q", "A")]

    def test_two_people_under_one_call_id_on_one_worker_store_neither(self, workers, mm):
        async def go():
            w1, _ = workers(2)
            await call(w1, req(prompt_msgs("alice asks"), pid="p1", cid="X"), user="alice")
            await call(w1, req(prompt_msgs("bob asks"), pid="p2", cid="X"), user="bob")
            await answer(w1, "for bob", pid="p2", user="bob", cid="X")
            await answer(w1, "for alice", pid="p1", user="alice", cid="X")
            await drain(w1)
        run(go())
        assert mm.stores == []

    def test_the_same_call_id_on_two_workers_stays_each_persons_own(self, workers, mm):
        """A worker knows only its own requests' call ids; the turn records its calls,
        so a reply on another worker under the same id is applied to its own turn."""
        async def go():
            w1, w2 = workers(2)
            await call(w1, req(prompt_msgs("alice asks"), pid="p1", cid="X"), user="alice")
            await call(w2, req(prompt_msgs("bob asks"), pid="p2", cid="X"), user="bob")
            await answer(w2, "for bob", pid="p2", user="bob", cid="X")
            await answer(w1, "for alice", pid="p1", user="alice", cid="X")
            await drain(w1), await drain(w2)
        run(go())
        assert sorted(zip(mm.store_users, mm.stored_pairs())) == [
            ("alice@corp.com", ("alice asks", "for alice")), ("bob@corp.com", ("bob asks", "for bob"))]
