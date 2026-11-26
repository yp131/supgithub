"""Local CPU embeddings for Chinese retrieval."""

import math
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Protocol


MODEL = "BAAI/bge-small-zh-v1.5"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


class EmbeddingProvider(Protocol):
    dimensions: int
    signature: str

    def embed(self, texts: Sequence[str], *, query: bool = False) -> list[tuple[float, ...]]: ...


def normalize(values: Iterable[float], dimensions: int) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    if len(vector) != dimensions or not all(math.isfinite(value) for value in vector):
        raise ValueError("invalid_embedding_dimensions_or_values")
    norm = math.sqrt(math.fsum(value * value for value in vector))
    if not norm or not math.isfinite(norm):
        raise ValueError("invalid_embedding_norm")
    return tuple(value / norm for value in vector)


class LocalBge:
    dimensions = 512
    signature = f"{MODEL}/512/query-prefix-v1"

    def __init__(self, cache: Path):
        from fastembed import TextEmbedding

        self.model = TextEmbedding(model_name=MODEL, cache_dir=str(cache), threads=2)
        if len(self.embed(["员工每年有几天年假？"], query=True)) != 1:
            raise ValueError("embedding_startup_probe_failed")

    def embed(self, texts: Sequence[str], *, query: bool = False) -> list[tuple[float, ...]]:
        inputs = [QUERY_PREFIX + text if query else text for text in texts]
        if not inputs:
            return []
        vectors = [normalize(vector, self.dimensions) for vector in self.model.embed(inputs, batch_size=16)]
        if len(vectors) != len(inputs):
            raise ValueError("invalid_embedding_count")
        return vectors
