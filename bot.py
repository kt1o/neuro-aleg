"""
Автоответчик, который пишет как ты — через Telegram Business / Secretary Mode (@BotFather).
Запуск: python bot.py

Управление — в личке с ботом:
  /start или /menu  — пульт с кнопками (вкл/выкл всех, длина ответов, тест/боевой, список)
  @username         — включить/выключить ответы этому человеку (можно ссылку t.me/... или переслать его сообщение)
  любой текст/голосовое/кружок — песочница: бот отвечает так, как ответил бы ты (/reset — заново)
  /delay 1-3 мин    — задержка перед ответом
  /anger 0..3       — злость (0 обычный … 3 оч злой, провоцирует и матерится в твоём стиле)
  /len 1..5         — длина ответов (1 очень коротко … 3 как ты … 5 развёрнуто)
В любом своём чате:  .стоп  .го  .ответь
"""
import asyncio
import json
import logging
import random
import re
import sys
import time

import ai
import config as C
from media import MediaProcessor, media_of, placeholder
from store import ChatStore
from style import StyleBank
from tgapi import TG, TGError

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from logging.handlers import RotatingFileHandler  # noqa: E402

_fh = RotatingFileHandler(C.DATA / "bot.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S",
                    handlers=[logging.StreamHandler(sys.stdout), _fh])
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)
log = logging.getLogger("bot")

STATE_FILE = C.DATA / "state.json"
SEP = "|||"
UPDATES = ["message", "callback_query", "business_connection", "business_message",
           "edited_business_message", "deleted_business_messages"]
USERNAME_RE = re.compile(r"^(?:@|(?:https?://)?t\.me/)([a-zA-Z][a-zA-Z0-9_]{3,31})/?$")
SANDBOX = 0  # «чат» песочницы в локальной истории

# пресеты задержки перед ответом (сек): от «сразу» до «через час»
DELAYS = [(0, 5), (15, 60), (60, 180), (180, 600), (600, 1800), (1800, 3600)]


def fmt_sec(s):
    s = int(s)
    if s < 60:
        return f"{s}с"
    if s < 3600:
        return f"{round(s / 60)} мин" if s % 60 == 0 or s >= 600 else f"{s // 60}м{s % 60:02d}с"
    return f"{s / 3600:g} ч"


def fmt_delay(d):
    lo, hi = d
    if hi <= 5:
        return "сразу"
    if lo == hi:
        return fmt_sec(lo)
    a, b = fmt_sec(lo), fmt_sec(hi)
    if a.endswith(" мин") and b.endswith(" мин"):
        return f"{a[:-4]}–{b}"
    return f"{a}–{b}"


def parse_delay(text):
    """'/delay 2-5 мин', '/delay 30', '/delay 1ч' → (min_sec, max_sec)"""
    nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", text)]
    if not nums:
        return None
    low = text.lower()
    mult = 3600 if re.search(r"\d\s*(ч|h)", low) else 60 if re.search(r"\d\s*(м|m)", low) else 1
    lo, hi = nums[0] * mult, (nums[1] if len(nums) > 1 else nums[0]) * mult
    if len(nums) == 1:
        lo, hi = lo * 0.8, lo * 1.2
    return [int(min(lo, hi)), int(max(lo, hi))]

# уровень: (название, инструкция для модели, макс. сообщений подряд, max_tokens)
LENGTHS = {
    1: ("очень коротко", "максимально коротко — одно сообщение в 1–5 слов, без пояснений.", 1, 600),
    2: ("коротко", "коротко — 1–2 коротких сообщения, без лишних подробностей.", 2, 600),
    3: ("как ты", "как обычно у тебя в примерах, не многословнее.", C.MAX_PARTS, 700),
    4: ("подробнее", "подробнее, чем обычно: 2–4 сообщения, раскрывай мысль и отвечай на всё, но в своей манере.", 6, 1000),
    5: ("развёрнуто", "развёрнуто: подробно отвечай на каждый вопрос, можно несколько сообщений или одно длинное, сохраняя свою манеру (регистр, сленг, скобочки).", 8, 1500),
}


# уровни злости: (название, инструкция для модели, прибавка к температуре)
_LIMITS = (" Единственные границы: без угроз реальным насилием, без чужих личных данных и без наездов на "
           "национальность, религию, ориентацию и болезни. Всё остальное в срач — можно.")
_NO_SOFT = ("Запрещено: оправдываться, сдавать назад, мириться, предлагать успокоиться, переводить стрелки вежливо "
            "(«ну и зачем ты мне это рассказываешь», «а, ну понеслась», «чё ты завёлся» — это ответы терпилы, так НЕ пиши). ")
