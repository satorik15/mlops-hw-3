import asyncio
import pytest
from nimbus.agent import llm_call, Budget


class _FakeStreamResponse:
    def __init__(self, status_code):
        self.status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        if self.status_code >= 400:
            return
        yield '{"message": {"content": "ok"}, "done": true, "prompt_eval_count": 4, "eval_count": 1}'


class _FakeClient:
    def __init__(self, statuses):
        self._statuses = statuses

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url, json=None):
        st = self._statuses.pop(0) if self._statuses else 200
        return _FakeStreamResponse(st)


def _min_cfg():
    return {
        "model": {"name": "fake", "temperature": 0, "max_output_tokens": 10, "provider_timeout_seconds": 5},
        "runtime": {"retry_attempts": 3},
    }


def test_llm_retries_on_5xx(monkeypatch):
    statuses = [500, 503, 200]
    monkeypatch.setattr(
        "nimbus.agent.httpx.AsyncClient",
        lambda timeout=None: _FakeClient(statuses),
    )
    budget = Budget(_min_cfg())
    content, tool_calls, _ = asyncio.run(
        llm_call([{"role": "user", "content": "hi"}], _min_cfg(), budget, "req-fault-1")
    )
    assert content == "ok"
    assert budget.retries == 2
    assert budget.llm_calls == 1
    assert statuses == []


def test_llm_fails_after_max_attempts(monkeypatch):
    statuses = [500, 500, 500]
    monkeypatch.setattr(
        "nimbus.agent.httpx.AsyncClient",
        lambda timeout=None: _FakeClient(statuses),
    )
    budget = Budget(_min_cfg())
    with pytest.raises(RuntimeError):
        asyncio.run(
            llm_call([{"role": "user", "content": "hi"}], _min_cfg(), budget, "req-fault-2")
        )
    assert budget.retries == 3