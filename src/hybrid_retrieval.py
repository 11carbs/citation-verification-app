"""Retrieve original full-text evidence with lexical, embedding and rerank search."""

from array import array
import base64
from binascii import Error as Base64Error
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import chain
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
from sys import byteorder
from threading import Lock
import time
import unicodedata
import zlib

from src.evidence_retrieval import _QUOTED, _normalize_quote, _rank_keyword_passages, extract_keywords
from src.fulltext_passages import passage_text, source_sentences
from src.stage_two_models import ApiResponse, EMBED_URL, RERANK_URL


VERSION = "hybrid-fulltext-v2"
# API responses are content-addressed by their full request. Identical vectors
# and rankings are reusable; exported evidence and run manifests use VERSION.
_API_CACHE_VERSION = "hybrid-fulltext-v1"
EMBED_MODEL = "openai/text-embedding-3-small"
RERANK_MODEL = "cohere/rerank-v3.5"
TOP_KEYWORD = TOP_SEMANTIC = 30
TOP_PASSAGES = 5
EMBED_DIMENSIONS = 1536
LEGACY_BATCH_SIZE = 24
EMBED_BATCH_SIZE = 120
# UTF-8 bytes bound the token count without introducing a tokenizer or changing text.
EMBED_BATCH_BYTES = 192_000
MAX_CONTEXT_CHARS = 3600
DEFAULT_CACHE = Path(".cache") / f"{_API_CACHE_VERSION}.sqlite3"
_ROUTING = {"data_collection": "deny"}
_CACHE_LOCKS = tuple(Lock() for _ in range(32))
_VECTOR_CACHE_MAGIC = b"V64\0"
_VECTOR_SHAPE = struct.Struct("<II")
_PRESENTATION = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "‐": "-", "‑": "-"})
_FORMAT_BULLET = re.compile(r"^(?:[-*•]\s+|\(\d+\)\s+)")


