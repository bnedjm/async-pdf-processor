"""LLM platform against Redis 7 with a fake provider (docs/05 §8; M5 exit criteria)."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from datetime import datetime

import pytest
from google.genai import types
from redis.asyncio import Redis

from app.config import Settings
from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry
from app.llm.circuit import CircuitBreaker, CircuitState
from app.llm.client import map_response
from app.llm.errors import (
    CircuitOpenError,
    LlmBadRequestError,
    LlmBlockedError,
    LlmConfigError,
    LlmTransientError,
)
from app.llm.quota import PACIFIC, LlmQuota, seconds_until_pacific_midnight
from tests.llm_fakes import FakeModels, RecordingSleep, api_error, make_client, response

pytestmark = pytest.mark.redis


@pytest.fixture
async def scripts(redis_client: Redis) -> ScriptRegistry:
    registry = ScriptRegistry(redis_client)
    await registry.load_all()
    return registry


def _generate(client, text: str = "hello", tokens: int = 100):  # type: ignore[no-untyped-def]
    return client.generate(
        contents=[text],
        system_instruction="sys",
        estimated_input_tokens=tokens,
        max_output_tokens=256,
        purpose="test",
    )


# --- retries and the circuit -----------------------------------------------------------
async def test_429_with_retry_info_then_success(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(
        outcomes=[api_error(429, "RESOURCE_EXHAUSTED", retry_delay="7s"), response("done")]
    )
    sleep = RecordingSleep()
    client = make_client(make_settings(), scripts, models, sleep=sleep)

    result = await _generate(client)

    assert result.text == "done"
    assert len(models.calls) == 2
    assert 7 <= sleep.delays[-1] <= 8  # the provider's delay (plus jitter), not our backoff
    assert (await client.circuit.peek()).state is CircuitState.CLOSED
    config = models.calls[0]["config"]
    assert config.system_instruction == "sys"
    assert config.temperature is None  # Gemini 3: keep the default
    assert config.thinking_config.thinking_level is types.ThinkingLevel.MINIMAL


async def test_5xx_backoff_then_gives_up_as_transient(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(default=api_error(503, "UNAVAILABLE"))
    sleep = RecordingSleep()
    client = make_client(
        make_settings(llm_max_retries=2, cb_failure_threshold=10), scripts, models, sleep=sleep
    )
    with pytest.raises(LlmTransientError):
        await _generate(client)
    assert len(models.calls) == 3
    assert len(sleep.delays) == 2
    assert all(0 <= d <= 4 for d in sleep.delays)  # full jitter, base 2 s


async def test_network_errors_are_transient(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    import httpx
    import httpx2

    models = FakeModels(
        outcomes=[httpx2.ConnectError("refused"), httpx.ReadTimeout("slow"), response("ok")]
    )
    client = make_client(make_settings(), scripts, models, sleep=RecordingSleep())
    assert (await _generate(client)).text == "ok"
    assert len(models.calls) == 3


async def test_long_retry_delay_opens_the_circuit(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(outcomes=[api_error(429, "RESOURCE_EXHAUSTED", retry_delay="300s")])
    client = make_client(make_settings(), scripts, models, sleep=RecordingSleep())
    with pytest.raises(CircuitOpenError) as info:
        await _generate(client)
    assert info.value.wait_seconds == 300
    state = await client.circuit.peek()
    assert state.state is CircuitState.OPEN
    assert 295 < state.wait_seconds <= 300


async def test_daily_quota_429_opens_until_pacific_midnight(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(
        outcomes=[
            api_error(
                429,
                "RESOURCE_EXHAUSTED",
                retry_delay="20s",
                quota_id="GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            )
        ]
    )
    client = make_client(make_settings(), scripts, models, sleep=RecordingSleep())
    with pytest.raises(CircuitOpenError):
        await _generate(client)
    state = await client.circuit.peek()
    assert state.state is CircuitState.OPEN
    assert abs(state.wait_seconds - seconds_until_pacific_midnight()) < 5


async def test_local_rpd_counter_opens_the_circuit(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels()
    client = make_client(make_settings(gemini_rpd=2), scripts, models, sleep=RecordingSleep())
    await _generate(client)
    await _generate(client)
    with pytest.raises(CircuitOpenError):
        await _generate(client)
    assert len(models.calls) == 2  # the third request never reached the provider
    assert (await client.circuit.peek()).state is CircuitState.OPEN


async def test_circuit_opens_then_half_open_probe_closes_it(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    settings = make_settings(
        cb_failure_threshold=3, cb_open_seconds=1, llm_max_retries=0, llm_max_wait_seconds=5
    )
    failing = FakeModels(default=api_error(500, "INTERNAL"))
    client = make_client(settings, scripts, failing)
    for _ in range(3):
        with pytest.raises(LlmTransientError):
            await _generate(client)
    assert (await client.circuit.peek()).state is CircuitState.OPEN

    # While open, a request waits (instead of failing) and goes out once half-open.
    failing.default = response("recovered")
    started = time.monotonic()
    result = await _generate(client)
    assert result.text == "recovered"
    assert time.monotonic() - started >= 0.5
    assert (await client.circuit.peek()).state is CircuitState.CLOSED


async def test_half_open_allows_exactly_one_probe(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    keys = Keys(make_settings().key_prefix)
    breakers = [
        CircuitBreaker(
            scripts,
            keys,
            failure_threshold=1,
            open_seconds=0.2,
            probe_ttl_seconds=10,
            caller=f"w{i}",
        )
        for i in range(3)
    ]
    await breakers[0].record_failure("boom")
    await asyncio.sleep(0.3)
    checks = await asyncio.gather(*(b.check() for b in breakers))
    assert sum(c.allowed for c in checks) == 1
    assert {c.state for c in checks} == {CircuitState.HALF_OPEN}
    prober = breakers[[c.allowed for c in checks].index(True)]
    # The probe fails: the circuit opens again.
    reopened = await prober.record_failure("still down")
    assert reopened.state is CircuitState.OPEN
    await asyncio.sleep(0.3)
    assert (await breakers[1].check()).allowed
    await breakers[1].record_success()
    assert all(c.allowed for c in await asyncio.gather(*(b.check() for b in breakers)))


async def test_half_open_probe_is_per_request_not_per_worker(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    """Regression (M5 local run): two jobs in one worker both went out as "the probe"."""
    settings = make_settings(cb_failure_threshold=1, cb_open_seconds=1, llm_max_wait_seconds=10)
    models = FakeModels(default=response("ok"), delay=0.5)
    client = make_client(settings, scripts, models, caller="one-worker")
    await client.circuit.record_failure("down")
    await asyncio.sleep(1.1)  # half-open now
    started = time.monotonic()
    task_a = asyncio.create_task(_generate(client, "a"))
    task_b = asyncio.create_task(_generate(client, "b"))
    await asyncio.sleep(0.3)
    assert len(models.calls) == 1  # only the probe is in flight
    await asyncio.gather(task_a, task_b)
    assert len(models.calls) == 2  # the second went out after the probe closed the circuit
    assert time.monotonic() - started >= 0.5


async def test_circuit_wait_longer_than_max_raises(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    client = make_client(
        make_settings(llm_max_wait_seconds=10), scripts, FakeModels(), sleep=RecordingSleep()
    )
    await client.circuit.open_for(120, "test")
    with pytest.raises(CircuitOpenError):
        await _generate(client)


async def test_config_errors_count_towards_the_circuit(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(default=api_error(403, "PERMISSION_DENIED"))
    client = make_client(
        make_settings(llm_max_retries=1, cb_failure_threshold=2),
        scripts,
        models,
        sleep=RecordingSleep(),
    )
    with pytest.raises(LlmConfigError):
        await _generate(client)
    assert (await client.circuit.peek()).state is CircuitState.OPEN


async def test_blocked_and_bad_request_are_permanent_and_keep_circuit_closed(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry
) -> None:
    models = FakeModels(
        outcomes=[
            response("", finish=types.FinishReason.SAFETY),
            api_error(400, "INVALID_ARGUMENT"),
        ]
    )
    client = make_client(make_settings(), scripts, models, sleep=RecordingSleep())
    with pytest.raises(LlmBlockedError):
        await _generate(client)
    with pytest.raises(LlmBadRequestError):
        await _generate(client)
    assert len(models.calls) == 2  # no retries
    assert (await client.circuit.peek()).state is CircuitState.CLOSED


# --- response mapping ------------------------------------------------------------------
def test_map_response() -> None:
    ok = map_response(response("  text  ", input_tokens=12, output_tokens=3))
    assert (ok.text, ok.input_tokens, ok.output_tokens, ok.truncated) == ("text", 12, 3, False)
    assert map_response(response("cut", finish=types.FinishReason.MAX_TOKENS)).truncated
    for finish in (
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.SPII,
        types.FinishReason.RECITATION,
    ):
        with pytest.raises(LlmBlockedError):
            map_response(response("x", finish=finish))
    with pytest.raises(LlmBlockedError):
        map_response(response(block_reason=types.BlockedReason.SAFETY))
    with pytest.raises(LlmTransientError):
        map_response(response("", finish=types.FinishReason.OTHER))
    thought = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    parts=[types.Part(text="thinking...", thought=True), types.Part(text="answer")]
                ),
                finish_reason=types.FinishReason.STOP,
            )
        ]
    )
    assert map_response(thought).text == "answer"


# --- shared quota ----------------------------------------------------------------------
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_two_workers_never_exceed_rpm_or_tpm_together(
    redis_client: Redis, key_prefix: str, seed: int
) -> None:
    """Property: across workers sharing Redis, grants in any run of length T stay within
    capacity + refill x T, for both RPM and TPM, whatever the request sizes."""
    from tests.conftest import REDIS_URL

    rng = random.Random(seed)  # noqa: S311 - test data
    rpm, tpm, duration = 60, 6_000, 2.0
    keys = Keys(key_prefix)
    grants: list[tuple[float, int]] = []
    other = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        workers = []
        for conn in (redis_client, other):
            registry = ScriptRegistry(conn)
            await registry.load_all()
            workers.append(LlmQuota(registry, keys, rpm=rpm, tpm=tpm, rpd=0))

        async def hammer(quota: LlmQuota) -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + duration
            while loop.time() < deadline:
                cost = rng.randint(50, 900)
                status, wait = await quota.take(cost)
                if status == 1:
                    grants.append((time.monotonic(), cost))
                else:
                    await asyncio.sleep(min(wait, 0.05))

        started = time.monotonic()
        await asyncio.gather(*(hammer(w) for w in workers for _ in range(3)))
        elapsed = time.monotonic() - started
    finally:
        await other.aclose()

    assert len(grants) <= rpm + rpm / 60 * elapsed
    assert sum(cost for _t, cost in grants) <= tpm + tpm / 60 * elapsed
    # It is a limiter, not a wall: the burst capacity was actually used.
    assert sum(cost for _t, cost in grants) >= tpm * 0.8 or len(grants) >= rpm * 0.8


async def test_usage_reconciliation_credits_and_debits(
    make_settings: Callable[..., Settings], scripts: ScriptRegistry, redis_client: Redis
) -> None:
    settings = make_settings(gemini_tpm=1000)
    models = FakeModels(outcomes=[response(input_tokens=100)])
    client = make_client(settings, scripts, models, sleep=RecordingSleep())
    await _generate(client, tokens=600)  # over-estimated: 500 credited back
    tpm_key = Keys(settings.key_prefix).llm_tpm("gemini")
    assert 880 <= float(await redis_client.hget(tpm_key, "tokens") or 0) <= 1000
    await client.quota.reconcile(estimated=100, actual=1500)  # under-estimated: debt
    assert float(await redis_client.hget(tpm_key, "tokens") or 0) < 0


def test_pacific_midnight() -> None:
    late = datetime(2026, 12, 8, 23, 59, 30, tzinfo=PACIFIC)
    assert 29 <= seconds_until_pacific_midnight(late) <= 31
