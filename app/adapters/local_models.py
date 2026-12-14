"""Narrow adapter over the local Ollama models (PRD sections 7 and 9.1).

Only this module talks to LangChain/Ollama. Everything above it uses the
``ModelGateway`` interface so tests can substitute deterministic stubs. Two
local models are used: ``qwen3:1.7b`` for generation and ``nomic-embed-text:v1.5``
for embeddings. No remote endpoint, tracing exporter or cloud fallback exists
anywhere in this layer.
"""

from __future__ import annotations

import json
import math
import threading
import urllib.error
import urllib.request

from ..config import Settings

# nomic-embed-text retrieval format. Recorded in the embedding fingerprint so a
# format change is detected as an incompatibility rather than silent drift.
EMBEDDING_FORMAT_VERSION = "nomic-search-v1"
DOCUMENT_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "
NORMALISATION = "l2"


class ModelUnavailable(Exception):
    """Ollama is not reachable (connection refused, DNS, proxy failure)."""


class ModelMissing(Exception):
    """Ollama answered but the configured model tag is not installed."""


class ModelTimeout(Exception):
    """The model call exceeded its deadline."""


class ModelOutputInvalid(Exception):
    """The model replied with something that is not valid structured output."""


def _classify(exc: Exception) -> Exception:
    """Map SDK/transport exceptions onto the gateway's error vocabulary."""
    message = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timed out" in message or "timeout" in message:
        return ModelTimeout("The local model did not respond in time.")
    if (
        "404" in message
        or "not found" in message
        or "try pulling" in message
        or "no such model" in message
    ):
        return ModelMissing("The configured local model is not installed.")
    if isinstance(exc, (ConnectionError, urllib.error.URLError, OSError)):
        return ModelUnavailable("The local model service is not reachable.")
    return exc


