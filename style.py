"""Банк твоих реальных ответов + поиск похожих ситуаций + сборка системного промпта."""
import json
import math
import random
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import config as C

WORD_RE = re.compile(r"[a-zа-яё0-9]+", re.I)
MSK = timezone(timedelta(hours=3))
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def tokenize(text):
    return [w for w in WORD_RE.findall(text.lower().replace("ё", "е")) if len(w) > 1]


def norm_id(x):
    """Приводит id из экспорта и из Telethon к одному виду (у супергрупп Telethon добавляет -100)."""
    try:
        s = str(abs(int(x)))
    except (TypeError, ValueError):
        return None
    if s.startswith("100") and len(s) >= 13:
        s = s[3:]
    return int(s)


def format_example(e):
    lines = []
    for t in e["context"][-3:]:
        who = "Ты" if t["me"] else "Собеседник"
        lines.append(f"{who}: {' / '.join(t['msgs'])}")
    lines.append("Ты: " + " ||| ".join(e["reply"]))
    return "\n".join(lines)


class StyleBank:
    def __init__(self):
        self.examples = []
        p = C.DATA / "examples.jsonl"
        if p.exists():
            with open(p, encoding="utf-8") as f:
                self.examples = [json.loads(line) for line in f if line.strip()]
        mp = C.DATA / "examples_manual.jsonl"
        if mp.exists():
            with open(mp, encoding="utf-8") as f:
                self.examples += [json.loads(line) for line in f if line.strip()]
        self.profile = self._read("style_profile.txt")
        self.stats = self._read("style_stats.txt")
        self.samples = json.loads(self._read("samples.json") or "[]")
        me = json.loads(self._read("me.json") or "{}")
        self.my_name = C.MY_NAME or me.get("name", "")
        self.my_id = int(me["id"]) if str(me.get("id", "")).isdigit() else None

        self.by_chat = defaultdict(list)
        self.docs, self.df = [], Counter()
        for i, e in enumerate(self.examples):
            self._index(i, e)
        self.avgdl = (sum(n for _, n in self.docs) / len(self.docs)) if self.docs else 1

    def _index(self, i, e):
        self.by_chat[norm_id(e.get("chat_id"))].append(i)
        # индексируем последнюю реплику собеседника (то, на что ты отвечал)
        text = " ".join(" ".join(t["msgs"]) for t in e["context"][-1:])
        tf = Counter(tokenize(text))
        self.docs.append((tf, sum(tf.values())))
        self.df.update(tf.keys())

    def add_manual(self, e):
        """Пример, который ты сам поправил через /fix — запоминается навсегда и весит больше."""
        e["manual"] = True
        self.examples.append(e)
        self._index(len(self.examples) - 1, e)
        with open(C.DATA / "examples_manual.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    @staticmethod
    def _read(name):
        p = C.DATA / name
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    @property
    def ready(self):
        return bool(self.examples)

    def ensure_profile(self):
        """Если портрет стиля пустой — сгенерировать (вызывается в отдельном потоке)."""
        if self.profile or not self.examples:
            return False
        import prepare_style
        self.profile = prepare_style.profile_from_data()
        return bool(self.profile)

    def has_chat(self, chat_id):
        return norm_id(chat_id) in self.by_chat

    def search(self, query, chat_id=None, k=10):
        q = set(tokenize(query))
        cid = norm_id(chat_id) if chat_id is not None else None
        N = len(self.docs)
        scored = []
        if q and N:
            for i, (tf, dl) in enumerate(self.docs):
                s = 0.0
                for w in q:
                    f = tf.get(w)
                    if not f:
                        continue
                    idf = math.log(1 + (N - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * dl / self.avgdl))
                if s > 0:
                    if cid is not None and norm_id(self.examples[i].get("chat_id")) == cid:
                        s *= 1.6
                    if self.examples[i].get("manual"):
                        s *= 2.5
                    scored.append((s, i))
        scored.sort(reverse=True)
        picked = [i for _, i in scored[:k]]
        # плюс несколько последних ответов именно этому человеку — чтобы держать тон отношений
        same = self.by_chat.get(cid, [])
        for i in same[-4:]:
            if i not in picked:
                picked.append(i)
        # если совсем мало совпадений — добиваем случайными
        while len(picked) < min(k, N) and N:
            i = random.randrange(N)
            if i not in picked:
                picked.append(i)
        return [self.examples[i] for i in picked]

    def system_prompt(self, partner, query, chat_id, is_group=False, length_rule="", mood_rule=""):
        now = datetime.now(MSK)
        name = self.my_name or "я"
        examples = self.search(query, chat_id, C.EXAMPLES_K)
        ex_txt = "\n\n".join(format_example(e) for e in examples) or "(нет примеров — запусти prepare_style.py)"
        samples = "\n".join(f"- {s}" for s in random.sample(self.samples, min(40, len(self.samples))))
        where = "в групповом чате (тебя упомянули или ответили тебе)" if is_group else "в личке"
        return f"""Ты — {name}. Ты сам переписываешься в Telegram {where} от своего имени. Ты не ассистент и не помощник: пишешь как обычный живой человек, ровно так, как пишет {name}.
Сейчас {now:%d.%m.%Y %H:%M} (МСК), {WEEKDAYS[now.weekday()]}.
Собеседник: {partner}.

## Как ты пишешь
{self.profile or '(портрет стиля не сгенерирован — ориентируйся на примеры ниже)'}

## Цифры твоего стиля
{self.stats}

## Образцы твоих сообщений
{samples}

## Как ты реально отвечал в похожих ситуациях
{ex_txt}

## Правила ответа
- Выведи только текст своих сообщений: без пояснений, кавычек, имени, без markdown.
- Если по привычке пишешь несколькими короткими сообщениями подряд — раздели их строкой |||
- Регистр, пунктуация, скобочки, сленг — строго как в примерах. Не будь вежливее и грамотнее, чем ты есть.
- ДЛИНА ОТВЕТА: {length_rule or 'как обычно у тебя в примерах, не многословнее.'}
- Голосовые, кружки, фото и видео приходят тебе как расшифровка в квадратных скобках — реагируй на содержание так, будто сам послушал/посмотрел. Сам квадратные скобки не пиши.
- Не выдумывай конкретику, которой не знаешь: где ты сейчас, планы, встречи, деньги, обещания. На такое отвечай уклончиво в своём стиле (типа «щас не могу, позже отпишу»), ничего не обещая.
- В квадратных скобках бывает контекст: на какое сообщение ответили («в ответ на…», «цитирует…»), от кого переслано. Учитывай его: если человек процитировал сообщение и написал «.», «?», «ну» или «вот» — он ждёт твоей реакции на процитированное.
- [SKIP] выводи ТОЛЬКО если разговор явно закончен: «ок», «пока», «спс», «понял», реакция или стикер в конце диалога. Если сомневаешься — отвечай.{chr(10) + chr(10) + '## ⚠ ГЛАВНОЕ — ТВОЁ НАСТРОЕНИЕ СЕЙЧАС' + chr(10) + mood_rule + chr(10) + 'Это важнее того, как мирно ты обычно общаешься с этим человеком и как отвечал в примерах выше. Из примеров бери только манеру письма (регистр, сленг, длину), а тон — отсюда.' if mood_rule else ''}"""
