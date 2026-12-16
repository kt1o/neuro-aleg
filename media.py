"""Голосовые, кружки, фото и видео → текст.
Речь распознаётся локально (faster-whisper, бесплатно), картинка — через DeepSeek vision."""
import asyncio
import base64
import io
import logging
import tempfile

import av
from PIL import Image

import ai
import config as C

log = logging.getLogger("media")
BOT_FILE_LIMIT = 20 * 1024 * 1024  # Bot API отдаёт файлы до 20 МБ


def media_of(m):
    """Достаёт из сообщения Bot API описание вложения (или None)."""
    if "voice" in m:
        v = m["voice"]
        return {"kind": "voice", "file_id": v["file_id"], "duration": v.get("duration", 0), "size": v.get("file_size", 0)}
    if "video_note" in m:
        v = m["video_note"]
        return {"kind": "video_note", "file_id": v["file_id"], "duration": v.get("duration", 0), "size": v.get("file_size", 0)}
    if "video" in m:
        v = m["video"]
        return {"kind": "video", "file_id": v["file_id"], "duration": v.get("duration", 0), "size": v.get("file_size", 0)}
    if "photo" in m:
        p = m["photo"][-1]
        return {"kind": "photo", "file_id": p["file_id"], "size": p.get("file_size", 0)}
    if "sticker" in m:
        return {"kind": "sticker", "emoji": m["sticker"].get("emoji", "")}
    if "animation" in m:
        return {"kind": "gif"}
    if "audio" in m:
        return {"kind": "audio", "name": m["audio"].get("title") or m["audio"].get("file_name", "")}
    if "document" in m:
        d = m["document"]
        if (d.get("mime_type") or "").startswith("image/"):
            return {"kind": "photo", "file_id": d["file_id"], "size": d.get("file_size", 0)}
        return {"kind": "file", "name": d.get("file_name", "")}
    if "location" in m:
        return {"kind": "geo"}
    if "poll" in m:
        return {"kind": "poll", "name": m["poll"].get("question", "")}
    if "contact" in m:
        return {"kind": "contact"}
    return None


def placeholder(media):
    if not media:
        return ""
    k = media["kind"]
    simple = {"voice": "[голосовое]", "video_note": "[кружок]", "video": "[видео]", "photo": "[фото]",
              "gif": "[гифка]", "geo": "[геопозиция]", "contact": "[контакт]"}
    if k in simple:
        return simple[k]
    if k == "sticker":
        return f"[стикер {media.get('emoji', '')}]".replace(" ]", "]")
    if k == "audio":
        return f"[аудио {media.get('name', '')}]".replace(" ]", "]")
    if k == "file":
        return f"[файл {media.get('name', '')}]".replace(" ]", "]")
    if k == "poll":
        return f"[опрос: {media.get('name', '')}]"
    return ""


def _to_jpeg_b64(img, size=512):
    img = img.convert("RGB")
    img.thumbnail((size, size))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode()


def extract_frames(path, n=4):
    """Берёт n кадров равномерно по всему видео."""
    thumbs = []
    with av.open(str(path)) as container:
        if not container.streams.video:
            return []
        stream = container.streams.video[0]
        step = max(1, int(float(stream.average_rate or 25)))  # примерно кадр в секунду
        for i, frame in enumerate(container.decode(stream)):
            if i % step == 0:
                img = frame.to_image()
                img.thumbnail((512, 512))
                thumbs.append(img)
                if len(thumbs) >= 600:
                    break
    if len(thumbs) <= n:
        picked = thumbs
    else:
        picked = [thumbs[round(k * (len(thumbs) - 1) / (n - 1))] for k in range(n)]
    return [_to_jpeg_b64(im) for im in picked]


def decode_audio(path, sr=16000):
    """Звук из файла → mono float32 16 кГц (numpy). None, если звуковой дорожки нет."""
    import numpy as np

    chunks = []
    with av.open(str(path)) as container:
        if not container.streams.audio:
            return None
        resampler = av.AudioResampler(format="s16", layout="mono", rate=sr)
        for frame in container.decode(container.streams.audio[0]):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return None
    return np.concatenate(chunks).astype(np.float32) / 32768.0


