"""
Разбирает экспорт Telegram (Telegram Desktop → Экспорт данных → формат JSON)
и готовит всё, чтобы бот писал как ты:
  data/examples.jsonl     — реальные ситуации «мне написали → я ответил»
  data/style_stats.txt    — статистика манеры (длина, регистр, скобочки, эмодзи...)
  data/samples.json       — случайные твои сообщения как образцы
  data/style_profile.txt  — портрет стиля, который пишет DeepSeek (можно править руками)
  data/me.json            — твой id и имя
  data/chats/<id>.json    — последние сообщения каждого чата (бот через Bot API старую историю не видит)

Запуск:
  python prepare_style.py "C:\\Users\\...\\Telegram Desktop\\DataExport_2026-12-03"
  (можно указать несколько папок/файлов result.json, например экспорты отдельных чатов)

Флаги:
  --me 123456789     твой Telegram id (если не определится сам)
  --groups           брать ещё и группы (по умолчанию только личные чаты)
  --no-describe      не просить DeepSeek составлять портрет стиля
"""
import argparse
import json
import random
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import config as C  # noqa: E402

TURN_GAP_SEC = 30 * 60      # сообщения одного человека с паузой < 30 мин = одна «реплика»
CONTEXT_TURNS = 6           # сколько реплик контекста хранить на пример
MAX_EXAMPLES_PER_CHAT = 4000

MEDIA_LABELS = {
    "voice_message": "[голосовое]",
    "video_message": "[кружок]",
    "animation": "[гифка]",
    "video_file": "[видео]",
    "audio_file": "[аудио]",
}

EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF\U00002190-\U000021FF\u2764\u2763]"
)
WORD_RE = re.compile(r"[a-zа-яё]+", re.I)
STOP = set(
    "и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот "
    "от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять "
    "уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без "
    "будто чего раз тоже себе под будет ж тогда кто этот того потому этого какой совсем ним здесь этом один "
    "почти мой тем чтобы нее сейчас были куда зачем всех никогда можно при наконец два об другой хоть после "
    "над больше тот через эти нас про всего них какая много разве три эту моя впрочем хорошо свою этой перед "
    "иногда лучше чуть том нельзя такой им более всегда конечно всю между это the a to is".split()
)


def load_json(path: Path):
    if path.is_dir():
        cand = path / "result.json"
        if not cand.exists():
            found = list(path.rglob("result.json"))
            if not found:
                sys.exit(f"В папке {path} нет result.json. Экспорт должен быть в формате JSON.")
            cand = found[0]
        path = cand
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def iter_chats(data):
    if "chats" in data:
        yield from data["chats"].get("list", [])
    elif "messages" in data:
        yield data


def msg_text(m) -> str:
    t = m.get("text", "")
    if isinstance(t, list):
        t = "".join(p if isinstance(p, str) else p.get("text", "") for p in t)
    return (t or "").strip()


def media_label(m) -> str:
    mt = m.get("media_type")
    if mt == "sticker":
        return f"[стикер {m.get('sticker_emoji', '')}]".replace(" ]", "]")
    if mt in MEDIA_LABELS:
        return MEDIA_LABELS[mt]
    if "photo" in m:
        return "[фото]"
    if "poll" in m:
        return "[опрос]"
    if "location_information" in m:
        return "[геопозиция]"
    if "contact_information" in m:
        return "[контакт]"
    if "file" in m:
        return "[файл]"
    return ""


def render(m) -> str:
    parts = []
    if m.get("forwarded_from"):
        parts.append("[переслано]")
    lab = media_label(m)
    if lab:
        parts.append(lab)
    txt = msg_text(m)
    if txt:
        parts.append(txt)
    return " ".join(parts).strip()