def probe_models(settings: Settings) -> dict:
    """Cheap readiness probe: reachability, model presence and digests."""
    result: dict = {
        "base_url": settings.ollama_base_url,
        "generation_model": settings.generation_model,
        "embedding_model": settings.embedding_model,
        "reachable": False,
        "generation_present": False,
        "embedding_present": False,
        "generation_digest": None,
        "embedding_digest": None,
        "detail": "",
    }
    try:
        request = urllib.request.Request(f"{settings.ollama_base_url}/api/tags", method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        result["detail"] = f"unavailable: {exc.__class__.__name__}"
        return result
    result["reachable"] = True
    by_name = {model.get("name", ""): model.get("digest") for model in payload.get("models", [])}
    result["generation_present"] = settings.generation_model in by_name
    result["embedding_present"] = settings.embedding_model in by_name
    result["generation_digest"] = by_name.get(settings.generation_model)
    result["embedding_digest"] = by_name.get(settings.embedding_model)
    missing = [
        name
        for name, present in (
            (settings.generation_model, result["generation_present"]),
            (settings.embedding_model, result["embedding_present"]),
        )
        if not present
    ]
    result["detail"] = "models missing: " + ", ".join(missing) if missing else "models present"
    return result


def compose_fingerprint(model_tag: str, digest: str | None, dimension: int, format_version: str) -> str:
    """The persisted embedding identity (PRD section 8.4)."""
    return "|".join([model_tag, digest or "unknown", str(dimension), NORMALISATION, format_version])


def parse_fingerprint(value: str | None) -> dict | None:
    if not value:
        return None
    parts = value.split("|")
    if len(parts) != 5:
        return None
    try:
        dimension = int(parts[2])
    except ValueError:
        return None
    return {
        "model": parts[0],
        "digest": parts[1],
        "dimension": dimension,
        "normalisation": parts[3],
        "format": parts[4],
    }


def _normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0 or not math.isfinite(norm):
        raise ModelOutputInvalid("The embedding model returned an empty vector.")
    cleaned = [float(value) / norm for value in vector]
    if not all(math.isfinite(value) for value in cleaned):
        raise ModelOutputInvalid("The embedding model returned non-finite values.")
    return cleaned


class ModelGate:
    """One in-flight model pipeline at a time (PRD section 9.6).

    Acquisition is non-blocking: callers get ``None`` immediately when busy
    and answer MODEL_BUSY instead of queueing without bound. Each acquisition
    returns an ownership token so a late-finishing timed-out call can only
    release its own hold, never a successor's.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    def acquire(self) -> str | None:
        import uuid

        token = uuid.uuid4().hex
        with self._lock:
            if self._owner is not None:
                return None
            self._owner = token
            return token

    def release(self, token: str | None) -> None:
        if token is None:
            return
        with self._lock:
            if self._owner == token:
                self._owner = None

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._owner is not None


class OllamaGateway:
    """Real gateway backed by LangChain's Ollama integrations."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._embeddings = None
        self._chat = None
        self._probe_cache: dict | None = None

    # --------------------------------------------------------------- internals
    def _embeddings_client(self):
        if self._embeddings is None:
            from langchain_ollama import OllamaEmbeddings

            # NOTE: OllamaEmbeddings.keep_alive is int-only seconds in the
            # installed langchain-ollama (unlike ChatOllama, which also
            # accepts duration strings like "30m"). Passing "30m" here raised
            # a pydantic ValidationError on every construction, which killed
            # ingestion mid-job and stranded versions in "embedding" forever.
            self._embeddings = OllamaEmbeddings(
                model=self.settings.embedding_model,
                base_url=self.settings.ollama_base_url,
                keep_alive=30 * 60,
            )
        return self._embeddings

    def _chat_client(self):
        if self._chat is None:
            from langchain_ollama import ChatOllama

            self._chat = ChatOllama(
                model=self.settings.generation_model,
                base_url=self.settings.ollama_base_url,
                temperature=0.2,
                format="json",
                # The answer contract caps visible text at 1,800 chars; 512
                # tokens is ample for valid JSON while bounding rambling.
                num_predict=512,
                num_ctx=4096,
                keep_alive=30 * 60,
                # qwen3 is a thinking model: without this it spends the whole
                # num_predict budget on <think> reasoning, the reply ends at
                # done_reason="length" with empty content, and every chat
                # fails as MODEL_OUTPUT_INVALID. reasoning=False maps to
                # Ollama's think:false — a short direct JSON answer.
                reasoning=False,
            )
        return self._chat

    # ------------------------------------------------------------------- API
    def configured_fingerprint(self, dimension: int) -> str:
        """Fingerprint of the configured embedding model at a known dimension."""
        probe = probe_models(self.settings)
        if not probe["reachable"]:
            raise ModelUnavailable("The local model service is not reachable.")
        if not probe["embedding_present"]:
            raise ModelMissing("The configured embedding model is not installed.")
        return compose_fingerprint(
            self.settings.embedding_model,
            probe["embedding_digest"],
            dimension,
            EMBEDDING_FORMAT_VERSION,
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            # Client construction stays inside the try so configuration or
            # validation failures are classified like call failures, never
            # escaping raw to kill a caller mid-job.
            client = self._embeddings_client()
            vectors = client.embed_documents([DOCUMENT_PREFIX + text for text in texts])
        except Exception as exc:
            raise _classify(exc) from exc
        return [_normalise(vector) for vector in vectors]

    def embed_query(self, text: str) -> list[float]:
        try:
            client = self._embeddings_client()
            vector = client.embed_query(QUERY_PREFIX + text)
        except Exception as exc:
            raise _classify(exc) from exc
        return _normalise(vector)

    def generate_json(self, messages: list[tuple[str, str]]) -> dict:
        """Run one generation and parse its JSON reply (no semantic salvage)."""
        from langchain_core.messages import HumanMessage, SystemMessage

        payload = []
        for role, content in messages:
            if role == "system":
                payload.append(SystemMessage(content=content))
            else:
                payload.append(HumanMessage(content=content))
        try:
            reply = self._chat_client().invoke(payload)
        except Exception as exc:
            raise _classify(exc) from exc
        content = getattr(reply, "content", "") or ""
        if isinstance(content, list):
            content = "".join(str(part) for part in content)
        text = str(content).strip()
        # Defensive: if a client version ignores reasoning=False, a thinking
        # model may wrap its answer in <think>...</think>. Drop only that
        # wrapper; anything still unparseable is rejected below, not salvaged.
        if "</think>" in text:
            text = text.rsplit("</think>", 1)[-1].strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ModelOutputInvalid("The model did not return structured output.") from exc
        if not isinstance(parsed, dict):
            raise ModelOutputInvalid("The model did not return a structured object.")
        return parsed


def run_with_deadline(fn, deadline_seconds: float, on_timeout=None):
    """Run ``fn`` on a daemon thread and bound the wait.

    On timeout the caller gets ``ModelTimeout``; ``on_timeout`` (if given) is
    invoked from the worker thread when the call eventually finishes, which
    lets the caller release the model gate truthfully.
    """
    outcome: dict = {}
    expired = [False]

    def runner() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the waiting thread
            outcome["error"] = exc
        finally:
            if expired[0] and on_timeout is not None:
                on_timeout()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(max(0.1, deadline_seconds))
    if thread.is_alive():
        expired[0] = True
        raise ModelTimeout("The local model did not respond in time.")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")
