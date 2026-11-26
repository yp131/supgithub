"""Compose the first Markdown → RAG → DeepSeek path."""

import os
from pathlib import Path

from app.providers.deepseek import DeepSeekProvider
from app.providers.deepseek_protocol import BASE_URL, DEFAULT_MODEL
from app.rag.citations import SourceLinks
from app.rag.embeddings import LocalBge
from app.rag.index import KnowledgeIndex
from app.services.chat import ChatService
from app.services.memory import ConversationMemory


DEFAULT_THRESHOLD = 0.63


def knowledge_path(project: Path) -> Path:
    return project / "data" / "rag" / "knowledge.sqlite3"


def load_index(project: Path) -> KnowledgeIndex:
    path = knowledge_path(project)
    index = KnowledgeIndex(path, LocalBge(path.parent / "models"))
    index.seed_sample(project / "sample_data" / "员工手册.md")
    return index


def load_chat(index: KnowledgeIndex, app_secret: str, port: int) -> ChatService:
    provider = DeepSeekProvider(
        os.getenv("DEEPSEEK_BASE_URL") or BASE_URL, os.getenv("DEEPSEEK_MODEL") or DEFAULT_MODEL,
        os.getenv("DEEPSEEK_API_KEY") or "",
    )
    threshold = float(os.getenv("RAG_SCORE_THRESHOLD") or DEFAULT_THRESHOLD)
    if not 0 < threshold < 1:
        raise ValueError("invalid_rag_score_threshold")
    links = SourceLinks(
        os.getenv("PUBLIC_BASE_URL") or f"http://127.0.0.1:{port}", app_secret.encode(),
    )
    return ChatService(index, ConversationMemory(index.path), provider, links, threshold=threshold)
