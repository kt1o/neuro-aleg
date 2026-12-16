"""Запросы к DeepSeek (OpenAI-совместимый API)."""
import logging

from openai import AsyncOpenAI

import config as C

log = logging.getLogger("ai")
_client = None


def client():
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=C.DEEPSEEK_API_KEY, base_url=C.DEEPSEEK_BASE_URL, timeout=180)
    return _client


def _content(r, what):
    """Текст ответа. Модель может «думать» перед ответом — если мысли съели лимит, content пустой."""
    ch = r.choices[0]
    text = (ch.message.content or "").strip()
    if not text:
        reasoning = (getattr(ch.message, "reasoning_content", None) or "").strip()
        log.warning("%s: пустой ответ модели (finish_reason=%s, размышления: %d симв.)",
                    what, ch.finish_reason, len(reasoning))
    return text


async def describe_visual(images_b64, kind, transcript="", caption=""):
    """Короткое описание того, что видно на кружке/фото/видео."""
    prompt = (
        f"Мне в Telegram прислали {kind}. Опиши в 1–3 коротких предложениях по-русски, что на нём видно: "
        "кто/что в кадре, где находится, что делает, эмоции, заметные детали, текст в кадре. Без вступлений."
    )
    if transcript:
        prompt += f"\nЧто говорят (расшифровка звука): «{transcript}»"
    if caption:
        prompt += f"\nПодпись: «{caption}»"
    content = [{"type": "text", "text": prompt}] + [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images_b64
    ]
    r = await client().chat.completions.create(
        model=C.VISION_MODEL,
        messages=[{"role": "user", "content": content}],
        temperature=0.3,
        max_tokens=4000,  # с запасом: часть уходит на «размышления» модели
    )
    return _content(r, "описание картинки")


async def generate(system, messages, max_tokens=600, temperature=None):
    r = await client().chat.completions.create(
        model=C.DEEPSEEK_MODEL,
        messages=[{"role": "system", "content": system}] + messages,
        temperature=C.TEMPERATURE if temperature is None else temperature,
        max_tokens=max(4000, max_tokens),  # длину регулирует промпт, лимит — только защита
    )
    return _content(r, "ответ")
