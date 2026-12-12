"""
retrieval.py — retrieval module for the adversarial code review orchestrator.

Provides:
- ``initialize_store()``: seeds ChromaDB with examples on first boot.
- ``retrieve_examples()``: queries ChromaDB for relevant past findings.
- ``format_examples_for_prompt()``: renders examples as numbered text
  for injection into the Reviewer's instruction template.

All embeddings are computed locally via sentence-transformers so that
query-time retrieval requires zero network calls.
"""

from __future__ import annotations

import json
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Any

import chromadb
from filelock import BaseFileLock, FileLock

from backend.runtime.config import settings
from backend.runtime.observability import get_logger, metrics

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

logger = get_logger(__name__)

# Module-level singletons (lazy-initialised)
_chroma_client: chromadb.ClientAPI | None = None
_collection: chromadb.Collection | None = None
_embedder: SentenceTransformer | None = None
_initialization_lock = RLock()
_embedded_locks: dict[Path, BaseFileLock] = {}


def _get_embedder() -> SentenceTransformer:
    """Return (and cache) the sentence-transformer embedding model."""
    global _embedder
    with _initialization_lock:
        if _embedder is None:
            from sentence_transformers import SentenceTransformer

            logger.info("loading_embedding_model", model=settings.EMBEDDING_MODEL)
            _embedder = SentenceTransformer(settings.EMBEDDING_MODEL)
        return _embedder


def open_chroma_client(persist_dir: str, server_url: str = "") -> chromadb.ClientAPI:
    """Open a server client or claim exclusive process access to an embedded store."""
    if server_url:
        return chromadb.HttpClient(host=server_url)
    directory = Path(persist_dir).resolve()
    with _initialization_lock:
        if directory in _embedded_locks:
            return chromadb.PersistentClient(path=str(directory))
        directory.mkdir(parents=True, exist_ok=True)
        lock = FileLock(directory / ".janus.lock", timeout=0, thread_local=False)
        lock.acquire()
        try:
            client = chromadb.PersistentClient(path=str(directory))
        except BaseException:
            lock.release()
            raise
        _embedded_locks[directory] = lock
        return client


def _get_collection() -> chromadb.Collection:
    """Return (and cache) the ChromaDB collection handle."""
    global _chroma_client, _collection
    with _initialization_lock:
        if _collection is None:
            _chroma_client = open_chroma_client(settings.CHROMA_PERSIST_DIR, settings.CHROMA_SERVER_URL)
            _collection = _chroma_client.get_or_create_collection(name=settings.CHROMA_COLLECTION)
        return _collection


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------


def initialize_store() -> None:
    """Seed the ChromaDB collection with the JSONL seed file if it is empty.

    Intended to be called once at application startup.  If the collection
    already contains documents the call is a no-op. Fail-soft on system/DLL errors.
    """
    with _initialization_lock:
        _seed_store()


def _seed_store() -> None:
    try:
        collection = _get_collection()
        if collection.count() > 0:
            logger.info(
                "store_already_seeded",
                count=collection.count(),
            )
            return

        seed_path = Path(settings.SEED_DATA_PATH)
        if not seed_path.exists():
            logger.warning("seed_file_missing", path=str(seed_path))
            return

        logger.info("seeding_store", path=str(seed_path))

        # Import ingest lazily to avoid circular dependency at module level
        from retrieval_pipeline.ingest import ingest_file

        accepted, rejected = ingest_file(
            seed_path,
            collection=collection,
            embedding_model_name=settings.EMBEDDING_MODEL,
        )
        logger.info(
            "seeding_complete",
            accepted=accepted,
            rejected=rejected,
        )
    except Exception as err:
        metrics.retrieval_failures.inc("initialize")
        logger.warning("initialize_store_failed_degrading_softly", error_type=type(err).__name__)


def retrieve_examples(
    current_code: str,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """Query ChromaDB for the *top_k* examples most similar to *current_code*.

    Embeddings are computed locally — no network calls at query time.
    Degrades gracefully to empty list if embeddings or store are unavailable.
    """
    started = monotonic()
    try:
        collection = _get_collection()
        if collection.count() == 0:
            logger.warning("retrieve_empty_collection")
            return []

        embedder = _get_embedder()
        query_embedding: list[float] = embedder.encode(
            current_code[:16_384],
            show_progress_bar=False,
        ).tolist()

        results = collection.query(
            query_embeddings=[query_embedding],  # type: ignore
            n_results=min(top_k, collection.count()),
            include=["metadatas", "distances", "documents"],
        )

        examples: list[dict[str, Any]] = []
        ids: list[str] = results.get("ids", [[]])[0]
        metadatas: list[dict[str, Any]] = results.get("metadatas", [[]])[0]  # type: ignore
        distances: list[float] = results.get("distances", [[]])[0]  # type: ignore

        for record_id, meta, dist in zip(ids, metadatas, distances, strict=False):
            example: dict[str, Any] = {
                "id": record_id,
                "distance": dist,
                **meta,
            }
            examples.append(example)

        logger.info(
            "retrieve_examples",
            query_length=len(current_code),
            top_k=top_k,
            returned=len(examples),
        )
        return examples
    except Exception as err:
        metrics.retrieval_failures.inc("query")
        logger.warning("retrieve_examples_failed_degrading_softly", error_type=type(err).__name__)
        return []
    finally:
        metrics.retrieval_latency.observe(monotonic() - started)



def format_examples_for_prompt(examples: list[dict[str, Any]]) -> str:
    """Format bounded historical references as quoted prompt data.

    Each example block contains the bug pattern, the problematic code,
    the review comment, and the fix summary.
    """
    if not examples:
        return "No similar past findings available."

    parts: list[str] = []
    for idx, ex in enumerate(examples, start=1):
        fields = {name: str(ex.get(name, ""))[:2048] for name in (
            "bug_pattern", "code_snippet", "review_comment", "fix_summary"
        )}
        block = f"Example {idx}: {json.dumps(fields)}"
        parts.append(block)

    return "\n\n".join(parts)
