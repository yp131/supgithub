import asyncio
import logging
import os
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread

from dingtalk_stream import Credential

from dingtalk_adapter.inbox import Inbox, single_worker
from dingtalk_adapter.reply import DingTalkReply
from dingtalk_adapter.stream import XiaosuStreamClient
from dingtalk_adapter.worker import InboxWorker


logger = logging.getLogger(__name__)


@contextmanager
def preview_server(app, port: int):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False))
    thread = Thread(target=server.run, name="source-preview")
    thread.start()
    try:
        deadline = time.monotonic() + 4
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError("source_preview_start_failed")
        yield
    finally:
        server.should_exit = True
        thread.join()


def run_worker(client: XiaosuStreamClient, worker: InboxWorker) -> None:
    stop = Event()
    thread = Thread(target=lambda: asyncio.run(worker.run(stop)), name="dingtalk-inbox")
    thread.start()
    try:
        logger.info("正在连接钉钉 Stream，连接后可在测试群里 @小苏 ping。")
        asyncio.run(client.run_stream())
    except KeyboardInterrupt:
        logger.info("stream_stopping")
    finally:
        stop.set()
        thread.join()


def main() -> None:
    app_key = os.environ.get("DINGTALK_APP_KEY")
    app_secret = os.environ.get("DINGTALK_APP_SECRET")
    if not app_key or not app_secret:
        raise SystemExit("请在本机设置 DINGTALK_APP_KEY 和 DINGTALK_APP_SECRET。")

    project = Path(__file__).resolve().parent
    log_dir = project / "logs"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_dir / "xiaosu.log", encoding="utf-8"),
        ],
    )
    data_dir = Path(os.environ.get("DINGTALK_INBOX_DIR") or project / "data" / "dingtalk")
    scope = sha256(app_key.encode("utf-8")).hexdigest()
    db_path = data_dir / f"dingtalk-inbox-{scope}.sqlite3"
    with single_worker(db_path):
        inbox = Inbox(db_path)
        resumed, unknown = inbox.recover()
        logger.info("inbox_recovered pending=%s send_unknown=%s", resumed, unknown)
        client = XiaosuStreamClient(Credential(app_key, app_secret), inbox)
        mode = os.getenv("XIAOSU_CHAT_MODE") or "rag"
        sender = DingTalkReply()
        if mode == "echo":
            run_worker(client, InboxWorker(inbox, sender))
            return
        if mode != "rag":
            raise SystemExit("XIAOSU_CHAT_MODE 只支持 rag 或 echo。")

        from app.api.sources import source_app
        from app.bootstrap import load_chat, load_index
        from dingtalk_adapter.card import DingTalkCards
        from dingtalk_adapter.rag_reply import RagReply

        port = int(os.getenv("SOURCE_PREVIEW_PORT") or 8765)
        index = load_index(project)
        chat = load_chat(index, app_secret, port)
        template_id = os.getenv("DINGTALK_CARD_TEMPLATE_ID")
        cards = DingTalkCards(app_key, app_secret, template_id) if template_id else None
        worker = InboxWorker(inbox, sender, stream_processor=RagReply(chat, cards), process_timeout=35)
        logger.info("rag_ready dimensions=%s card_stream=%s", index.embedder.dimensions, cards is not None)
        with preview_server(source_app(index, chat.links), port):
            run_worker(client, worker)


if __name__ == "__main__":
    main()
