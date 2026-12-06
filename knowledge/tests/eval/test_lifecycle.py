import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from vigil_kb.eval.common import EvaluationError
from vigil_kb.eval.lifecycle_suite import lifecycle, verify_cutover, verify_trace
from vigil_kb.eval.observation import ObservedCandidates, SearchProbe
from vigil_kb.models import EmbeddingSet, EmbeddingSpec


@pytest.mark.parametrize(("actual_set", "actual_dim"), [("new", 3), ("old", 3)])
def test_candidate_observer_cannot_replace_actual_set_or_dimensions(actual_set, actual_dim):
    async def exercise():
        class Cursor:
            async def fetchall(self):
                return [
                    {
                        "chunk_id": "same-chunk",
                        "_embedding_set_id": actual_set,
                        "_embedding_dim": actual_dim,
                    }
                ]

        class Connection:
            async def execute(self, *_args):
                class ExpectedSnapshot:
                    async def fetchall(self):
                        return [{"set_id": "old", "dimensions": 2}]

                return ExpectedSnapshot()

        spec = EmbeddingSpec("old-model", 2)
        probe = SearchProbe(pinned=EmbeddingSet("old", spec), embedded=spec)
        observer = ObservedCandidates(
            Connection(), Cursor(), {"set_id": "old", "vector": "[1,0]"}, probe
        )
        await observer.fetchall()

        class Manager:
            async def call(self, *_args, **_kwargs):
                return probe.trace("test-probe")

        with pytest.raises(EvaluationError, match="集合或维度混用"):
            await verify_trace(Manager(), "test-probe", {"id": "old", "dimensions": 2})

    asyncio.run(exercise())


def test_missing_observability_blocks_before_any_write():
    actions = []

    class Manager:
        async def preflight(self):
            actions.append("inspect")
            return {"active_set": {"id": "old", "dimensions": 4}}

        async def call(self, action, **_args):
            actions.append(action)
            return {"operations": []}

    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "eval"
    with pytest.raises(EvaluationError, match="缺少回填控制"):
        asyncio.run(lifecycle(None, Manager(), None, fixtures, "new-model"))
    assert actions == ["inspect", "lifecycle_capabilities"]


@pytest.mark.parametrize("mixing", [False, True])
def test_cutover_proves_overlap_and_checks_actual_candidate_set(mixing):
    old = {"id": "old", "dimensions": 4}
    new = {"id": "new", "dimensions": 8}

    async def exercise():
        pinned = asyncio.Event()
        release = asyncio.Event()
        events = []
        traces = {}
        old_probe = None

        class Clients:
            @asynccontextmanager
            async def connect(self, scope, *, probe):
                nonlocal old_probe
                assert scope == "lifecycle"
                if old_probe is None:
                    old_probe = probe
                yield probe

        class Document:
            async def visible(self, probe, _checks, case, _receipt):
                if case == "rebuild/crossing":
                    events.append("old_pinned")
                    pinned.set()
                    await release.wait()
                    expected = old
                else:
                    assert not release.is_set()
                    assert case == "rebuild/after"
                    expected = new
                events.append(case)
                traces[probe] = {
                    "probe": probe,
                    "pinned_set_id": expected["id"],
                    "embedding_set_id": expected["id"],
                    "query_dimensions": expected["dimensions"],
                    "candidate_set_ids": ["old", "new"]
                    if mixing and expected == old
                    else [expected["id"]],
                    "candidate_dimensions": [expected["dimensions"]],
                }

        class Manager:
            async def preflight(self):
                assert "switch" in events
                return {"active_set": new}

            async def call(self, action, **args):
                if action == "arm_search_gate":
                    assert args["probe"] == old_probe
                    assert args["followup_probe"] != old_probe
                elif action == "await_search_gate":
                    await pinned.wait()
                    return {"probe": old_probe, "pinned_set_id": "old", "state": "held"}
                elif action == "switch":
                    assert args == {"rebuild_id": "job", "target_set_id": "new"}
                    assert pinned.is_set() and not release.is_set()
                    events.append("switch")
                elif action == "release_search_gate":
                    release.set()
                elif action == "search_trace":
                    return traces[args["probe"]]
                return {}

        async with asyncio.timeout(2):
            evidence = []
            artifact = SimpleNamespace(record=lambda **row: evidence.append(row))
            checks = SimpleNamespace(artifacts=artifact)
            if mixing:
                with pytest.raises(EvaluationError, match="集合或维度混用"):
                    await verify_cutover(
                        Clients(), Manager(), checks, Document(), {}, "job", old, new
                    )
                assert [row["case"] for row in evidence] == ["rebuild/search-held"]
            else:
                await verify_cutover(Clients(), Manager(), checks, Document(), {}, "job", old, new)
                assert [row["case"] for row in evidence] == [
                    "rebuild/search-held",
                    "rebuild/cutover",
                ]
                assert evidence[-1]["old_trace"]["candidate_set_ids"] == ["old"]
                assert evidence[-1]["new_trace"]["candidate_set_ids"] == ["new"]
        assert events == ["old_pinned", "switch", "rebuild/after", "rebuild/crossing"]

    asyncio.run(exercise())