def _digest(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def retrieval_manifest() -> dict:
    return {"version": VERSION, "embedding_model": EMBED_MODEL, "reranker_model": RERANK_MODEL,
            "keyword_top": TOP_KEYWORD, "semantic_top": TOP_SEMANTIC, "passages": TOP_PASSAGES,
            "document_embedding_batch": {"items": EMBED_BATCH_SIZE, "input_bytes": EMBED_BATCH_BYTES,
                                         "encoding": "base64"},
            "provider": dict(_ROUTING)}


class RetrievalAPIError(RuntimeError):
    pass


def _pack_vectors(vectors):
    values = array("d", chain.from_iterable(vectors))
    if byteorder != "little":
        values.byteswap()
    return _VECTOR_CACHE_MAGIC + zlib.compress(
        _VECTOR_SHAPE.pack(len(vectors), len(vectors[0])) + values.tobytes(), level=1,
    )


def _unpack_cache(packed):
    if not packed.startswith(_VECTOR_CACHE_MAGIC):
        return json.loads(zlib.decompress(packed))
    raw = zlib.decompress(packed[len(_VECTOR_CACHE_MAGIC):])
    rows, dimensions = _VECTOR_SHAPE.unpack_from(raw)
    values = array("d")
    values.frombytes(raw[_VECTOR_SHAPE.size:])
    if not rows or not dimensions or len(values) != rows * dimensions:
        raise ValueError("Invalid cached vector shape")
    if byteorder != "little":
        values.byteswap()
    return [values[offset:offset + dimensions].tolist() for offset in range(0, len(values), dimensions)]


class RetrievalCache:
    """Local memoization of validated batches, without storing candidate plaintext."""

    def __init__(self, path: Path | None = DEFAULT_CACHE):
        self.path = path.resolve() if path is not None else None
        self._memory = {}

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("CREATE TABLE IF NOT EXISTS retrieval (key TEXT PRIMARY KEY, data BLOB NOT NULL)")
        return db

    @staticmethod
    def _read(db, key):
        row = db.execute("SELECT data FROM retrieval WHERE key = ?", (key,)).fetchone()
        if row:
            try:
                return _unpack_cache(row[0])
            except (ValueError, struct.error, zlib.error):
                pass
        return None

    def peek(self, key):
        """Read previously committed data without fetching or acquiring another request lock."""
        if self.path is None:
            return self._memory.get(key)
        with closing(self._connect()) as db:
            return self._read(db, key)

    def get_or_create(self, key, create, *, vectors=False):
        # Requests with the same input share a lock even across provider instances.
        lock = _CACHE_LOCKS[int(key[:8], 16) % len(_CACHE_LOCKS)]
        with lock:
            if self.path is None:
                if key in self._memory:
                    return self._memory[key], True
                value = create()
                # Keep optional in-memory use bounded, for offline or isolated runs.
                if len(self._memory) >= 256:
                    self._memory.pop(next(iter(self._memory)))
                self._memory[key] = value
                return value, False
            with closing(self._connect()) as db:
                cached = self._read(db, key)
                if cached is not None:
                    return cached, True
                value = create()
                packed = (_pack_vectors(value) if vectors else
                          zlib.compress(json.dumps(value, separators=(",", ":"), allow_nan=False).encode()))
                with db:
                    db.execute("INSERT OR REPLACE INTO retrieval VALUES (?, ?)", (key, packed))
                return value, False


@dataclass(slots=True)
class HybridResult:
    status: str = "hybrid_no_candidates"
    text: str = ""
    locations: tuple[dict, ...] = ()
    note: str = ""
    timing: dict = field(default_factory=dict)
    cache_hits: dict = field(default_factory=dict)
    api_calls: list[dict] = field(default_factory=list)
    details: dict = field(default_factory=retrieval_manifest)


def _vector(value):
    if isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
            value = list(struct.unpack(f"<{EMBED_DIMENSIONS}f", raw))
        except (ValueError, Base64Error, struct.error) as error:
            raise RetrievalAPIError("Base64 向量格式或維度不符") from error
    if not isinstance(value, list) or not value or any(type(x) not in (float, int) or not math.isfinite(x) for x in value):
        raise RetrievalAPIError("向量格式不符")
    length = math.hypot(*value)
    if not length or not math.isfinite(length):
        raise RetrievalAPIError("向量長度無效")
    return [x / length for x in value]


def _indexed(rows, count, value):
    if not isinstance(rows, list) or len(rows) != count:
        raise RetrievalAPIError("API 回傳筆數不符")
    indexed = {}
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        if type(index) is not int or not 0 <= index < count or index in indexed or value not in row:
            raise RetrievalAPIError("API 回傳索引缺漏、重複或超出範圍")
        indexed[index] = row[value]
    return indexed


def _embeddings(payload, count):
    indexed = _indexed(payload.get("data"), count, "embedding")
    vectors = [_vector(indexed[index]) for index in range(count)]
    if len({len(vector) for vector in vectors}) != 1:
        raise RetrievalAPIError("同批次向量維度不一致")
    return vectors


def _document_batches(texts):
    """Pack up to five old-sized groups so existing float caches are addressable."""
    batch, size = [], 0
    for offset in range(0, len(texts), LEGACY_BATCH_SIZE):
        group = texts[offset:offset + LEGACY_BATCH_SIZE]
        group_size = sum(len(text.encode("utf-8")) for text in group)
        if batch and (len(batch) * LEGACY_BATCH_SIZE == EMBED_BATCH_SIZE or size + group_size > EMBED_BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(group)
        size += group_size
    if batch:
        yield batch


def _reranked(payload, count):
    scores = _indexed(payload.get("results"), count, "relevance_score")
    if any(type(score) not in (int, float) or not math.isfinite(score) for score in scores.values()):
        raise RetrievalAPIError("重排序分數格式不符")
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def _location(sentence):
    return {"section": sentence.section, "char_start": sentence.start, "char_end": sentence.end,
            "line": sentence.line, **({"block_id": sentence.block} if sentence.block else {}),
            **({"page": sentence.page} if sentence.page else {})}


def _duplicate_key(text):
    text = unicodedata.normalize("NFC", text.translate(_PRESENTATION)).casefold().strip()
    return " ".join(_FORMAT_BULLET.sub("", text).rstrip(".。").split())


def _contained(text, other):
    if text == other:
        return True
    # Limit containment to substantial contiguous wording. Keep similar
    # claims with different variables, negation, amounts, or extra findings.
    return len(text.split()) >= 5 and f" {text} " in f" {other} "


def _pick_passages(source, sentences, ranked, locations):
    covered = set()
    passages = []
    selected_keys = []
    keys = {}

    def key(index):
        if index not in keys:
            keys[index] = _duplicate_key(sentences[index].search_text)
        return keys[index]

    for index in ranked:
        if index in covered:
            continue
        if any(_contained(key(index), old) for group in selected_keys for old in group):
            continue
        middle = sentences[index]
        neighbors = [n for n in range(max(0, index - 1), min(len(sentences), index + 2))
                     if n != index and n not in covered and sentences[n].paragraph == middle.paragraph
                     and not any(_contained(key(n), old) for group in selected_keys for old in group)]
        left, right = index, index
        for n in neighbors:
            first, last = min(left, n), max(right, n)
            if sentences[last].end - sentences[first].start <= MAX_CONTEXT_CHARS:
                left, right = first, last
        start, end = sentences[left].start, sentences[right].end
        text, parts = passage_text(source, start, end)
        if not text:
            continue
        group = [key(n) for n in range(left, right + 1)]
        # When a later passage contains every sentence of an earlier one,
        # retain the fuller passage in the slot already earned by that evidence.
        replaces = [slot for slot, old in enumerate(selected_keys)
                    if all(any(_contained(fragment, item) for item in group) for fragment in old)]
        covered.update(range(left, right + 1))
        passage = {**locations[index], "text": text, "context_char_start": start,
                   "context_char_end": end}
        if len(parts) > 1:
            passage["source_spans"] = [{"char_start": a, "char_end": b} for a, b in parts]
        if replaces:
            slot = replaces[0]
            passages[slot], selected_keys[slot] = passage, group
            for duplicate in reversed(replaces[1:]):
                del passages[duplicate]
                del selected_keys[duplicate]
        else:
            passages.append(passage)
            selected_keys.append(group)
        if len(passages) == TOP_PASSAGES:
            break
    return tuple(passages)


class HybridRetriever:
    def __init__(self, transport, cache: RetrievalCache | None = None, *, simulated=False):
        self.transport = transport
        self.cache = cache if cache is not None else RetrievalCache()
        self.simulated = simulated

    def _request(self, endpoint, body, validate, stage, result, scope, audit, *, legacy_groups=()):
        namespace = [_API_CACHE_VERSION, self.simulated, stage, scope]
        key = _digest([*namespace, body])
        migrated = False

        def create():
            nonlocal migrated
            missing = []
            groups = []
            for group in legacy_groups:
                legacy_body = {**body, "input": group, "encoding_format": "float"}
                cached = self.cache.peek(_digest([*namespace, legacy_body]))
                groups.append(cached)
                if cached is None:
                    missing.extend(group)
            if legacy_groups and not missing:
                migrated = True
                return list(chain.from_iterable(groups))

            request_body = {**body, "input": missing} if legacy_groups else body
            started = time.monotonic()
            response = self.transport(endpoint, request_body)
            usage = response.payload.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            report = {**response.audit, "provider": response.payload.get("provider"), "stage": stage,
                      "elapsed_seconds": response.audit.get("elapsed_seconds", time.monotonic() - started)}
            unit = usage.get("search_units" if stage == "rerank" else "prompt_tokens")
            if report.get("cost_usd") is None and type(unit) is int and unit >= 0 and not self.simulated:
                report["estimated_cost_usd"] = unit * (.002 if stage == "rerank" else .00000002)
            error = response.error
            try:
                if error:
                    raise RetrievalAPIError(error)
                if legacy_groups:
                    fetched = iter(_embeddings(response.payload, len(missing)))
                    vectors = []
                    for group, cached in zip(legacy_groups, groups):
                        if cached is None:
                            vectors.extend(next(fetched) for _ in group)
                        else:
                            vectors.extend(cached)
                    return vectors
                return validate(response.payload)
            except RetrievalAPIError as failure:
                report["error"] = str(failure)
                raise
            finally:
                result.api_calls.append(report)
                if audit:
                    audit(report)

        value, hit = self.cache.get_or_create(key, create, vectors=bool(legacy_groups))
        return value, hit or migrated

    def _embed(self, texts, result, scope, audit, *, stage, legacy_groups=()):
        encoding = "base64" if legacy_groups else "float"
        return self._request(
            EMBED_URL, {"model": EMBED_MODEL, "input": texts, "encoding_format": encoding, "provider": _ROUTING},
            lambda payload: _embeddings(payload, len(texts)), stage, result, scope, audit,
            legacy_groups=legacy_groups,
        )

    def retrieve(self, claim: str, source: str, *, title: str = "", scope: str = "",
                 audit: Callable[[dict], None] | None = None) -> HybridResult:
        started = time.monotonic()
        result = HybridResult()
        result.details["simulated"] = self.simulated
        stage = "parse"
        try:
            if not claim.strip() or not source.strip() or len(source) > 8_000_000:
                result.note = "引用句或全文缺少內容，或全文超出檢索大小上限"
                return result
            sentences = source_sentences(source, title=title)
            result.timing["hybrid_parse_seconds"] = time.monotonic() - started
            result.details.update(source_sha256=sha256(source.encode()).hexdigest(), sentences=len(sentences))
            if not sentences:
                result.note = "清理後沒有可檢索的全文候選"
                return result
            # Both rankers use the same unique sentence pool. Locations remain in the source order.
            unique = {}
            for index, sentence in enumerate(sentences):
                unique.setdefault(_duplicate_key(sentence.search_text), index)
            pool = list(unique.values())
            texts = [sentences[index].search_text for index in pool]
            quotes = tuple(dict.fromkeys(filter(None, map(_normalize_quote, _QUOTED.findall(claim)))))
            lexical = _rank_keyword_passages(extract_keywords(claim), quotes,
                                             [(sentences[index].section, sentences[index].search_text)
                                              for index in pool])
            keyword = [index for index, _ in lexical[:TOP_KEYWORD]]
            exact = {index for index, passage in lexical if passage.exact_quote}
            searchable = _normalize_quote(" ".join(texts)) if quotes else ""
            result.details["unmatched_quotes"] = [quote for quote in quotes if quote not in searchable]
            result.details["unique_sentences"] = len(pool)

            stage = "document_embedding"
            phase = time.monotonic()
            vectors = []
            hits = 0
            batches = list(_document_batches(texts))
            for groups in batches:
                batch, hit = self._embed(list(chain.from_iterable(groups)), result, scope, audit,
                                         stage=stage, legacy_groups=groups)
                hits += hit
                vectors.extend(batch)
            result.timing["hybrid_document_embedding_seconds"] = time.monotonic() - phase
            result.cache_hits["document_embeddings"] = hits == len(batches)
            result.details.update(document_embedding_batches=len(batches), document_embedding_cache_hits=hits)

            stage = "query_embedding"
            phase = time.monotonic()
            # Restrict the payload without rewriting the original citation in the evidence record.
            query = claim.strip()[:MAX_CONTEXT_CHARS]
            result.details["query_truncated"] = len(query) < len(claim.strip())
            query_vectors, hit = self._embed([query], result, scope, audit, stage=stage)
            result.cache_hits["query_embedding"] = hit
            query_vector = query_vectors[0]
            if any(len(vector) != len(query_vector) for vector in vectors):
                raise RetrievalAPIError("文件及查詢的向量維度不同")
            semantic = sorted(range(len(pool)),
                              key=lambda index: -sum(x * y for x, y in zip(vectors[index], query_vector)))[:TOP_SEMANTIC]
            result.timing["hybrid_semantic_search_seconds"] = time.monotonic() - phase
            union = list(dict.fromkeys([*keyword, *semantic]))

            stage = "rerank"
            phase = time.monotonic()
            rank, hit = self._request(
                RERANK_URL, {"model": RERANK_MODEL, "query": query, "documents": [texts[i] for i in union],
                             "top_n": len(union), "provider": _ROUTING},
                lambda payload: _reranked(payload, len(union)), stage, result, scope, audit,
            )
            result.timing["hybrid_rerank_seconds"] = time.monotonic() - phase
            result.cache_hits["rerank"] = hit
            keyword_ranks = {index: rank for rank, index in enumerate(keyword, 1)}
            semantic_ranks = {index: rank for rank, index in enumerate(semantic, 1)}
            ranked = [union[index] for index, _ in rank]
            locations = {
                pool[index]: {**_location(sentences[pool[index]]), "keyword_rank": keyword_ranks.get(index),
                              "semantic_rank": semantic_ranks.get(index), "rerank_rank": position,
                              "rerank_score": score, "exact_quote": index in exact}
                for position, ((_, score), index) in enumerate(zip(rank, ranked), start=1)
            }
            result.details.update(keyword_candidates=len(keyword), semantic_candidates=len(semantic),
                                  rerank_candidates=list(locations.values()))
            ordered = sorted(ranked, key=lambda index: index not in exact)
            result.locations = _pick_passages(source, sentences, [pool[index] for index in ordered], locations)
            result.text = "\n\n".join(passage["text"] for passage in result.locations)
            result.status = "hybrid_found"
        except (RetrievalAPIError, OSError, sqlite3.Error) as error:
            result.status = "hybrid_retrieval_error"
            result.note = f"全文混合檢索失敗（{stage}）：{error}"
        finally:
            result.timing["hybrid_retrieval_seconds"] = time.monotonic() - started
        return result


def simulated_retrieval_transport(endpoint, body):
    """Deterministic offline stub used by the existing Lab demonstration."""
    tokens = set(extract_keywords(body.get("query", "")))
    if endpoint == EMBED_URL:
        data = []
        for index, text in enumerate(body["input"]):
            vector = [0.0] * 32
            for word in extract_keywords(text) or (text,):
                vector[int(_digest(word)[:8], 16) % len(vector)] += 1
            data.append({"index": index, "embedding": vector})
        payload = {"data": data}
    else:
        payload = {"results": [{"index": index, "relevance_score": len(tokens & set(extract_keywords(text)))}
                               for index, text in enumerate(body["documents"])]}
    return ApiResponse(payload, {"trace_id": _digest(body), "requested_model": body["model"],
                                 "cost_basis": "simulated", "cost_usd": None})