ANGER = {
    0: ("обычный", "", 0.0),
    1: ("дерзкий", "Ты на взводе: отвечай дерзко, с подколами и сарказмом, подкалывай собеседника, не давай себя задеть "
                   "без ответа. Матерись в своей манере." + _LIMITS, 0.05),
    2: ("злой", "Ты злой и раздражённый: огрызайся, язви, высмеивай то, что пишет собеседник, спорь и не соглашайся. "
                "На наезд отвечай наездом посильнее. Матерись часто. " + _NO_SOFT + _LIMITS, 0.1),
    3: ("берсерк 🤬", "Ты в бешенстве и сам ищешь срач — твоя цель выиграть перепалку и довести собеседника до белого каления. "
                     "На любой наезд отвечай в разы жёстче, чем он. Переходи на личности: тупость, лоховатость, нытьё, бред, "
                     "который он несёт. Выворачивай его же слова против него, высмеивай, унижай, посылай. Жёсткий отборный мат "
                     "почти в каждом сообщении. Если он сбавил обороты — докидывай сам, дожимай. Пиши короткими злыми "
                     "очередями сообщений через |||. " + _NO_SOFT + "Но слова и манера — твои, как в примерах." + _LIMITS, 0.2),
}


def user_name(u):
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "без имени"
    return name + (f" (@{u['username']})" if u.get("username") else "")


def origin_name(o):
    """Имя автора исходного сообщения (для пересылок и цитат из других чатов)."""
    if not o:
        return ""
    t = o.get("type")
    if t == "user":
        u = o.get("sender_user") or {}
        return " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
    if t == "hidden_user":
        return o.get("sender_user_name", "")
    if t == "chat":
        return (o.get("sender_chat") or {}).get("title", "")
    if t == "channel":
        return (o.get("chat") or {}).get("title", "")
    return ""


def reply_info(m, owner_id=None):
    """На что ответили: обычный ответ, цитата или ответ на сообщение из другого чата."""
    quote = ((m.get("quote") or {}).get("text") or "")[:600]
    rt, ext = m.get("reply_to_message"), m.get("external_reply")
    if rt:
        frm = rt.get("from") or {}
        mine = frm.get("id") == owner_id or frm.get("is_bot") or "sender_business_bot" in rt
        who = "" if mine else (frm.get("first_name") or "собеседника")
        text = quote or (rt.get("text") or rt.get("caption") or "")[:600]
        return {"mine": bool(mine), "who": who, "text": text, "media": media_of(rt), "desc": None}
    if ext:
        return {"mine": False, "who": origin_name(ext.get("origin")) or "кого-то из другого чата",
                "text": quote, "media": media_of(ext), "desc": None}
    if quote:
        return {"mine": False, "who": "", "text": quote, "media": None, "desc": None}
    return None