class MediaProcessor:
    def __init__(self, tg):
        self.tg = tg
        self._whisper = None
        self._lock = asyncio.Lock()

    def _load_whisper(self):
        if self._whisper is None:
            from faster_whisper import WhisperModel

            log.info("Загружаю Whisper '%s' (в первый раз скачается модель)...", C.WHISPER_MODEL)
            compute = "int8" if C.WHISPER_DEVICE == "cpu" else "float16"
            self._whisper = WhisperModel(C.WHISPER_MODEL, device=C.WHISPER_DEVICE, compute_type=compute)
        return self._whisper

    def _transcribe_file(self, path):
        audio = decode_audio(path)  # декодируем сами — встроенный декодер faster-whisper ломается на новых PyAV
        if audio is None or len(audio) < 1600:
            return ""
        segments, _ = self._load_whisper().transcribe(
            audio, language=C.WHISPER_LANG or None, vad_filter=True, beam_size=5)
        return " ".join(s.text.strip() for s in segments).strip()

    async def _transcribe(self, path):
        async with self._lock:
            return await asyncio.to_thread(self._transcribe_file, path)

    async def describe(self, entry):
        """Текстовое описание вложения. Ошибки складываются в entry['err']."""
        media = entry.get("media")
        self._errors = []
        try:
            text = await self._describe(media, entry.get("text", ""))
        except Exception as e:
            log.warning("Не смог обработать %s: %s", media and media.get("kind"), e)
            self._errors.append(f"скачать/открыть: {type(e).__name__}: {e}")
            text = placeholder(media)
        entry["err"] = "; ".join(self._errors) or None
        return text

    def _fail(self, what, e):
        log.warning("%s: %s: %s", what, type(e).__name__, e)
        self._errors.append(f"{what}: {type(e).__name__}: {str(e)[:300]}")

    async def _safe_transcribe(self, path):
        try:
            return await self._transcribe(path)
        except Exception as e:
            self._fail("распознавание речи", e)
            return ""

    async def _describe(self, media, caption):
        if not media or "file_id" not in media:
            return placeholder(media)
        k = media["kind"]
        if media.get("size", 0) > BOT_FILE_LIMIT:
            return placeholder(media)[:-1] + ", большое — не открывал]"

        if k == "voice":
            if media.get("duration", 0) > C.MAX_MEDIA_SEC:
                return "[длинное голосовое, не слушал]"
            with tempfile.TemporaryDirectory() as td:
                path = await self.tg.download(media["file_id"], td)
                text = await self._safe_transcribe(path)
            if text:
                return f"[голосовое: «{text}»]"
            return "[голосовое]" if self._errors else "[голосовое, ничего не разобрать]"

        if k in ("video_note", "video"):
            name = "кружок" if k == "video_note" else "видео"
            if media.get("duration", 0) > C.MAX_MEDIA_SEC:
                return f"[{name}, длинное — не смотрел]"
            with tempfile.TemporaryDirectory() as td:
                path = await self.tg.download(media["file_id"], td)
                speech = await self._safe_transcribe(path)
                visual = ""
                if C.VISION_ENABLED:
                    try:
                        frames = await asyncio.to_thread(extract_frames, path, 4)
                        if frames:
                            visual = await ai.describe_visual(frames, name, speech, caption)
                    except Exception as e:
                        self._fail("просмотр кадров", e)
            parts = ([f"видно: {visual}"] if visual else []) + (
                [f"говорит: «{speech}»"] if speech else ([] if self._errors else ["без слов"]))
            return f"[{name}: {'; '.join(parts)}]" if parts else f"[{name}]"

        if k == "photo":
            if not C.VISION_ENABLED:
                return "[фото]"
            with tempfile.TemporaryDirectory() as td:
                path = await self.tg.download(media["file_id"], td)
                img = Image.open(path)
                img.load()
            try:
                visual = await ai.describe_visual([_to_jpeg_b64(img, 1024)], "фото", caption=caption)
            except Exception as e:
                self._fail("просмотр фото", e)
                return "[фото]"
            return f"[фото: {visual}]"

        return placeholder(media)
