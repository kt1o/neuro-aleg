"""Мини-клиент Telegram Bot API (long polling, без сторонних фреймворков)."""
import asyncio
import logging
from pathlib import Path

import httpx

log = logging.getLogger("tg")


class TGError(Exception):
    pass


class TG:
    def __init__(self, token, proxy=""):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.fbase = f"https://api.telegram.org/file/bot{token}/"
        self.http = httpx.AsyncClient(proxy=proxy or None, timeout=httpx.Timeout(75, connect=20))

    async def call(self, method, **params):
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(5):
            try:
                r = await self.http.post(self.base + method, json=params)
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                if attempt == 4:
                    raise TGError(f"{method}: сеть недоступна ({e})")
                await asyncio.sleep(2 + attempt * 3)
                continue
            if data.get("ok"):
                return data["result"]
            if data.get("error_code") == 429:
                wait = (data.get("parameters") or {}).get("retry_after", 5)
                log.warning("Telegram просит подождать %s сек", wait)
                await asyncio.sleep(wait + 1)
                continue
            raise TGError(f"{method}: {data.get('description')}")
        raise TGError(f"{method}: не получилось после нескольких попыток")

    async def download(self, file_id, dest_dir):
        f = await self.call("getFile", file_id=file_id)
        r = await self.http.get(self.fbase + f["file_path"])
        r.raise_for_status()
        path = Path(dest_dir) / Path(f["file_path"]).name
        path.write_bytes(r.content)
        return path

    async def close(self):
        await self.http.aclose()
