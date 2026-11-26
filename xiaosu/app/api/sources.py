"""Read-only source preview. The only public data is the signed excerpt."""

import re
from html import escape

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from app.rag.citations import Citation, SourceLinks
from app.rag.index import KnowledgeIndex


def source_app(index: KnowledgeIndex, links: SourceLinks) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/sources/{chunk_id}", response_class=HTMLResponse)
    def preview(chunk_id: str, expires: int, sig: str) -> HTMLResponse:
        if not re.fullmatch(r"[0-9a-f]{32}", chunk_id) or not links.allowed(chunk_id, expires, sig):
            raise HTTPException(404, "引用不存在或已失效")
        item = index.preview(chunk_id)
        if item is None:
            raise HTTPException(404, "引用不存在或已失效")
        source, markdown = item
        paragraph = source.paragraph
        label = escape(Citation(source, "").label)
        passage = escape(markdown[paragraph.start:paragraph.end])
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{label}</title><h1>{label}</h1>"
            "<style>body{font:17px/1.65 system-ui;margin:2rem auto;padding:0 1rem;max-width:46rem}"
            "pre{white-space:pre-wrap;font:inherit}mark{background:#ffedb4}</style>"
            f"<pre><mark id='passage'>{passage}</mark></pre></html>",
            headers={
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            },
        )

    return app
