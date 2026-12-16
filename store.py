"""Локальная история чатов: бот через Bot API не может читать старые сообщения,
поэтому запоминает всё сам (стартовую историю берёт из экспорта)."""
import json

import config as C

CHATS = C.DATA / "chats"
CHATS.mkdir(exist_ok=True)
KEEP = 300


class ChatStore:
    def __init__(self):
        self._cache = {}

    def _path(self, chat_id):
        return CHATS / f"{int(chat_id)}.json"

    def load(self, chat_id):
        chat_id = int(chat_id)
        if chat_id not in self._cache:
            try:
                self._cache[chat_id] = json.loads(self._path(chat_id).read_text(encoding="utf-8"))
            except Exception:
                self._cache[chat_id] = {"name": "", "messages": []}
        return self._cache[chat_id]

    def save(self, chat_id):
        data = self.load(chat_id)
        data["messages"] = data["messages"][-KEEP:]
        self._path(chat_id).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def add(self, chat_id, entry, name=None, username=None):
        data = self.load(chat_id)
        if name:
            data["name"] = name
        if username:
            data["username"] = username.lower()
        msgs = data["messages"]
        for i, m in enumerate(msgs):
            if m["id"] == entry["id"]:
                msgs[i] = {**m, **entry}
                break
        else:
            msgs.append(entry)
            msgs.sort(key=lambda m: m["id"])
        self.save(chat_id)

    def edit(self, chat_id, msg_id, text):
        for m in self.load(chat_id)["messages"]:
            if m["id"] == msg_id:
                m["text"] = text
                m["desc"] = None if m.get("media") else m.get("desc")
                self.save(chat_id)
                return

    def delete(self, chat_id, ids):
        data = self.load(chat_id)
        data["messages"] = [m for m in data["messages"] if m["id"] not in set(ids)]
        self.save(chat_id)

    def remove(self, chat_id, msg_id):
        self.delete(chat_id, [msg_id])

    def last(self, chat_id, n):
        return self.load(chat_id)["messages"][-n:]

    def has_out(self, chat_id):
        return any(m.get("out") for m in self.load(chat_id)["messages"])

    def name(self, chat_id):
        return self.load(chat_id).get("name", "")

    def username(self, chat_id):
        return self.load(chat_id).get("username", "")

    def find_username(self, username):
        """chat_id по юзернейму среди чатов, которые бот уже видел."""
        username = username.lower()
        for p in CHATS.glob("*.json"):
            cid = int(p.stem)
            if self.load(cid).get("username") == username:
                return cid
        return None

    def clear(self, chat_id):
        self.load(chat_id)["messages"] = []
        self.save(chat_id)
