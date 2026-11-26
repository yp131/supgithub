"""Signed links and labels derived from stored evidence."""

import hmac
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from .index import Source


@dataclass(frozen=True)
class Citation:
    source: Source
    url: str

    @property
    def label(self) -> str:
        part = self.source.paragraph
        lines = str(part.first_line) if part.first_line == part.last_line else f"{part.first_line}–{part.last_line}"
        prefix = "提取文本第" if self.source.name.lower().endswith(".docx") else "第"
        return f"{self.source.name} · {part.heading or '正文'} · {prefix} {lines} 行"


class SourceLinks:
    def __init__(self, base_url: str, secret: bytes, *, clock=time.time, ttl: int = 3600):
        parsed = urlsplit(base_url)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))
            or not secret
        ):
            raise ValueError("invalid_source_link_settings")
        self.base = base_url.rstrip("/")
        signing_context = b"xiaosu/source-preview/v2\0" + self.base.encode()
        self.secret = hmac.digest(secret, signing_context, "sha256")
        self.clock = clock
        self.ttl = ttl

    def _sign(self, chunk_id: str, expires: int) -> str:
        return hmac.digest(self.secret, f"{chunk_id}:{expires}".encode(), "sha256").hex()

    def citation(self, source: Source) -> Citation:
        expires = int(self.clock()) + self.ttl
        query = urlencode({"expires": expires, "sig": self._sign(source.chunk_id, expires)})
        return Citation(source, f"{self.base}/sources/{source.chunk_id}?{query}#passage")

    def allowed(self, chunk_id: str, expires: int, sig: str) -> bool:
        return (
            int(self.clock()) < expires <= int(self.clock()) + self.ttl
            and len(sig) == 64 and sig.isascii()
            and hmac.compare_digest(sig, self._sign(chunk_id, expires))
        )
