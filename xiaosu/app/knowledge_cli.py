"""Import, list, remove, and query knowledge documents."""

import argparse
import asyncio
import json
import os
import sys
from contextlib import aclosing
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from app.bootstrap import knowledge_path, load_chat, load_index
from app.rag.index import list_documents
from app.rag.ingest import DocumentImportError
from app.services.chat import AnswerComplete, ChatRequest, ChatService
from app.services.memory import ConversationKey


async def ask(service: ChatService, text: str) -> int:
    request = ChatRequest(uuid4().hex, ConversationKey("local", "cli", "local"), text)
    deltas = 0
    async with aclosing(service.stream(request)) as events:
        async for event in events:
            if isinstance(event, AnswerComplete):
                result = event.result
                print(json.dumps({
                    "request_id": request.request_id, "status": result.status, "text": result.text,
                    "citations": [citation.label for citation in result.citations],
                    "usage": result.usage, "answer_deltas": deltas,
                }, ensure_ascii=False))
                return 0 if result.status in ("answered", "refused") else 1
            deltas += 1
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("upsert").add_argument("file", type=Path)
    commands.add_parser("list")
    commands.add_parser("delete").add_argument("name")
    commands.add_parser("ask").add_argument("text")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[1]
    if args.command == "list":
        documents = list_documents(knowledge_path(project))
        print(json.dumps([asdict(document) for document in documents], ensure_ascii=False))
        return 0
    try:
        index = load_index(project)
        if args.command == "upsert":
            result = index.upsert_file(args.file)
            print(json.dumps(asdict(result), ensure_ascii=False))
            return 0
        if args.command == "delete":
            print(json.dumps({"deleted": index.delete(args.name)}, ensure_ascii=False))
            return 0
        secret = os.getenv("DINGTALK_APP_SECRET") or ""
        port = int(os.getenv("SOURCE_PREVIEW_PORT") or 8765)
        return asyncio.run(ask(load_chat(index, secret, port), args.text))
    except DocumentImportError as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