def detect_me(datas, chats, forced):
    if forced:
        forced = str(forced)
        return forced if forced.startswith("user") else f"user{forced}"
    for d in datas:
        pi = d.get("personal_information") or {}
        if pi.get("user_id"):
            return f"user{pi['user_id']}"
    # кто встречается в наибольшем числе чатов — это ты
    presence = Counter()
    for ch in chats:
        ids = {m.get("from_id") for m in ch.get("messages", []) if m.get("from_id")}
        presence.update(ids)
    if not presence:
        sys.exit("Не нашёл сообщений в экспорте.")
    top = presence.most_common(2)
    if len(chats) >= 2 and (len(top) == 1 or top[0][1] > top[1][1]):
        return top[0][0]
    print("Не смог понять, какой id твой. Укажи его через --me. Кандидаты:")
    names = {}
    for ch in chats:
        for m in ch.get("messages", []):
            if m.get("from_id"):
                names[m["from_id"]] = m.get("from")
    for fid, _ in presence.most_common(10):
        print(f"  {fid.replace('user', '')}  —  {names.get(fid)}")
    sys.exit(1)


def build_turns(messages, me_id):
    turns = []
    for m in messages:
        if m.get("type") != "message" or not m.get("from_id"):
            continue
        text = render(m)
        if not text:
            continue
        is_me = m["from_id"] == me_id
        ts = int(m.get("date_unixtime") or 0)
        own_text = msg_text(m) if (is_me and not m.get("forwarded_from") and not media_label(m)) else ""
        if turns and turns[-1]["me"] == is_me and turns[-1]["from_id"] == m["from_id"] and ts - turns[-1]["t"] < TURN_GAP_SEC:
            turns[-1]["msgs"].append(text)
            if own_text:
                turns[-1]["own"].append(own_text)
            turns[-1]["t"] = ts
        else:
            turns.append({"me": is_me, "from_id": m["from_id"], "name": m.get("from") or "",
                          "msgs": [text], "own": [own_text] if own_text else [], "t": ts})
    return turns


