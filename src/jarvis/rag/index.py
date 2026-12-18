"""The knowledge index: store chunks, retrieve the relevant ones.

## Why TF-IDF is the default

It needs no model, no download, no network and no GPU, and on a personal
corpus of notes and PDFs it is genuinely competitive for the queries people
actually type — which are mostly keyword-shaped ("what did I decide about the
lease"). Embeddings beat it on paraphrase, so they are supported and opt-in;
see DECISIONS.md D3. A V1 that cannot retrieve until a 2GB model finishes
downloading is not a working V1.

## Storage

One JSONL file of chunks. The TF-IDF matrix is rebuilt on load rather than
persisted: fitting a vectoriser over a few thousand personal documents takes
well under a second, and a cached matrix is a second artifact that can fall
out of step with the chunks it indexes. Embeddings *are* persisted, because
recomputing those means re-running a model over the whole corpus.

The file is writable state that steers what Jarvis says, which puts it in the
same category as the memory store: see selfprotect.py.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from jarvis.rag.documents import Chunk, Document

EmbedFn = Callable[[str], list[float]]


@dataclass(frozen=True)
class Retrieved:
    """A chunk that matched, with its score and provenance.

    `source` and `ordinal` ride along so the answer can cite a file and the
    user can go read it. An answer from personal documents that cannot say
    which document is an answer you have to take on faith.
    """

    chunk: Chunk
    score: float

    @property
    def citation(self) -> str:
        return f"{Path(self.chunk.source).name}#{self.chunk.ordinal}"


class KnowledgeIndex:
    """Chunks on disk, retrieval in memory.

    `embed` is optional. When supplied, chunks are embedded at add time and
    retrieval uses cosine similarity over those vectors; when absent, TF-IDF.
    The caller decides, so the index does not reach for a network itself.
    """

    def __init__(self, path: Path, *, embed: EmbedFn | None = None):
        self.path = Path(path).expanduser()
        self.embed = embed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600))
        self._chunks: list[Chunk] = []
        self._vectors: list[list[float]] = []
        self._matrix = None
        self._vectoriser = None
        self._dirty = True
        self.load()

    # -- persistence -----------------------------------------------------

    def load(self) -> int:
        """Replay the log. Last write per source wins; a tombstone clears it.

        Accumulated per source rather than appended to one flat list, because
        a source can be tombstoned and then re-added — the first version of
        this kept a set of live sources and filtered at the end, which left
        the *pre-tombstone* chunks in place whenever a file was re-indexed.
        Grouping makes "replace this source" mean replace.
        """
        by_source: dict[str, list[tuple[Chunk, list[float]]]] = {}
        with self.path.open("rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                source = str(payload.get("source", ""))
                if payload.get("tombstone"):
                    by_source.pop(source, None)
                    continue
                try:
                    chunk = Chunk(text=payload["text"], source=payload["source"],
                                  ordinal=int(payload["ordinal"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if chunk.ordinal == 0:
                    # A fresh pass over this file starts here, so drop what an
                    # earlier pass left behind.
                    by_source[source] = []
                by_source.setdefault(source, []).append(
                    (chunk, list(payload.get("vector") or [])))

        self._chunks, self._vectors = [], []
        for entries in by_source.values():
            for chunk, vector in entries:
                self._chunks.append(chunk)
                self._vectors.append(vector)
        self._dirty = True
        return len(self._chunks)

    def _append(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    # -- writing ---------------------------------------------------------

    def add_document(self, document: Document) -> int:
        """Index one document. Re-adding a source replaces its chunks."""
        if not document.ok:
            return 0
        source = str(document.path.resolve())
        self.forget_source(source, quiet=True)
        for chunk in document.chunks:
            vector = list(self.embed(chunk.text)) if self.embed else []
            self._append({"text": chunk.text, "source": chunk.source,
                          "ordinal": chunk.ordinal, "vector": vector,
                          "added_at": time.time()})
            self._chunks.append(chunk)
            self._vectors.append(vector)
        self._dirty = True
        return len(document.chunks)

    def add_documents(self, documents: Iterable[Document]) -> dict[str, int]:
        added, skipped = 0, 0
        for document in documents:
            count = self.add_document(document)
            added += count
            skipped += 0 if count else 1
        return {"chunks": added, "files_skipped": skipped}

    def forget_source(self, source: str, *, quiet: bool = False) -> int:
        """Drop every chunk from one file.

        Chunks and vectors are filtered in one pass over the pairs. Filtering
        them in two statements is how the first version misaligned them: the
        second comprehension zipped the *already filtered* chunks against the
        unfiltered vectors, so every surviving chunk got the wrong vector and
        embedding search silently returned nonsense.
        """
        resolved = str(Path(source).expanduser().resolve())
        kept = [(c, v) for c, v in zip(self._chunks, self._vectors)
                if c.source != resolved]
        removed = len(self._chunks) - len(kept)
        self._chunks = [c for c, _ in kept]
        self._vectors = [v for _, v in kept]
        if removed or not quiet:
            self._append({"tombstone": True, "source": resolved,
                          "written_at": time.time()})
        self._dirty = True
        return removed

    # -- retrieval -------------------------------------------------------

    def _fit(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        self._matrix = None
        self._vectoriser = None
        if not self._chunks or self.embed:
            return
        from sklearn.feature_extraction.text import TfidfVectorizer

        self._vectoriser = TfidfVectorizer(
            lowercase=True, stop_words="english", ngram_range=(1, 2),
            max_features=50_000, sublinear_tf=True,
        )
        self._matrix = self._vectoriser.fit_transform(
            [c.text for c in self._chunks])

    def search(self, query: str, *, limit: int = 5,
               min_score: float = 0.02) -> list[Retrieved]:
        """Top matches, best first. Empty when nothing clears `min_score`.

        Returning nothing is a real answer and the caller must handle it. A
        retriever that always returns its five closest chunks will hand the
        model five irrelevant ones for an unrelated question, and the model
        will dutifully use them.
        """
        if not self._chunks or not query.strip():
            return []
        self._fit()

        if self.embed:
            scores = self._embedding_scores(query)
        else:
            if self._matrix is None or self._vectoriser is None:
                return []
            from sklearn.metrics.pairwise import cosine_similarity

            query_vector = self._vectoriser.transform([query])
            scores = cosine_similarity(query_vector, self._matrix)[0]

        ranked = sorted(enumerate(scores), key=lambda pair: pair[1], reverse=True)
        return [Retrieved(chunk=self._chunks[i], score=float(s))
                for i, s in ranked[:limit] if s >= min_score]

    def _embedding_scores(self, query: str):
        import numpy as np

        assert self.embed is not None
        usable = [(i, v) for i, v in enumerate(self._vectors) if v]
        if not usable:
            return [0.0] * len(self._chunks)
        query_vector = np.asarray(self.embed(query), dtype=float)
        norm = np.linalg.norm(query_vector) or 1.0
        scores = [0.0] * len(self._chunks)
        for i, vector in usable:
            candidate = np.asarray(vector, dtype=float)
            denominator = (np.linalg.norm(candidate) or 1.0) * norm
            scores[i] = float(np.dot(candidate, query_vector) / denominator)
        return scores

    # -- reporting -------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        sources = sorted({c.source for c in self._chunks})
        return {"chunks": len(self._chunks), "sources": len(sources),
                "embedded": sum(1 for v in self._vectors if v),
                "mode": "embeddings" if self.embed else "tf-idf"}

    def sources(self) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for chunk in self._chunks:
            counts[chunk.source] = counts.get(chunk.source, 0) + 1
        return [{"source": s, "name": Path(s).name, "chunks": n}
                for s, n in sorted(counts.items())]
