import argparse
import asyncio
import logging
import os
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from urllib.parse import urlsplit

import uvicorn

from app import create_app


log = logging.getLogger("uvicorn.error")


def notify_b(url: str, token: str | None) -> None:
    target = urlsplit(url)
    connection_type = HTTPSConnection if target.scheme == "https" else HTTPConnection
    connection = connection_type(target.hostname, target.port, timeout=4)
    path = target.path or "/"
    if target.query:
        path = f"{path}?{target.query}"
    headers = {"X-B-Internal-Token": token} if token else {}
    try:
        connection.request("POST", path, headers=headers)
        with connection.getresponse() as response:
            status = response.status
        if status == 202:
            log.info("B 已接受補送通知")
        else:
            log.warning("B 未接受補送通知（HTTP %d）", status)
    except (OSError, HTTPException):
        log.warning("無法通知 B 補送，A 繼續提供服務")
    finally:
        connection.close()


class EventServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, resync_url: str, token: str | None):
        super().__init__(config)
        self.resync_url = resync_url
        self.token = token
        self.resync_task: asyncio.Task | None = None

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        # 等 Uvicorn 建好監聽 socket，B 收到通知後才連得回 A。
        if self.started and self.resync_url:
            self.resync_task = asyncio.create_task(
                asyncio.to_thread(notify_b, self.resync_url, self.token)
            )


def main():
    parser = argparse.ArgumentParser(description="啟動 A，並在可接收事件後通知 B 補送。")
    parser.add_argument("--host", default="127.0.0.1", help="A 的監聽位址")
    parser.add_argument("--port", type=int, default=8001, help="A 的監聽連接埠")
    args = parser.parse_args()

    resync_url = os.environ.get("B_EVENT_RESYNC_URL", "")
    if resync_url:
        try:
            target = urlsplit(resync_url)
            valid_url = (
                target.scheme in {"http", "https"} and target.hostname
                and target.port != 0 and target.username is None and not target.fragment
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            parser.error("B_EVENT_RESYNC_URL 必須是有效的 HTTP 或 HTTPS URL，且不能含帳密或片段")
        if not os.environ.get("A_EVENTS_DB"):
            parser.error("設定 B_EVENT_RESYNC_URL 時也要設定 A_EVENTS_DB")

    # 先完成事件 SQLite 初始化，再交給 Uvicorn 開始監聽。
    config = uvicorn.Config(create_app(), host=args.host, port=args.port)
    try:
        EventServer(config, resync_url, os.environ.get("B_INTERNAL_TOKEN")).run()
    except KeyboardInterrupt:
        # Uvicorn 完成關閉後會重新傳遞 Ctrl+C，在程式入口處結束執行。
        pass


if __name__ == "__main__":
    main()