def seed_history(ch, me_id, keep=60):
    """Кладёт последние сообщения чата в data/chats/<id>.json, не затирая то, что бот уже запомнил."""
    chats_dir = C.DATA / "chats"
    chats_dir.mkdir(exist_ok=True)
    new = []
    for m in ch.get("messages", []):
        if m.get("type") != "message" or not m.get("from_id"):
            continue
        text = render(m)
        if text:
            new.append({"id": m["id"], "out": m["from_id"] == me_id, "bot": False,
                        "date": int(m.get("date_unixtime") or 0), "text": text, "media": None, "desc": None, "fwd": False})
    new = new[-keep:]
    if not new:
        return
    path = chats_dir / f"{int(ch['id'])}.json"
    data = {"name": ch.get("name") or "", "messages": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    ids = {m["id"] for m in new}
    merged = sorted([m for m in data["messages"] if m["id"] not in ids] + new, key=lambda m: m["id"])
    data["messages"] = merged[-300:]
    data["name"] = data.get("name") or ch.get("name") or ""
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def compute_stats(my_msgs, turns_sizes):
    n = len(my_msgs)
    lens = [len(t) for t in my_msgs]
    first_alpha = [next((ch for ch in t if ch.isalpha()), "") for t in my_msgs]
    with_alpha = [c for c in first_alpha if c]
    lower_start = sum(c.islower() for c in with_alpha) / max(1, len(with_alpha))
    end_dot = sum(t.rstrip().endswith(".") and not t.rstrip().endswith("..") for t in my_msgs) / n
    end_q = sum(t.rstrip().endswith("?") for t in my_msgs) / n
    brackets = sum(")" in t and "(" not in t for t in my_msgs) / n
    sad = sum("((" in t for t in my_msgs) / n
    has_emoji = sum(bool(EMOJI_RE.search(t)) for t in my_msgs) / n
    emojis = Counter(e for t in my_msgs for e in EMOJI_RE.findall(t)).most_common(10)
    caps = sum(t.isupper() and len(t) > 3 for t in my_msgs) / n
    commas = sum("," in t for t in my_msgs) / n
    yo = sum("ё" in t.lower() for t in my_msgs)
    ye_words = sum(w in t.lower().split() for t in my_msgs for w in ("еще", "все", "щас", "че", "чё"))
    words = Counter(w for t in my_msgs for w in WORD_RE.findall(t.lower()) if w not in STOP and len(w) > 1)
    top_words = ", ".join(w for w, _ in words.most_common(60))
    pct = lambda x: f"{round(x * 100)}%"
    lines = [
        f"Проанализировано твоих сообщений: {n}",
        f"Длина сообщения: медиана {int(statistics.median(lens))} символов, среднее {int(statistics.mean(lens))}",
        f"Сообщений подряд за одну реплику: в среднем {statistics.mean(turns_sizes):.1f} (медиана {statistics.median(turns_sizes):g})",
        f"Начинаешь с маленькой буквы: {pct(lower_start)} сообщений",
        f"Ставишь точку в конце: {pct(end_dot)}; вопросительный знак: {pct(end_q)}",
        f"Запятые встречаются в {pct(commas)} сообщений",
        f"Скобочки-улыбки «)»: {pct(brackets)}; грустные «((»: {pct(sad)}",
        f"Эмодзи есть в {pct(has_emoji)} сообщений" + (f"; любимые: {' '.join(e for e, _ in emojis)}" if emojis else ""),
        f"Капсом целиком: {pct(caps)}",
        f"Буква «ё»: {'используешь' if yo > n * 0.01 else 'почти не используешь'}",
        f"Частые слова: {top_words}",
    ]
    return "\n".join(lines)


def describe_style(my_msgs, examples, name):
    from openai import OpenAI

    client = OpenAI(api_key=C.DEEPSEEK_API_KEY, base_url=C.DEEPSEEK_BASE_URL)
    sample = random.sample(my_msgs, min(500, len(my_msgs)))
    dialogs = random.sample(examples, min(40, len(examples)))
    dlg_txt = "\n\n".join(format_example(e) for e in dialogs)
    prompt = (
        f"Это мои собственные сообщения из моих переписок в Telegram (я — {name or 'автор'}), "
        "а потом несколько диалогов с моими ответами. Я делаю себе автоответчик для своего же аккаунта "
        "и хочу, чтобы он писал в моей манере.\n\n"
        "Опиши мой стиль письма как инструкцию во втором лице («ты пишешь...»): длина сообщений и привычка дробить "
        "мысль на несколько сообщений, регистр, пунктуация, скобочки/смайлы/эмодзи, как смеюсь, сленг, мат, сокращения, "
        "слова-паразиты, как здороваюсь и прощаюсь, как отвечаю на вопросы и просьбы, как шучу, как реагирую на "
        "голосовые/фото, как пишу близким и малознакомым. Приведи короткие характерные фразы.\n"
        "В конце коротко: чем я занимаюсь (учёба, работа, увлечения) — только то, что прямо видно.\n"
        "Без вступлений, сразу инструкция.\n\n"
        "=== СООБЩЕНИЯ ===\n" + "\n".join(f"- {t}" for t in sample) +
        "\n\n=== ДИАЛОГИ ===\n" + dlg_txt
    )
    r = client.chat.completions.create(
        model=C.DEEPSEEK_MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4,
        max_tokens=12000,  # модель сначала «думает» — нужен запас
    )
    return (r.choices[0].message.content or "").strip()


def profile_from_data():
    """Портрет стиля по уже подготовленным данным (без экспорта)."""
    examples = []
    with open(C.DATA / "examples.jsonl", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                examples.append(json.loads(line))
    my_msgs = [m for e in examples for m in e["reply"]]
    name = json.loads((C.DATA / "me.json").read_text(encoding="utf-8")).get("name", "")
    profile = describe_style(my_msgs, examples, name)
    if profile.lower().startswith(("не могу", "извини", "к сожалению", "i can")):
        profile = ""  # модель отказалась — не записываем отказ как портрет
    if profile:
        (C.DATA / "style_profile.txt").write_text(profile, encoding="utf-8")
    return profile


def format_example(e):
    lines = []
    for t in e["context"]:
        who = "Ты" if t["me"] else "Собеседник"
        lines.append(f"{who}: {' / '.join(t['msgs'])}")
    lines.append("Ты: " + " ||| ".join(e["reply"]))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Подготовка стиля из экспорта Telegram")
    ap.add_argument("paths", nargs="*", help="папка экспорта или result.json (можно несколько)")
    ap.add_argument("--profile-only", action="store_true", help="только пересоздать портрет стиля по готовым данным")
    ap.add_argument("--me", help="твой Telegram id")
    ap.add_argument("--groups", action="store_true", help="учитывать групповые чаты")
    ap.add_argument("--no-describe", action="store_true", help="не генерировать портрет стиля через DeepSeek")
    args = ap.parse_args()
    if args.profile_only:
        print("Пересоздаю портрет стиля...")
        prof = profile_from_data()
        print(prof or "⚠ DeepSeek вернул пустой ответ, попробуй ещё раз.")
        return
    if not args.paths:
        ap.error("укажи папку экспорта")

    datas = [load_json(Path(p)) for p in args.paths]
    allowed_types = {"personal_chat"} | ({"private_group", "private_supergroup", "public_supergroup"} if args.groups else set())
    chats = [ch for d in datas for ch in iter_chats(d) if ch.get("type") in allowed_types]
    if not chats:
        sys.exit("Не нашёл личных чатов в экспорте. При экспорте отметь «Личные чаты» и формат JSON.")

    me_id = detect_me(datas, chats, args.me)
    my_name = ""
    examples, my_msgs, turn_sizes, chat_ids = [], [], [], set()

    for ch in chats:
        turns = build_turns(ch.get("messages", []), me_id)
        if ch.get("type") == "personal_chat":
            seed_history(ch, me_id)
        chat_examples = []
        for i, t in enumerate(turns):
            if t["me"]:
                my_name = my_name or t["name"]
                if t["own"]:
                    my_msgs.extend(t["own"])
                    turn_sizes.append(len(t["own"]))
            if not t["me"] or i == 0 or turns[i - 1]["me"] or not t["own"]:
                continue
            ctx = turns[max(0, i - CONTEXT_TURNS):i]
            chat_examples.append({
                "chat_id": ch.get("id"),
                "chat": ch.get("name") or "",
                "t": t["t"],
                "context": [{"me": c["me"], "msgs": c["msgs"][-6:]} for c in ctx],
                "reply": t["own"][:8],
            })
        if chat_examples:
            chat_ids.add(ch.get("id"))
        examples.extend(chat_examples[-MAX_EXAMPLES_PER_CHAT:])

    if len(my_msgs) < 30:
        sys.exit(f"Слишком мало твоих сообщений ({len(my_msgs)}). Проверь, что экспорт правильный и id верный ({me_id}).")

    with open(C.DATA / "examples.jsonl", "w", encoding="utf-8") as f:
        for e in examples:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    stats = compute_stats(my_msgs, turn_sizes)
    (C.DATA / "style_stats.txt").write_text(stats, encoding="utf-8")

    short = [m for m in my_msgs if 2 <= len(m) <= 200]
    samples = random.sample(short, min(80, len(short)))
    (C.DATA / "samples.json").write_text(json.dumps(samples, ensure_ascii=False, indent=1), encoding="utf-8")

    (C.DATA / "me.json").write_text(json.dumps({"id": me_id.replace("user", ""), "name": my_name}, ensure_ascii=False), encoding="utf-8")

    print(f"Ты: {my_name} (id {me_id.replace('user', '')})")
    print(f"Чатов: {len(chat_ids)}, твоих сообщений: {len(my_msgs)}, примеров диалогов: {len(examples)}")
    print("\n" + stats + "\n")

    if args.no_describe:
        print("Портрет стиля не генерировал (--no-describe).")
    elif not C.DEEPSEEK_API_KEY:
        print("DEEPSEEK_API_KEY не задан в .env — портрет стиля пропущен. Впиши ключ и запусти ещё раз.")
    else:
        print("Прошу DeepSeek составить портрет твоего стиля...")
        profile = describe_style(my_msgs, examples, my_name)
        if not profile:
            print("⚠ DeepSeek вернул пустой портрет — бот пересоздаст его сам при запуске.")
        (C.DATA / "style_profile.txt").write_text(profile, encoding="utf-8")
        print("Готово → data/style_profile.txt (можешь открыть и поправить руками)\n")
        print(profile[:1500] + ("..." if len(profile) > 1500 else ""))

    print("\nВсё. Теперь запускай бота: run.bat")


if __name__ == "__main__":
    main()