class Bot:
    def __init__(self):
        self.tg = TG(C.BOT_TOKEN, C.TG_PROXY)
        self.bank = StyleBank()
        self.store = ChatStore()
        self.media = MediaProcessor(self.tg)
        self.pending, self.sending, self.rerun, self.last_manual = {}, set(), set(), {}
        self.reply_at = {}  # chat_id -> когда ответить (считается от первого неотвеченного сообщения)
        self.state = {"default_on": True, "exceptions": [], "dry_run": C.DRY_RUN,
                      "length": min(5, max(1, C.REPLY_LENGTH)), "conns": {}, "anger": 0,
                      "delay": [int(C.EXTRA_DELAY_MIN), int(max(C.EXTRA_DELAY_MIN, C.EXTRA_DELAY_MAX))]}
        try:
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            # миграция со старой версии
            if "muted" in saved:
                saved.setdefault("exceptions", [str(x) for x in saved.pop("muted")])
            if "enabled" in saved:
                saved.setdefault("default_on", saved.pop("enabled"))
            self.state.update(saved)
        except Exception:
            pass

    def save_state(self):
        STATE_FILE.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

    # ---------- кому отвечать ----------
    def chat_keys(self, chat_id, username=None):
        keys = {str(chat_id)}
        username = username or self.store.username(chat_id)
        if username:
            keys.add(username.lower())
        return keys

    def is_active(self, keys):
        """Все включены, кроме исключений — или все выключены, кроме исключений."""
        return self.state["default_on"] != bool(set(keys) & set(self.state["exceptions"]))

    def set_active(self, keys, active, primary):
        ex = [k for k in self.state["exceptions"] if k not in keys]
        if active != self.state["default_on"]:
            ex.append(primary)
        self.state["exceptions"] = ex
        self.save_state()

    def set_all(self, on):
        self.state["default_on"] = on
        self.state["exceptions"] = []
        self.save_state()
        if not on:
            for cid in list(self.pending):
                self.cancel(cid)

    def key_label(self, key):
        if key.isdigit():
            return self.store.name(int(key)) or f"id {key}"
        cid = self.store.find_username(key)
        return self.store.name(cid) if cid else f"@{key}"

    # ---------- подключение к аккаунту ----------
    async def conn(self, cid):
        c = self.state["conns"].get(cid)
        if not c:
            c = await self.tg.call("getBusinessConnection", business_connection_id=cid)
            self.state["conns"][cid] = c
            self.save_state()
        return c

    def owner_ids(self):
        ids = {c["user"]["id"] for c in self.state["conns"].values()}
        if self.bank.my_id:
            ids.add(self.bank.my_id)
        return ids

    def main_conn(self):
        live = [c for c in self.state["conns"].values() if c.get("is_enabled", True)]
        return live[-1] if live else None

    async def on_connection(self, c):
        self.state["conns"][c["id"]] = c
        self.save_state()
        if not c.get("is_enabled", True):
            log.info("❌ Бот отключён от аккаунта %s", user_name(c["user"]))
            return
        rights = c.get("rights") or {}
        can_reply = rights.get("can_reply", c.get("can_reply", False))
        log.info("🔗 Подключён к аккаунту %s, может отвечать: %s", user_name(c["user"]), can_reply)
        warn = "" if can_reply else "\n⚠ Нет права отвечать на сообщения — включи его в настройках чат-ботов."
        try:
            await self.send_panel(c["user_chat_id"], "🔗 Подключился к твоему аккаунту." + warn)
        except TGError as e:
            log.warning("Не могу написать тебе (нажми /start у бота): %s", e)

    # ---------- апдейты ----------
    async def handle(self, u):
        if "business_connection" in u:
            await self.on_connection(u["business_connection"])
        elif "business_message" in u:
            await self.on_business(u["business_message"])
        elif "edited_business_message" in u:
            m = u["edited_business_message"]
            self.store.edit(m["chat"]["id"], m["message_id"], m.get("text") or m.get("caption") or "")
        elif "deleted_business_messages" in u:
            d = u["deleted_business_messages"]
            self.store.delete(d["chat"]["id"], d["message_ids"])
        elif "callback_query" in u:
            await self.on_button(u["callback_query"])
        elif "message" in u:
            await self.on_private(u["message"])

    def entry_from(self, m, out, by_bot=False, owner_id=None):
        fo = m.get("forward_origin")
        return {
            "id": m["message_id"], "out": out, "bot": by_bot, "date": m.get("date", int(time.time())),
            "text": m.get("text") or m.get("caption") or "", "media": media_of(m), "desc": None,
            "fwd": (origin_name(fo) or True) if fo else False,
            "reply": reply_info(m, owner_id),
        }

    async def on_business(self, m):
        cid = m["business_connection_id"]
        c = await self.conn(cid)
        chat = m["chat"]
        chat_id = chat["id"]
        sender = m.get("from") or {}
        by_bot = "sender_business_bot" in m
        out = by_bot or sender.get("id") == c["user"]["id"]

        if out and not by_bot:
            text = (m.get("text") or "").strip().lower()
            if text in (".стоп", ".го", ".ответь"):
                await self.chat_command(cid, chat_id, m["message_id"], text)
                return
            self.last_manual[chat_id] = time.time()
            self.cancel(chat_id)

        self.store.add(chat_id, self.entry_from(m, out, by_bot, c["user"]["id"]),
                       None if out else user_name(chat), chat.get("username"))
        if out or sender.get("is_bot"):
            return
        if not self.is_active(self.chat_keys(chat_id, chat.get("username"))):
            return
        self.schedule(chat_id, cid)

    async def chat_command(self, cid, chat_id, msg_id, text):
        try:
            await self.tg.call("deleteBusinessMessages", business_connection_id=cid, message_ids=[msg_id])
        except TGError:
            pass  # нет права удалять — не страшно
        keys = self.chat_keys(chat_id)
        if text == ".ответь":
            self.schedule(chat_id, cid, force=True)
            return
        self.set_active(keys, text == ".го", str(chat_id))
        if text == ".стоп":
            self.cancel(chat_id)
        log.info("%s %s", "🔊" if text == ".го" else "🔇", self.store.name(chat_id) or chat_id)

    # ---------- пульт в личке с ботом ----------
    def panel(self):
        s = self.state
        lvl = s["length"]
        who = "всем ✅" if s["default_on"] else "никому ⛔"
        ex = len(s["exceptions"])
        ex_txt = (f", кроме {ex} выкл." if s["default_on"] else f", кроме {ex} вкл.") if ex else ""
        text = (
            f"🤖 Автоответчик\n\n"
            f"Отвечаю: {who}{ex_txt}\n"
            f"Режим: {'🧪 тест — ответы приходят сюда' if s['dry_run'] else '🚀 боевой — отвечаю людям'}\n"
            f"Задержка перед ответом: {fmt_delay(s['delay'])}\n"
            f"Длина ответов: {lvl}/5 · {LENGTHS[lvl][0]}\n"
            f"Злость: {s['anger']}/3 · {ANGER[s['anger']][0]}\n\n"
            "• Кинь @username или ссылку t.me/… — вкл/выкл ответы этому человеку.\n"
            "• Напиши или перешли мне что угодно (текст, голосовое, кружок, фото) — отвечу так, как ответил бы ты. /reset — начать тестовый диалог заново.\n"
            "• Ответил не так? /fix как бы ответил ты — запомню (несколько сообщений — с новой строки).\n"
            "• Своя задержка: /delay 2-5 мин\n"
            "• В любом чате: .стоп  .го  .ответь"
        )
        kb = [
            [{"text": "✅ Включить всех", "callback_data": "all_on"},
             {"text": "⛔ Выключить всех", "callback_data": "all_off"}],
            [{"text": "⏪ быстрее", "callback_data": "del-"},
             {"text": f"⏱ {fmt_delay(s['delay'])}", "callback_data": "noop"},
             {"text": "⏩ медленнее", "callback_data": "del+"}],
            [{"text": "➖ короче", "callback_data": "len-"},
             {"text": f"📏 {lvl}/5 {LENGTHS[lvl][0]}", "callback_data": "noop"},
             {"text": "➕ длиннее", "callback_data": "len+"}],
            [{"text": "😇 добрее", "callback_data": "ang-"},
             {"text": f"{'😈' if s['anger'] else '🙂'} {ANGER[s['anger']][0]}", "callback_data": "noop"},
             {"text": "😡 злее", "callback_data": "ang+"}],
            [{"text": "🚀 Включить боевой режим" if s["dry_run"] else "🧪 Вернуть тестовый режим", "callback_data": "mode"}],
            [{"text": f"📋 {'Выключенные' if s['default_on'] else 'Включённые'} ({ex})", "callback_data": "list"}],
        ]
        return text, {"inline_keyboard": kb}

    def list_view(self):
        s = self.state
        title = "Им бот НЕ отвечает" if s["default_on"] else "Бот отвечает ТОЛЬКО им"
        if not s["exceptions"]:
            body = "— пока никого. Кинь мне @username, чтобы добавить."
        else:
            body = "Нажми на человека, чтобы убрать из списка."
        kb = [[{"text": f"❌ {self.key_label(k)}"[:60], "callback_data": f"t:{k}"[:64]}] for k in s["exceptions"][:40]]
        kb.append([{"text": "« Назад", "callback_data": "menu"}])
        return f"📋 {title}:\n{body}", {"inline_keyboard": kb}

    async def send_panel(self, chat_id, prefix=""):
        text, kb = self.panel()
        await self.tg.call("sendMessage", chat_id=chat_id, text=(prefix + "\n\n" + text).strip(), reply_markup=kb)

    async def on_button(self, q):
        data = q.get("data", "")
        msg = q.get("message") or {}
        if q.get("from", {}).get("id") not in self.owner_ids():
            await self.tg.call("answerCallbackQuery", callback_query_id=q["id"], text="Это не твой пульт")
            return
        note = None
        view = self.panel
        if data == "all_on":
            self.set_all(True)
            note = "Отвечаю всем"
        elif data == "all_off":
            self.set_all(False)
            note = "Никому не отвечаю. Кидай @username, кому отвечать"
        elif data in ("len-", "len+"):
            self.state["length"] = min(5, max(1, self.state["length"] + (1 if data == "len+" else -1)))
            self.save_state()
            note = f"Длина: {LENGTHS[self.state['length']][0]}"
        elif data in ("del-", "del+"):
            cur = self.state["delay"][1]
            if data == "del+":
                nxt = next((d for d in DELAYS if d[1] > cur), DELAYS[-1])
            else:
                nxt = next((d for d in reversed(DELAYS) if d[1] < cur), DELAYS[0])
            self.state["delay"] = list(nxt)
            self.save_state()
            note = f"Задержка: {fmt_delay(nxt)}"
        elif data in ("ang-", "ang+"):
            self.state["anger"] = min(3, max(0, self.state["anger"] + (1 if data == "ang+" else -1)))
            self.save_state()
            note = f"Злость: {ANGER[self.state['anger']][0]}"
        elif data == "mode":
            self.state["dry_run"] = not self.state["dry_run"]
            self.save_state()
            note = "Тестовый режим" if self.state["dry_run"] else "Боевой режим — отвечаю людям"
        elif data == "list":
            view = self.list_view
        elif data.startswith("t:"):
            key = data[2:]
            self.state["exceptions"] = [k for k in self.state["exceptions"] if k != key]
            self.save_state()
            note = f"Убрал {self.key_label(key)}"
            view = self.list_view
        await self.tg.call("answerCallbackQuery", callback_query_id=q["id"], text=note)
        if msg:
            text, kb = view()
            try:
                await self.tg.call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                                   text=text, reply_markup=kb)
            except TGError:
                pass  # «message is not modified»

    async def on_private(self, m):
        if m.get("chat", {}).get("type") != "private":
            return
        chat_id = m["chat"]["id"]
        if m.get("from", {}).get("id") not in self.owner_ids():
            await self.tg.call("sendMessage", chat_id=chat_id, text=(
                "Чтобы я отвечал за тебя: Настройки → Telegram для бизнеса → Чат-боты → "
                "добавь меня и разреши отвечать на сообщения. Потом напиши /start."))
            return

        text = (m.get("text") or "").strip()
        low = text.lower()
        if low.startswith("/start"):
            await self.send_panel(chat_id)
            return

        if low in ("/on", "/вкл"):
            self.set_all(True)
        elif low in ("/off", "/выкл"):
            self.set_all(False)
        elif low in ("/test", "/тест"):
            self.state["dry_run"] = True
            self.save_state()
        elif low in ("/live", "/боевой"):
            self.state["dry_run"] = False
            self.save_state()
        elif low.startswith("/delay") or low.startswith("/задержка"):
            d = parse_delay(low)
            if d:
                self.state["delay"] = d
                self.save_state()
        elif low.startswith("/fix") or low.startswith("/я бы"):
            await self.fix(chat_id, m["message_id"], re.sub(r"^/(fix|я бы)\S*\s*", "", text, flags=re.I))
            return
        elif low in ("/reset", "/сброс"):
            self.store.clear(SANDBOX)
            await self.tg.call("sendMessage", chat_id=chat_id, text="🧹 Тестовый диалог очищен — пиши как будто тебе пишет друг.")
            return
        elif low.startswith("/anger") or low.startswith("/злость"):
            n = re.findall(r"[0-3]", low)
            if n:
                self.state["anger"] = int(n[0])
                self.save_state()
        elif low.startswith("/len") or low.startswith("/длина"):
            n = re.findall(r"[1-5]", low)
            if n:
                self.state["length"] = int(n[0])
                self.save_state()
        elif low.isdigit():
            cid = int(low)
            await self.toggle_person(chat_id, low, self.chat_keys(cid), self.store.name(cid) or f"id {low}")
            return
        elif USERNAME_RE.match(text):
            uname = USERNAME_RE.match(text).group(1).lower()
            cid = self.store.find_username(uname)
            keys = {uname} | (self.chat_keys(cid) if cid else set())
            label = self.store.name(cid) if cid else f"@{uname}"
            await self.toggle_person(chat_id, uname, keys, label)
            return
        elif m.get("forward_origin") or (not low.startswith("/") and (text or media_of(m))):
            await self.sandbox(m)
            return
        await self.send_panel(chat_id)

    async def sandbox(self, m):
        """Песочница: ты пишешь боту как будто ты друг — он отвечает как ты."""
        chat_id = m["chat"]["id"]
        self.store.add(SANDBOX, self.entry_from(m, out=False, owner_id=m["from"]["id"]), "друг (тест)")
        await self.tg.call("sendChatAction", chat_id=chat_id, action="typing")
        try:
            entries = self.store.last(SANDBOX, C.HISTORY_LIMIT)
            history, query = await self.build_history(SANDBOX, entries)
            _, rule, max_parts, max_tokens = LENGTHS[self.state["length"]]
            system = self.bank.system_prompt("друг (тестовый диалог)", query, None, length_rule=rule,
                                             mood_rule=ANGER[self.state["anger"]][1])
            answer = await ai.generate(system, history, max_tokens, C.TEMPERATURE + ANGER[self.state["anger"]][2])
        except Exception as e:
            log.exception("Песочница: %s", e)
            await self.tg.call("sendMessage", chat_id=chat_id, text=f"⚠ Ошибка: {e}")
            return
        parts = self.split_answer(answer, max_parts)
        if not parts:
            await self.tg.call("sendMessage", chat_id=chat_id, text="🤐 (тут бы промолчал)")
            return
        last = entries[-1] if entries else {}
        if last.get("desc") and last.get("media"):
            await self.tg.call("sendMessage", chat_id=chat_id, text=f"👂 понял так: {last['desc']}")
        errs = [x.get("err") for x in (last, last.get("reply") or {}) if x.get("err")]
        if errs:
            await self.tg.call("sendMessage", chat_id=chat_id, text="⚠ Проблема с медиа:\n" + "\n".join(errs))
        for p in parts:
            await self.tg.call("sendChatAction", chat_id=chat_id, action="typing")
            await asyncio.sleep(min(0.8 + len(p) * 0.02, 3))
            sent = await self.tg.call("sendMessage", chat_id=chat_id, text=p)
            self.store.add(SANDBOX, self.entry_from(sent, out=True, by_bot=True))

    async def toggle_person(self, chat_id, primary, keys, label):
        now = not self.is_active(keys)
        self.set_active(keys, now, primary)
        if not now:
            for k in keys:
                if k.isdigit():
                    self.cancel(int(k))
        await self.tg.call("sendMessage", chat_id=chat_id,
                           text=f"{'✅ Отвечаю' if now else '⛔ Не отвечаю'}: {label}\n(кинь ещё раз, чтобы переключить обратно)")

    # ---------- планирование ----------
    def schedule(self, chat_id, cid, force=False):
        if not force and chat_id not in self.reply_at:
            lo, hi = self.state["delay"]
            self.reply_at[chat_id] = time.time() + random.uniform(lo, hi)
        task = self.pending.get(chat_id)
        if task and not task.done():
            if chat_id in self.sending:
                self.rerun.add(chat_id)
                return
            task.cancel()
        self.pending[chat_id] = asyncio.create_task(self.reply_flow(chat_id, cid, force))

    def cancel(self, chat_id):
        self.reply_at.pop(chat_id, None)
        task = self.pending.get(chat_id)
        if task and not task.done() and chat_id not in self.sending:
            task.cancel()

    # ---------- генерация ----------
    async def reply_flow(self, chat_id, cid, force):
        partner = self.store.name(chat_id) or str(chat_id)
        try:
            if force:
                await asyncio.sleep(0.5)
            else:
                await asyncio.sleep(C.DEBOUNCE_SEC)  # ждём, пока человек докидает сообщения
                lm = self.last_manual.get(chat_id)
                if lm and time.time() - lm < C.PAUSE_AFTER_MANUAL_MIN * 60:
                    log.info("⏭ %s: ты недавно писал сам — пропускаю", partner)
                    self.reply_at.pop(chat_id, None)
                    return
                wait = self.reply_at.get(chat_id, 0) - time.time()
                if wait > 0:
                    if wait > 20:
                        log.info("⏳ %s: отвечу через %s", partner, fmt_sec(wait))
                    await asyncio.sleep(wait)

            entries = self.store.last(chat_id, C.HISTORY_LIMIT)
            if not entries or (entries[-1]["out"] and not force):
                self.reply_at.pop(chat_id, None)
                return
            if C.SKIP_STRANGERS and not force and not self.store.has_out(chat_id) and not self.bank.has_chat(chat_id):
                log.info("⏭ %s: незнакомый человек — пропускаю", partner)
                self.reply_at.pop(chat_id, None)
                return

            history, query = await self.build_history(chat_id, entries)
            if force and history[-1]["role"] == "assistant":
                history.append({"role": "user", "content": "[собеседник пока молчит — напиши следующее сообщение сам, по ситуации]"})
            _, rule, max_parts, max_tokens = LENGTHS[self.state["length"]]
            system = self.bank.system_prompt(partner, query, chat_id, length_rule=rule,
                                             mood_rule=ANGER[self.state["anger"]][1])
            answer = await ai.generate(system, history, max_tokens, C.TEMPERATURE + ANGER[self.state["anger"]][2])
        except asyncio.CancelledError:
            return
        except Exception as e:
            log.exception("Ошибка при подготовке ответа (%s): %s", partner, e)
            self.reply_at.pop(chat_id, None)
            return

        self.reply_at.pop(chat_id, None)
        parts = self.split_answer(answer, max_parts)
        if not parts:
            log.info("🤐 %s: решил не отвечать", partner)
            return
        last_in = next((e["id"] for e in reversed(entries) if not e["out"]), None)
        self.sending.add(chat_id)
        try:
            await self.send(cid, chat_id, partner, parts, last_in)
        except Exception as e:
            log.exception("Не смог отправить (%s): %s", partner, e)
        finally:
            self.sending.discard(chat_id)
        if chat_id in self.rerun:
            self.rerun.discard(chat_id)
            self.schedule(chat_id, cid)

    async def build_history(self, chat_id, entries):
        last_out = max((i for i, e in enumerate(entries) if e["out"]), default=-1)
        rows, changed = [], False
        for i, e in enumerate(entries):
            fresh = i > last_out and not e["out"]
            parts = []
            if e.get("fwd"):
                parts.append(f"[переслано от {e['fwd']}]" if isinstance(e["fwd"], str) else "[переслано]")
            r = e.get("reply")
            if r:
                rdesc = ""
                if r.get("media"):
                    if r.get("desc"):
                        rdesc = r["desc"]
                    elif fresh:
                        rdesc = await self.media.describe({"media": r["media"], "text": r.get("text", "")})
                        r["desc"] = rdesc
                        changed = True
                    else:
                        rdesc = placeholder(r["media"])
                inner = " ".join(x for x in (rdesc, f"«{r['text']}»" if r.get("text") else "") if x) or "…"
                if r.get("mine"):
                    parts.append(f"[в ответ на твоё сообщение: {inner}]")
                elif r.get("who"):
                    parts.append(f"[в ответ на сообщение от {r['who']}: {inner}]")
                else:
                    parts.append(f"[цитирует: {inner}]")
            if e.get("media"):
                if e.get("desc"):
                    desc = e["desc"]
                elif fresh:
                    desc = await self.media.describe(e)
                    e["desc"] = desc
                    changed = True
                else:
                    desc = placeholder(e["media"])
                if desc:
                    parts.append(desc)
            if e.get("text"):
                parts.append(e["text"])
            text = " ".join(parts).strip()
            if text:
                rows.append(("assistant" if e["out"] else "user", text, i > last_out))
        if changed:
            self.store.save(chat_id)

        history = []
        for role, text, _ in rows:
            if history and history[-1]["role"] == role:
                history[-1]["content"] += (f" {SEP} " if role == "assistant" else "\n") + text
            else:
                history.append({"role": role, "content": text})
        if history and history[0]["role"] == "assistant":
            history.insert(0, {"role": "user", "content": "[начало видимой переписки]"})
        query = " ".join(t for r, t, new in rows if r == "user" and new) or (rows[-1][1] if rows else "")
        return history, query

    @staticmethod
    def split_answer(answer, max_parts=None):
        if not answer or "[SKIP]" in answer.upper():
            return []
        parts = [p.strip().strip('"«»').strip() for p in answer.split(SEP)]
        return [p for p in parts if p][: max_parts or C.MAX_PARTS]

    async def send(self, cid, chat_id, partner, parts, last_in):
        if self.state["dry_run"]:
            text = f"🧪 {partner} — ответил бы так:\n" + "\n".join(f"› {p}" for p in parts)
            c = self.state["conns"].get(cid)
            await self.tg.call("sendMessage", chat_id=c["user_chat_id"], text=text)
            log.info("🧪 %s ← %s", partner, " | ".join(parts))
            return

        if C.MARK_READ and last_in:
            try:
                await self.tg.call("readBusinessMessage", business_connection_id=cid, chat_id=chat_id, message_id=last_in)
                await asyncio.sleep(random.uniform(1, 3))
            except TGError:
                pass  # нет права «читать сообщения» — просто не отмечаем
        for n, part in enumerate(parts):
            if n == len(parts) - 1 and C.BOT_MARK:
                part = f"{part} {C.BOT_MARK}"
            typing = min(1.5 + len(part) * C.TYPING_SPEED, 15)
            while typing > 0:  # статус «печатает» живёт ~5 сек, обновляем
                await self.tg.call("sendChatAction", business_connection_id=cid, chat_id=chat_id, action="typing")
                await asyncio.sleep(min(4.5, typing))
                typing -= 4.5
            sent = await self.tg.call("sendMessage", business_connection_id=cid, chat_id=chat_id, text=part)
            self.store.add(chat_id, self.entry_from(sent, out=True, by_bot=True))
            log.info("💬 %s ← %s", partner, part)
            await asyncio.sleep(random.uniform(0.3, 1.2))

    async def make_profile(self):
        log.info("🎨 Портрет стиля пустой — генерирую (около минуты)...")
        try:
            ok = await asyncio.to_thread(self.bank.ensure_profile)
        except Exception as e:
            log.exception("Не смог сгенерировать портрет стиля: %s", e)
            return
        if ok:
            log.info("🎨 Портрет стиля готов → data/style_profile.txt")
            c = self.main_conn()
            if c:
                try:
                    await self.tg.call("sendMessage", chat_id=c["user_chat_id"],
                                       text="🎨 Составил портрет твоего стиля — теперь пишу больше как ты.")
                except TGError:
                    pass
        else:
            log.warning("🎨 DeepSeek вернул пустой портрет — попробую при следующем запуске")

    async def fix(self, chat_id, msg_id, text):
        """/fix — «я бы ответил так»: заменяет последний ответ бота в песочнице и запоминает пример."""
        reply = [p.strip() for p in re.split(r"\|\|\||\n", text) if p.strip()]
        msgs = self.store.load(SANDBOX)["messages"]
        k = len(msgs)
        while k and msgs[k - 1]["out"]:
            k -= 1
        if not reply or k == 0:
            await self.tg.call("sendMessage", chat_id=chat_id,
                               text="Напиши что-нибудь боту, дождись его ответа, а потом: /fix как бы ответил ты\n"
                                    "(несколько сообщений — с новой строки)")
            return
        history, _ = await self.build_history(SANDBOX, msgs[:k])
        context = [{"me": h["role"] == "assistant", "msgs": [h["content"]]} for h in history[-3:]]
        self.bank.add_manual({"chat_id": None, "chat": "fix", "t": int(time.time()),
                              "context": context, "reply": reply})
        data = self.store.load(SANDBOX)
        data["messages"] = msgs[:k] + [{"id": msg_id + i / 100, "out": True, "bot": False, "date": int(time.time()),
                                        "text": r, "media": None, "desc": None, "fwd": False, "reply": None}
                                       for i, r in enumerate(reply)]
        self.store.save(SANDBOX)
        await self.tg.call("sendMessage", chat_id=chat_id,
                           text="✍️ Запомнил. В похожих ситуациях буду отвечать так.")

    # ---------- запуск ----------
    async def run(self):
        me = await self.tg.call("getMe")
        await self.tg.call("deleteWebhook")
        await self.tg.call("setMyCommands", commands=[
            {"command": "menu", "description": "пульт управления"},
            {"command": "on", "description": "отвечать всем"},
            {"command": "off", "description": "никому не отвечать"},
            {"command": "delay", "description": "задержка перед ответом, например /delay 1-3 мин"},
            {"command": "len", "description": "длина ответов 1–5, например /len 2"},
            {"command": "anger", "description": "злость 0–3, например /anger 3"},
            {"command": "fix", "description": "«я бы ответил так» — поправить последний ответ в песочнице"},
            {"command": "reset", "description": "очистить тестовый диалог"},
            {"command": "test", "description": "тестовый режим"},
            {"command": "live", "description": "боевой режим"},
        ])
        if not self.bank.ready:
            log.warning("⚠ Нет данных о стиле. Сначала запусти prepare.bat с экспортом чатов.")
        elif not self.bank.profile:
            asyncio.create_task(self.make_profile())
        log.info("✅ Бот @%s запущен. Примеров стиля: %d. Режим: %s.", me["username"], len(self.bank.examples),
                 "ТЕСТ (ответы приходят тебе в чат с ботом)" if self.state["dry_run"] else "БОЕВОЙ")
        if not self.state["conns"]:
            log.info("👉 Подключи бота: Настройки → Telegram для бизнеса → Чат-боты → @%s, и напиши ему /start.", me["username"])
        offset = None
        while True:
            try:
                updates = await self.tg.call("getUpdates", offset=offset, timeout=50, allowed_updates=UPDATES)
            except TGError as e:
                log.warning("%s — повтор через 10 сек", e)
                await asyncio.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    await self.handle(u)
                except Exception as e:
                    log.exception("Ошибка обработки апдейта: %s", e)


def main():
    if not C.BOT_TOKEN:
        sys.exit("Впиши BOT_TOKEN в файл .env (токен даёт @BotFather)")
    if not C.DEEPSEEK_API_KEY:
        sys.exit("Впиши DEEPSEEK_API_KEY в файл .env")
    try:
        asyncio.run(Bot().run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
