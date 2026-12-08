"""Every Redis key name in one place (docs/04-data-model.md §1)."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import Lane

CONSUMER_GROUP = "workers"


@dataclass(frozen=True, slots=True)
class Keys:
    prefix: str = ""

    def _k(self, *parts: str) -> str:
        return self.prefix + ":".join(parts)

    # documents / batches
    def doc(self, doc_id: str) -> str:
        return self._k("doc", doc_id)

    def doc_pages(self, doc_id: str) -> str:
        return self._k("doc", doc_id, "pages")

    def batch(self, batch_id: str) -> str:
        return self._k("batch", batch_id)

    def batch_docs(self, batch_id: str) -> str:
        return self._k("batch", batch_id, "docs")

    def events(self, batch_id: str) -> str:
        return self._k("events", "batch", batch_id)

    # indexes
    def owner_batches(self, principal: str) -> str:
        return self._k("idx", "owner", principal, "batches")

    @property
    def inflight(self) -> str:
        return self._k("idx", "inflight")

    @property
    def objects(self) -> str:
        return self._k("idx", "objects")

    # queue
    def stream(self, lane: Lane) -> str:
        return self._k("stream", lane.stream_suffix)

    @property
    def dead(self) -> str:
        return self._k("stream", "dead")

    # coordination
    def lease(self, doc_id: str) -> str:
        return self._k("lease", doc_id)

    def idempotency(self, principal: str, key: str) -> str:
        return self._k("idem", principal, key)

    def leader(self, role: str) -> str:
        return self._k("leader", role)

    def api_rate(self, principal: str) -> str:
        return self._k("rl", "api", principal)

    # LLM provider (docs/05 §8): shared quota and circuit breaker, per provider
    def llm_rpm(self, provider: str) -> str:
        return self._k("rl", provider, "rpm")

    def llm_tpm(self, provider: str) -> str:
        return self._k("rl", provider, "tpm")

    def llm_rpd(self, provider: str, pacific_date: str) -> str:
        return self._k("rl", provider, "rpd", pacific_date)

    def circuit(self, provider: str) -> str:
        return self._k("cb", provider)

    def circuit_probe(self, provider: str) -> str:
        return self._k("cb", provider, "probe")
