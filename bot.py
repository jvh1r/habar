"""Avto Messenger: Telegram'ning rasmiy 'ulangan bot' funksiyasi orqali
foydalanuvchi akkaunti nomidan avto-javob beradi. Parol/kod/sessiya so'ralmaydi."""
import asyncio, difflib, html, json, logging, os, re, time

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, BusinessConnection, CallbackQuery, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup as Kb, Message, MessageEntity, ReplyParameters)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "bot.db")
TZ = int(os.getenv("TZ_OFFSET", "5"))  # Toshkent: UTC+5
GREET = "__greet"
AUTO = "__auto"  # avto habar matni
SUPPORT = os.getenv("SUPPORT_USERNAME", "").lstrip("@")

PRIVACY = """🔐 MAXFIYLIK SIYOSATI (Javobix)

Nima saqlanadi:
- Telegram ID, ismingiz va sozlamalaringiz
- akkaunt ulanishi identifikatori
- siz qo'shgan javoblar (matn va fayl identifikatorlari)
- sizga yozgan suhbatdoshlarning ID va ismi, qora/oq ro'yxat
- avto habar uchun tanlangan chatlar va vaqt
- statistika: sana va ishlagan kalit so'z

Suhbatdosh xabarlarining matni bazada saqlanmaydi. Bot ularni javob tanlash uchun o'qiydi va javob topilmasa yoki bot haqida so'ralsa, sizga xabar yuboradi.

Ma'lumotlar sotilmaydi va reklama uchun uchinchi shaxslarga berilmaydi. Ular bot ishlaydigan serverda (Render) saqlanadi va bot egasi unga kirish imkoniga ega.

O'chirish: menyudagi "🗑 Ma'lumotlarimni o'chirish" tugmasi. Keyin Telegram sozlamalaridan botni ham uzing."""

router = Router()
db: aiosqlite.Connection

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, agreed INT DEFAULT 0,
  enabled INT DEFAULT 1, banned INT DEFAULT 0, cooldown INT DEFAULT 60, pause INT DEFAULT 30);
CREATE TABLE IF NOT EXISTS conns(id TEXT PRIMARY KEY, owner INT, active INT, can_reply INT);
CREATE TABLE IF NOT EXISTS rules(id INTEGER PRIMARY KEY, owner INT, keyword TEXT, items TEXT);
CREATE TABLE IF NOT EXISTS chats(owner INT, chat INT, last_reply REAL DEFAULT 0,
  paused_until REAL DEFAULT 0, PRIMARY KEY(owner, chat));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS lists(owner INT, chat INT, PRIMARY KEY(owner, chat));
CREATE TABLE IF NOT EXISTS auto_chats(owner INT, chat INT, PRIMARY KEY(owner, chat));
CREATE TABLE IF NOT EXISTS log(owner INT, day TEXT, keyword TEXT);
"""

WARNING = """⚠️ DIQQAT, o'qib chiqing:

1. Bot siz ulagan akkaunt NOMIDAN shaxsiy chatlarga javob yozadi.
2. Ulangan bot o'sha chatlardagi yangi xabarlarni ko'ra oladi.
3. Spam, firibgarlik va boshqa odam nomidan yozish taqiqlanadi.
4. Yozilgan javoblar uchun akkaunt egasi javobgar.
5. Istalgan vaqtda o'chirishingiz yoki botni uzishingiz mumkin.

Rozimisiz?"""

HELP = """Qo'llanmani tanlang 👇"""

GUIDES = {
    "connect": """🔌 AKKAUNTNI ULASH
1. Telegram'ni eng so'nggi versiyaga yangilang.
2. Sozlamalar → Chat avtomatlashtirish (yoki Telegram Business → Chatbotlar).
3. Bot username'ini yozing va qo'shing.
4. Qaysi chatlarga javob berishini tanlang.
5. "Xabarlarga javob berish" ruxsatini yoqing.
6. Botga qaytib /start bosing: "✅ ulangan" chiqishi kerak.""",
    "change": """🔁 AKKAUNTNI ALMASHTIRISH
1. Eski akkauntda: Sozlamalar → Chat avtomatlashtirish → botni o'chiring.
2. Yangi akkauntga o'ting va botni shu yo'l bilan ulang.
3. Yangi akkauntdan /start bosing va javoblarni qo'shing.""",
    "rules": """✍️ JAVOB QO'SHISH
1. "➕ Javob qo'shish" tugmasini bosing.
2. Kalit so'z yozing (masalan: narx) yoki "Hamma xabarga" tugmasini bosing.
3. Matn, rasm, video, fayl, ovozli yoki stiker yuboring (10 tagacha).
4. "✅ Tayyor" tugmasini bosing.
Javob suhbatdosh xabariga reply qilib yuboriladi.
"Bu botmi?" degan savolga bot javob bermaydi, sizni chaqiradi.""",
    "trouble": """🛠 ISHLAMASA
- Menyuda "✅ ulangan" va "🟢 yoqiq" turganini tekshiring.
- @BotFather'da Business (Secretary) Mode yoqilgan bo'lsin.
- Siz chatga yozgan bo'lsangiz, bot pauza vaqtida jim turadi.
- Sinash uchun boshqa akkauntdan yozing.""",
}

# odam botmi deb so'rayotganini aniqlash
BOT_QUESTION = re.compile(r"\b(bot(mi|misan|misiz|sizmi|misizmi|san|siz)?|robot\w*|бот\w*|робот\w*|avtojavob\w*)\b", re.I)


@router.message(Command("privacy"), F.chat.type == "private")
async def privacy(m: Message):
    await m.answer(PRIVACY)


class S(StatesGroup):
    keyword = State()
    content = State()
    broadcast = State()
    ad = State()
    ban = State()
    emoji = State()
    number = State()
    hours = State()
    restore = State()
    at = State()


CANCEL = Kb(inline_keyboard=[[Btn(text="❌ Bekor qilish", callback_data="cancel")]])


@router.message(S.emoji)
async def set_emoji(m: Message, state: FSMContext):
    if m.from_user.id not in ADMINS:
        return
    found = {e.extract_from(m.text): e.custom_emoji_id for e in m.entities or [] if e.type == "custom_emoji"}
    if not found:
        return await m.answer("Premium emoji topilmadi.", reply_markup=CANCEL)
    EMOJI.update(found)
    await q("INSERT OR REPLACE INTO settings VALUES('emoji',?)", json.dumps(EMOJI))
    await state.clear()
    await m.answer(f"✅ {len(found)} ta emoji saqlandi: {' '.join(found)}")


@router.message(S.ban, F.text.regexp(r"^\d+$"))
async def ban_user(m: Message, state: FSMContext):
    if m.from_user.id in ADMINS:
        await q("UPDATE users SET banned=? WHERE id=?", (await state.get_data())["ban"], int(m.text))
        await state.clear()
        await m.answer("✅ Bajarildi")


@router.message(S.hours, F.text.regexp(r"^\s*\d{1,2}\s*-\s*\d{1,2}\s*$"))
async def set_hours(m: Message, state: FSMContext):
    a, b = (int(x) for x in m.text.split("-"))
    if a > 23 or b > 23 or a == b:
        return await m.answer("Masalan: 22-8 (0 dan 23 gacha, har xil)")
    await q("UPDATE users SET h_from=?, h_to=? WHERE id=?", a, b, m.from_user.id)
    await state.clear()
    await menu(m, m.from_user.id)


@router.message(S.restore, F.document)
async def restore(m: Message, state: FSMContext, bot: Bot):
    types = ("message", "photo") + MEDIA
    try:
        if m.document.file_size > 500_000:
            raise ValueError
        data = json.load(await bot.download(m.document))
        clean = []
        for r in data[:200]:
            key = r["keyword"] if r["keyword"] in (GREET, AUTO) else words(r["keyword"])
            items = r["items"][:10]
            for i in items:
                [MessageEntity(**e) for e in i["entities"]]
                if i["type"] not in types or not (i["text"] if i["type"] == "message" else i["file"]):
                    raise ValueError
            if key and items:
                clean.append((key, json.dumps(items)))
    except Exception:
        return await m.answer("Fayl noto'g'ri. Shu botdan olingan zaxira faylini yuboring.", reply_markup=CANCEL)
    for key, items in clean:
        await q("DELETE FROM rules WHERE owner=? AND keyword=?", m.from_user.id, key)
        await q("INSERT INTO rules(owner,keyword,items) VALUES(?,?,?)", m.from_user.id, key, items)
    await state.clear()
    await m.answer(f"✅ {len(clean)} ta javob tiklandi")
    await menu(m, m.from_user.id)


async def auto_menu(msg: Message, uid: int):
    u = await get_user(uid)
    has = await q("SELECT 1 FROM rules WHERE owner=? AND keyword=?", uid, AUTO)
    n = (await q("SELECT COUNT(*) n FROM auto_chats WHERE owner=?", uid))[0]["n"]
    await msg.answer(f"✉️ AVTO MESSENGER\n\n1. Matn: {'✅' if has else '❌'}\n2. Chatlar: {n} ta\n"
                     f"3. Har kungi vaqt: {u['auto_at'] or 'qo‘yilmagan'}\n\n"
                     "Faqat oxirgi 24 soatda sizga yozgan chatlarga boradi.", reply_markup=kb(
        [("1️⃣ Matn yozish", "au_text")], [("2️⃣ Chat tanlash", "au_chats:0")],
        [("🚀 Hozir yuborish", "au_now")], [("⏰ Har kuni", "au_time"), ("⏹ To'xtatish", "au_stop")],
        [("⬅️ Menyu", "cancel")]))


async def auto_pick(msg: Message, uid: int, page: int):
    rows = await q("""SELECT c.chat, c.name, a.chat IS NOT NULL AS picked FROM chats c
        LEFT JOIN auto_chats a ON a.owner=c.owner AND a.chat=c.chat WHERE c.owner=? AND c.name!=''
        ORDER BY c.last_in DESC LIMIT 9 OFFSET ?""", uid, page * 8)
    buttons = [[(("✅ " if r["picked"] else "▫️ ") + r["name"][:40], f"au_pick:{page}:{r['chat']}")] for r in rows[:8]]
    nav = ([("⬅️", f"au_chats:{page - 1}")] if page else []) + ([("➡️", f"au_chats:{page + 1}")] if len(rows) > 8 else [])
    if nav:
        buttons.append(nav)
    buttons.append([("✅ Tayyor", "auto")])
    text = "Shaxsiy chatlarni tanlang (10 tagacha). Guruhlar chiqmaydi:" if rows else "Hali chat yo'q. Avval kimdir sizga yozishi kerak."
    await msg.edit_text(text, reply_markup=kb(*buttons))


async def send_auto(bot: Bot, uid: int) -> int:
    """Tanlangan chatlarga avto habar. Yuborilgan chatlar sonini qaytaradi."""
    u = await get_user(uid)
    rule = await q("SELECT items FROM rules WHERE owner=? AND keyword=?", uid, AUTO)
    conn = await q("SELECT id FROM conns WHERE owner=? AND active=1 AND can_reply=1", uid)
    if not (u and u["agreed"] and u["enabled"] and not u["banned"] and rule and conn):
        return 0
    rows = await q("""SELECT a.chat FROM auto_chats a JOIN chats c ON c.owner=a.owner AND c.chat=a.chat
        WHERE a.owner=? AND c.last_in>? LIMIT 10""", uid, time.time() - 86400)
    sent = 0
    for row in rows:
        listed = bool(await q("SELECT 1 FROM lists WHERE owner=? AND chat=?", uid, row["chat"]))
        if listed != bool(u["white"]):
            continue
        try:
            for item in json.loads(rule[0]["items"]):
                await send_item(bot, row["chat"], item, conn[0]["id"])
                await asyncio.sleep(1)
            sent += 1
            await q("INSERT INTO log VALUES(?,?,?)", uid, today(), AUTO)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logging.warning("Avto habar yuborilmadi: %s", e)
    return sent


def links(rows) -> str:
    return "\n".join(f'• <a href="tg://user?id={r["chat"]}">{html.escape(r["name"])}</a>' for r in rows)


async def notices(bot: Bot, now: float):
    local = time.gmtime(now + TZ * 3600)
    for u in await q("SELECT * FROM users WHERE agreed=1 AND banned=0 AND enabled=1 AND notify=1"):
        uid = u["id"]
        texts = []
        late = await q("""SELECT chat, name FROM chats WHERE owner=? AND pending>0 AND pending<=?
            AND pending>? AND reminded=0 LIMIT 20""", uid, now - 3600, now - 86400)
        if late:
            texts.append("⏰ 1 soatdan beri javobsiz:\n" + links(late))
            for r in late:
                await q("UPDATE chats SET reminded=1 WHERE owner=? AND chat=?", uid, r["chat"])
        if local.tm_hour >= 21 and u["report_day"] != today():
            await q("UPDATE users SET report_day=? WHERE id=?", today(), uid)
            start = now - (local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec)
            wrote = await q("SELECT chat, name, pending FROM chats WHERE owner=? AND last_in>=?", uid, start)
            if wrote:
                wait = [r for r in wrote if r["pending"]]
                texts.append(f"📊 Bugun {len(wrote)} kishi yozdi, javobsiz: {len(wait)}\n" + links(wait[:20]))
        for text in texts:
            try:
                await bot.send_message(uid, text, parse_mode="HTML")
            except (TelegramForbiddenError, TelegramBadRequest):
                pass


async def scheduler(bot: Bot):
    while True:
        try:
            now = time.strftime("%H:%M", time.gmtime(time.time() + TZ * 3600))
            for u in await q("SELECT id FROM users WHERE auto_at!='' AND auto_at<=? AND auto_day!=?", now, today()):
                await q("UPDATE users SET auto_day=? WHERE id=?", today(), u["id"])
                n = await send_auto(bot, u["id"])
                await bot.send_message(u["id"], f"✉️ Avto habar {n} ta chatga yuborildi.")
            await notices(bot, time.time())
        except Exception:
            logging.exception("Jadval xatosi")
        await asyncio.sleep(30)


async def show_chats(msg: Message, uid: int, page: int, edit: bool = False):
    u = await get_user(uid)
    rows = await q("""SELECT c.chat, c.name, l.chat IS NOT NULL AS listed FROM chats c
        LEFT JOIN lists l ON l.owner=c.owner AND l.chat=c.chat WHERE c.owner=? AND c.name!=''
        ORDER BY c.chat LIMIT 9 OFFSET ?""", uid, page * 8)
    mode = "OQ (faqat ✅ belgilanganlarga yozadi)" if u["white"] else "QORA (✅ belgilanganlarga yozmaydi)"
    buttons = [[(("✅ " if r["listed"] else "▫️ ") + r["name"][:40], f"pick:{page}:{r['chat']}")] for r in rows[:8]]
    nav = ([("⬅️", f"bw:{page - 1}")] if page else []) + ([("➡️", f"bw:{page + 1}")] if len(rows) > 8 else [])
    if nav:
        buttons.append(nav)
    buttons += [[("🔁 Rejimni almashtirish", "mode")], [("⬅️ Menyu", "cancel")]]
    text = f"Rejim: {mode}\nRo'yxatda bot ko'rgan chatlar chiqadi."
    send = msg.edit_text if edit else msg.answer
    await send(text, reply_markup=kb(*buttons))


@router.message(S.at, F.text.regexp(r"^([01]?\d|2[0-3]):[0-5]\d$"))
async def set_time(m: Message, state: FSMContext):
    at = m.text.zfill(5)
    now = time.strftime("%H:%M", time.gmtime(time.time() + TZ * 3600))
    # vaqt o'tib ketgan bo'lsa, ertadan boshlanadi
    await q("UPDATE users SET auto_at=?, auto_day=? WHERE id=?", at, today() if at <= now else "", m.from_user.id)
    await state.clear()
    await auto_menu(m, m.from_user.id)


@router.message(S.number, F.text.regexp(r"^\d{1,5}$"))
async def set_number(m: Message, state: FSMContext):
    col = (await state.get_data())["col"]
    await q(f"UPDATE users SET {col}=? WHERE id=?", int(m.text), m.from_user.id)
    await state.clear()
    await menu(m, m.from_user.id)


async def q(sql, *args):
    cur = await db.execute(sql, args)
    rows = await cur.fetchall()
    await db.commit()
    return rows


async def migrate():
    for table, col in (("users", "h_from INT DEFAULT -1"), ("users", "h_to INT DEFAULT -1"),
                       ("users", "white INT DEFAULT 0"), ("chats", "name TEXT DEFAULT ''"),
                       ("chats", "greeted INT DEFAULT 0"), ("chats", "notified REAL DEFAULT 0"),
                       ("chats", "last_in REAL DEFAULT 0"), ("users", "auto_at TEXT DEFAULT ''"),
                       ("users", "auto_day TEXT DEFAULT ''"), ("users", "notify INT DEFAULT 1"),
                       ("users", "report_day TEXT DEFAULT ''"), ("chats", "pending REAL DEFAULT 0"),
                       ("chats", "reminded INT DEFAULT 0")):
        have = [r["name"] for r in await q(f"PRAGMA table_info({table})")]
        if col.split()[0] not in have:
            await q(f"ALTER TABLE {table} ADD COLUMN {col}")


def today(back: int = 0) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + TZ * 3600 - back * 86400))


def in_hours(start: int, end: int, hour: int) -> bool:
    if start < 0 or start == end:
        return True
    return start <= hour < end if start < end else hour >= start or hour < end


def words(text: str) -> str:
    return ",".join(w for w in (x.strip().casefold() for x in text.split(",")) if w and w not in (GREET, AUTO))[:300]


CYR = str.maketrans({**dict(zip("абвгдежзиклмнопрстуфхэ", "abvgdejziklmnoprstufxe")),
                     "ё": "yo", "й": "y", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "'", "ь": "",
                     "ы": "i", "ю": "yu", "я": "ya", "ў": "o'", "қ": "q", "ғ": "g'", "ҳ": "h",
                     "‘": "'", "’": "'", "ʻ": "'", "ʼ": "'", "`": "'"})


def latin(text: str) -> str:
    return text.casefold().translate(CYR)


def match(keyword: str, text: str) -> bool:
    """Kirill/lotin farqsiz; 4+ harfli so'zda bitta xatoga chidaydi."""
    w, t = latin(keyword), latin(text)
    if w in t:
        return True
    if " " in w or len(w) < 4:
        return False
    return any(x[0] == w[0] and abs(len(x) - len(w)) <= 1
               and difflib.SequenceMatcher(None, w, x).ratio() >= 0.75 for x in re.findall(r"[\w']+", t))


EMOJI: dict[str, str] = {}  # oddiy emoji -> premium emoji ID (admin sozlaydi)


def utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


async def premium_emoji(make_request, bot, method):
    """Yuborilayotgan matndagi oddiy emojilarni premium emojiga almashtiradi."""
    update = {}
    if EMOJI:
        pattern = re.compile("|".join(map(re.escape, sorted(EMOJI, key=len, reverse=True))))
        for field, ent_field in (("text", "entities"), ("caption", "caption_entities")):
            text = getattr(method, field, None)
            if not isinstance(text, str) or not hasattr(method, ent_field) or not pattern.search(text):
                continue
            mode = getattr(method, "parse_mode", None)
            if mode == "HTML":
                update[field] = pattern.sub(lambda x: f'<tg-emoji emoji-id="{EMOJI[x[0]]}">{x[0]}</tg-emoji>', text)
                continue
            if isinstance(mode, str):
                continue
            ents = list(getattr(method, ent_field) or [])
            taken = [(e.offset, e.offset + e.length) for e in ents if e.type in ("custom_emoji", "code", "pre")]
            for x in pattern.finditer(text):
                off, size = utf16(text[:x.start()]), utf16(x[0])
                if not any(off < end and off + size > start for start, end in taken):
                    ents.append(MessageEntity(type="custom_emoji", offset=off, length=size,
                                              custom_emoji_id=EMOJI[x[0]]))
            update[ent_field] = ents
    if update:
        try:
            return await make_request(bot, method.model_copy(update=update))
        except TelegramBadRequest as e:
            logging.warning("Premium emoji ishlamadi: %s", e)
    return await make_request(bot, method)


async def get_user(uid):
    rows = await q("SELECT * FROM users WHERE id=?", uid)
    return rows[0] if rows else None


def kb(*rows):
    return Kb(inline_keyboard=[[Btn(text=t, callback_data=d) for t, d in r] for r in rows])


async def menu(msg: Message, uid: int):
    u = await get_user(uid)
    conn = await q("SELECT 1 FROM conns WHERE owner=? AND active=1 AND can_reply=1", uid)
    ad = await q("SELECT value FROM settings WHERE key='ad'")
    text = (f"🤖 Avto Messenger\n\nAkkaunt: {'✅ ulangan' if conn else '❌ ulanmagan'}\n"
            f"Avto-javob: {'🟢 yoqiq' if u['enabled'] else '🔴 o‘chiq'}\n"
            f"Oraliq: {u['cooldown']} s | Pauza: {u['pause']} daqiqa\n"
            f"Ish vaqti: {'doim' if u['h_from'] < 0 else str(u['h_from']) + ':00–' + str(u['h_to']) + ':00'}")
    if ad:
        text += f"\n\n📢 Reklama:\n{ad[0]['value']}"
    await msg.answer(text, reply_markup=kb(
        [("➕ Javob qo'shish", "add"), ("📋 Javoblarim", "list")],
        [("✉️ Avto Messenger", "auto")],
        [("🔁 Yoqish / o'chirish", "toggle")],
        [("⚙️ Sozlamalar", "settings"), ("❓ Yordam", "info")]))


@router.message(CommandStart(), F.chat.type == "private")
async def start(m: Message, state: FSMContext):
    await state.clear()
    await q("INSERT INTO users(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name",
            m.from_user.id, m.from_user.full_name)
    u = await get_user(m.from_user.id)
    if u["banned"]:
        return await m.answer("⛔ Siz bloklangansiz.")
    if not u["agreed"]:
        return await m.answer(WARNING, reply_markup=kb([("✅ Roziman", "agree"), ("❌ Yo'q", "decline")]))
    await menu(m, m.from_user.id)


# ---------- ADMIN ----------
@router.message(Command("admin"), F.from_user.id.in_(ADMINS), F.chat.type == "private")
async def admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("👑 Admin panel", reply_markup=kb(
        [("⛔ Bloklash", "a_ban"), ("♻️ Ochish", "a_unban")],
        [("📊 Statistika", "a_stats")],
        [("⭐ Premium emoji", "a_emoji"), ("🗑 Emojini tozalash", "a_noemoji")],
        [("📨 Xabar yuborish", "a_bc")],
        [("📢 Reklama qo'yish", "a_ad"), ("🗑 Reklamani o'chirish", "a_noad")]))


@router.callback_query(F.data.startswith("a_"), F.from_user.id.in_(ADMINS))
async def admin_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    if c.data == "a_stats":
        r = (await q("""SELECT (SELECT COUNT(*) FROM users) a, (SELECT COUNT(*) FROM users WHERE agreed=1) b,
             (SELECT COUNT(DISTINCT owner) FROM conns WHERE active=1) c, (SELECT COUNT(*) FROM rules) d"""))[0]
        await c.message.answer(f"👥 Jami: {r['a']}\n✅ Rozi: {r['b']}\n🔌 Ulangan: {r['c']}\n📋 Javoblar: {r['d']}")
    elif c.data in ("a_ban", "a_unban"):
        await state.set_state(S.ban)
        await state.set_data({"ban": int(c.data == "a_ban")})
        await c.message.answer("Foydalanuvchi ID raqamini yozing.", reply_markup=CANCEL)
    elif c.data == "a_emoji":
        await state.set_state(S.emoji)
        await c.message.answer("Premium emojilarni yuboring (bir nechtasini birga mumkin). Har biri o'zining "
                               "oddiy ko'rinishi o'rniga ishlatiladi.", reply_markup=CANCEL)
    elif c.data == "a_noemoji":
        EMOJI.clear()
        await q("DELETE FROM settings WHERE key='emoji'")
        await c.message.answer("🗑 Tozalandi")
    elif c.data == "a_bc":
        await state.set_state(S.broadcast)
        await c.message.answer("Yuboriladigan xabarni jo'nating (matn/rasm/video/fayl).", reply_markup=CANCEL)
    elif c.data == "a_ad":
        await state.set_state(S.ad)
        await c.message.answer("Reklama matnini yozing.", reply_markup=CANCEL)
    elif c.data == "a_noad":
        await q("DELETE FROM settings WHERE key='ad'")
        await c.message.answer("🗑 O'chirildi")


@router.message(S.broadcast, F.from_user.id.in_(ADMINS))
async def broadcast(m: Message, state: FSMContext):
    await state.clear()
    ok = fail = 0
    # faqat botni boshlab, rozilik berganlarga, BOT nomidan yuboriladi
    for row in await q("SELECT id FROM users WHERE agreed=1 AND banned=0"):
        for _ in range(2):
            try:
                await m.copy_to(row["id"])
                ok += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except (TelegramForbiddenError, TelegramBadRequest):
                fail += 1
                break
        await asyncio.sleep(0.05)
    await m.answer(f"📨 Yuborildi: {ok}, yetmadi: {fail}")


@router.message(S.ad, F.from_user.id.in_(ADMINS), F.text)
async def set_ad(m: Message, state: FSMContext):
    await q("INSERT OR REPLACE INTO settings VALUES('ad',?)", m.text[:1000])
    await state.clear()
    await m.answer("✅ Reklama qo'yildi (bot menyusida ko'rinadi)")


# ---------- FOYDALANUVCHI ----------
@router.callback_query(F.data)
async def user_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    uid, data = c.from_user.id, c.data
    u = await get_user(uid)
    if not u or u["banned"]:
        return
    if data == "decline":
        return await c.message.edit_text("Rozilik bermadingiz, bot ishlamaydi. Qayta: /start")
    if data == "agree":
        await q("UPDATE users SET agreed=1 WHERE id=?", uid)
        await c.message.edit_text("✅ Rozilik qabul qilindi.")
        return await menu(c.message, uid)
    if not u["agreed"]:
        return await c.message.answer("Avval /start bosib rozilik bering.")
    if data == "settings":
        await c.message.answer("⚙️ Sozlamalar", reply_markup=kb(
            [("👋 Salomlashish", "greet"), ("🕘 Ish vaqti", "hours")],
            [("⏱ Javob oralig'i", "set:cooldown"), ("🤫 Pauza", "set:pause")],
            [("🚫 Bloklangan chatlar", "bw:0"), ("📊 Statistika", "stats")],
            [("💾 Zaxira", "backup"), ("♻️ Tiklash", "restore")],
            [("🔔 Hisobot va eslatma", "notify")],
            [("⬅️ Menyu", "cancel")]))
    elif data == "notify":
        await q("UPDATE users SET notify=1-notify WHERE id=?", uid)
        on = (await get_user(uid))["notify"]
        await c.message.answer("🔔 Hisobot (21:00) va eslatma: " + ("yoqildi" if on else "o'chirildi"))
    elif data == "info":
        await c.message.answer("❓ Yordam", reply_markup=kb(
            [("📖 Qo'llanma", "help"), ("🆘 Aloqa", "support")],
            [("🔐 Maxfiylik", "privacy"), ("🗑 Ma'lumotlarni o'chirish", "wipe")],
            [("⬅️ Menyu", "cancel")]))
    elif data == "auto":
        await state.clear()
        await auto_menu(c.message, uid)
    elif data == "au_text":
        await state.set_state(S.content)
        await state.set_data({"keyword": AUTO, "items": []})
        await c.message.answer("Yuboriladigan habarni jo'nating, keyin ✅ Tayyor.", reply_markup=CANCEL)
    elif data.startswith("au_chats:"):
        await auto_pick(c.message, uid, int(data.split(":")[1]))
    elif data.startswith("au_pick:"):
        _, page, chat = data.split(":")
        if await q("SELECT 1 FROM auto_chats WHERE owner=? AND chat=?", uid, int(chat)):
            await q("DELETE FROM auto_chats WHERE owner=? AND chat=?", uid, int(chat))
        elif (await q("SELECT COUNT(*) n FROM auto_chats WHERE owner=?", uid))[0]["n"] < 10:
            await q("INSERT INTO auto_chats VALUES(?,?)", uid, int(chat))
        else:
            return await c.message.answer("Ko'pi bilan 10 ta chat.")
        await auto_pick(c.message, uid, int(page))
    elif data == "au_now":
        if time.time() - (await state.get_data()).get("sent_at", 0) < 600:
            return await c.message.answer("Qayta yuborish uchun 10 daqiqa kuting.")
        await state.update_data(sent_at=time.time())
        n = await send_auto(c.bot, uid)
        await c.message.answer(f"✉️ {n} ta chatga yuborildi." if n else
                               "Yuborilmadi: matn, chat, ulanish va oxirgi 24 soatdagi yozishmani tekshiring.")
    elif data == "au_time":
        await state.set_state(S.at)
        await c.message.answer("Vaqtni yozing, masalan: 09:00", reply_markup=CANCEL)
    elif data == "au_stop":
        await q("UPDATE users SET auto_at='' WHERE id=?", uid)
        await auto_menu(c.message, uid)
    elif data == "privacy":
        await c.message.answer(PRIVACY, reply_markup=kb([("⬅️ Menyu", "cancel")]))
    elif data == "support":
        rows = [[Btn(text="✍️ Yozish", url=f"https://t.me/{SUPPORT}")]] if SUPPORT else []
        rows.append([Btn(text="⬅️ Menyu", callback_data="cancel")])
        text = "Muammo yoki taklif bo'lsa yozing." if SUPPORT else "Yordam aloqasi hali sozlanmagan."
        await c.message.answer(text, reply_markup=Kb(inline_keyboard=rows))
    elif data == "wipe":
        await c.message.answer("⚠️ Javoblar, chatlar, statistika va sozlamalar butunlay o'chadi. Qaytarib bo'lmaydi.",
                               reply_markup=kb([("🗑 Ha, o'chirilsin", "wipe_yes")], [("❌ Yo'q", "cancel")]))
    elif data == "wipe_yes":
        await state.clear()
        for table in ("rules", "chats", "lists", "auto_chats", "log", "conns"):
            await q(f"DELETE FROM {table} WHERE owner=?", uid)
        await q("DELETE FROM users WHERE id=?", uid)
        await c.message.edit_text("✅ Ma'lumotlaringiz o'chirildi. Telegram sozlamalaridan botni ham uzing. Qayta boshlash: /start")
    elif data == "hours":
        await state.set_state(S.hours)
        await c.message.answer("Bot qaysi soatlarda javob bersin? Masalan: 22-8",
                               reply_markup=kb([("🌐 Doim", "always")], [("❌ Bekor qilish", "cancel")]))
    elif data == "always":
        await state.clear()
        await q("UPDATE users SET h_from=-1, h_to=-1 WHERE id=?", uid)
        await menu(c.message, uid)
    elif data == "greet":
        await state.set_state(S.content)
        await state.set_data({"keyword": GREET, "items": []})
        await c.message.answer("Salom va narxlar ro'yxatini yuboring.",
                               reply_markup=kb([("🗑 Salomlashishni o'chirish", "nogreet")], [("❌ Bekor qilish", "cancel")]))
    elif data == "nogreet":
        await state.clear()
        await q("DELETE FROM rules WHERE owner=? AND keyword=?", uid, GREET)
        await menu(c.message, uid)
    elif data.startswith("bw:"):
        await show_chats(c.message, uid, int(data[3:]), edit=True)
    elif data == "mode":
        await q("UPDATE users SET white=1-white WHERE id=?", uid)
        await show_chats(c.message, uid, 0, edit=True)
    elif data.startswith(("pick:", "block:")):
        parts = data.split(":")
        chat = int(parts[-1])
        if parts[0] == "pick" and await q("SELECT 1 FROM lists WHERE owner=? AND chat=?", uid, chat):
            await q("DELETE FROM lists WHERE owner=? AND chat=?", uid, chat)
        elif parts[0] == "block" and u["white"]:
            await q("DELETE FROM lists WHERE owner=? AND chat=?", uid, chat)
        else:
            await q("INSERT OR IGNORE INTO lists VALUES(?,?)", uid, chat)
        if parts[0] == "pick":
            await show_chats(c.message, uid, int(parts[1]), edit=True)
        else:
            await c.message.answer("🚫 Bu chatga endi yozmayman.")
    elif data == "stats":
        total = (await q("SELECT COUNT(*) n FROM log WHERE owner=?", uid))[0]["n"]
        week = await q("SELECT day, COUNT(*) n FROM log WHERE owner=? AND day>=? GROUP BY day ORDER BY day", uid, today(6))
        top = await q("SELECT keyword, COUNT(*) n FROM log WHERE owner=? AND keyword NOT IN ('*', ?, ?) "
                      "GROUP BY keyword ORDER BY n DESC LIMIT 5", uid, GREET, AUTO)
        text = f"📊 Jami javob: {total}\n\nOxirgi 7 kun:\n" + "\n".join(f"{r['day']}: {r['n']}" for r in week)
        text += "\n\nKo'p so'ralgan:\n" + "\n".join(f"{r['keyword']}: {r['n']}" for r in top)
        await c.message.answer(text, reply_markup=kb([("⬅️ Menyu", "cancel")]))
    elif data == "backup":
        rules = [{"keyword": r["keyword"], "items": json.loads(r["items"])}
                 for r in await q("SELECT * FROM rules WHERE owner=?", uid)]
        if not rules:
            return await c.message.answer("Saqlaydigan javob yo'q.")
        raw = json.dumps(rules, ensure_ascii=False).encode()
        await c.message.answer_document(BufferedInputFile(raw, "javoblar.json"),
                                        caption="💾 Zaxira. Shu botda tiklash mumkin.")
    elif data == "restore":
        await state.set_state(S.restore)
        await c.message.answer("javoblar.json faylini yuboring.", reply_markup=CANCEL)
    elif data.startswith(("ek:", "ec:")):
        rid = int(data[3:])
        if not await q("SELECT 1 FROM rules WHERE id=? AND owner=?", rid, uid):
            return
        if data.startswith("ek:"):
            await state.set_state(S.keyword)
            await state.set_data({"rid": rid})
            await c.message.answer("Yangi kalit so'zlarni yozing (vergul bilan).", reply_markup=CANCEL)
        else:
            await state.set_state(S.content)
            await state.set_data({"rid": rid, "items": []})
            await c.message.answer("Yangi javob xabarlarini yuboring.", reply_markup=CANCEL)
    elif data == "cancel":
        await state.clear()
        await menu(c.message, uid)
    elif data == "help":
        await c.message.answer(HELP, reply_markup=kb(
            [("🔌 Ulash", "g:connect"), ("🔁 Almashtirish", "g:change")],
            [("✍️ Javob qo'shish", "g:rules"), ("🛠 Ishlamasa", "g:trouble")],
            [("⬅️ Menyu", "cancel")]))
    elif data.startswith("g:"):
        await c.message.answer(GUIDES[data[2:]], reply_markup=kb([("⬅️ Orqaga", "help")]))
    elif data.startswith("set:"):
        col = data[4:]
        if col not in ("cooldown", "pause"):
            return
        await state.set_state(S.number)
        await state.set_data({"col": col})
        unit = "soniya" if col == "cooldown" else "daqiqa"
        await c.message.answer(f"Sonni yozing ({unit}).", reply_markup=CANCEL)
    elif data == "star":
        if await state.get_state() == S.keyword.state:
            await state.set_data({"keyword": "*", "items": []})
            await state.set_state(S.content)
            await c.message.answer("Endi javob xabarlarini yuboring.", reply_markup=CANCEL)
    elif data == "toggle":
        await q("UPDATE users SET enabled=1-enabled WHERE id=?", uid)
        await menu(c.message, uid)
    elif data == "add":
        await state.set_state(S.keyword)
        await c.message.answer("Kalit so'zlarni yozing (vergul bilan: narx, qancha, price).", reply_markup=kb([("🌐 Hamma xabarga", "star")], [("❌ Bekor qilish", "cancel")]))
    elif data == "list":
        rules = await q("SELECT * FROM rules WHERE owner=? AND keyword NOT IN (?,?)", uid, GREET, AUTO)
        if not rules:
            return await c.message.answer("Hali javob yo'q.")
        for r in rules:
            await c.message.answer(f"🔑 {r['keyword']} — {len(json.loads(r['items']))} ta xabar",
                                   reply_markup=kb([("👁 Ko'rish", f"see:{r['id']}"), ("🗑 O'chirish", f"del:{r['id']}")],
                                                   [("✏️ Kalit so'z", f"ek:{r['id']}"), ("✏️ Javob", f"ec:{r['id']}")]))
    elif data.startswith(("see:", "del:")):
        action, rid = data.split(":")
        rows = await q("SELECT * FROM rules WHERE id=? AND owner=?", int(rid), uid)
        if not rows:
            return
        if action == "del":
            await q("DELETE FROM rules WHERE id=?", int(rid))
            await c.message.edit_text("🗑 O'chirildi")
        else:
            for item in json.loads(rows[0]["items"]):
                await send_item(c.bot, c.message.chat.id, item)
    elif data == "done":
        d = await state.get_data()
        if not d.get("items"):
            return await c.message.answer("Avval kamida bitta xabar yuboring.")
        if "rid" in d:
            await q("UPDATE rules SET items=? WHERE id=? AND owner=?", json.dumps(d["items"]), d["rid"], uid)
        else:
            await q("DELETE FROM rules WHERE owner=? AND keyword=?", uid, d["keyword"])
            await q("INSERT INTO rules(owner,keyword,items) VALUES(?,?,?)", uid, d["keyword"], json.dumps(d["items"]))
        await state.clear()
        await c.message.answer("✅ Saqlandi")
        await (auto_menu if d.get("keyword") == AUTO else menu)(c.message, uid)


@router.message(S.keyword, F.text)
async def keyword(m: Message, state: FSMContext):
    key, d = words(m.text), await state.get_data()
    if not key:
        return await m.answer("Kamida bitta so'z yozing.", reply_markup=CANCEL)
    if "rid" in d:
        await q("UPDATE rules SET keyword=? WHERE id=? AND owner=?", key, d["rid"], m.from_user.id)
        await state.clear()
        return await menu(m, m.from_user.id)
    await state.set_data({"keyword": key, "items": []})
    await state.set_state(S.content)
    await m.answer("Endi javob xabarlarini yuboring.", reply_markup=kb([("✅ Tayyor", "done")]))


MEDIA = ("animation", "audio", "document", "video", "video_note", "voice", "sticker")


def pack(m: Message):
    ents = m.entities or m.caption_entities or []
    item = {"text": m.text or m.caption, "entities": [e.model_dump(exclude_none=True) for e in ents]}
    if m.photo:
        return {**item, "type": "photo", "file": m.photo[-1].file_id}
    for t in MEDIA:  # animation document'dan oldin tekshiriladi
        obj = getattr(m, t)
        if obj:
            return {**item, "type": t, "file": obj.file_id}
    return {**item, "type": "message"} if m.text else None


@router.message(S.content)
async def content(m: Message, state: FSMContext):
    item = pack(m)
    d = await state.get_data()
    if not item:
        return await m.answer("Bu turdagi xabar qo'llanmaydi.")
    if len(d["items"]) >= 10:
        return await m.answer("10 ta bo'ldi.", reply_markup=kb([("✅ Tayyor", "done")]))
    d["items"].append(item)
    await state.set_data(d)
    await m.answer(f"➕ {len(d['items'])}-xabar qo'shildi", reply_markup=kb([("✅ Tayyor", "done")]))


async def send_item(bot: Bot, chat: int, item: dict, conn: str | None = None, reply_to: int | None = None):
    async def go(entities):
        ents = [MessageEntity(**e) for e in entities] or None
        extra = {"business_connection_id": conn} if conn else {}
        if reply_to:
            extra["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        t = item["type"]
        if t == "message":
            return await bot.send_message(chat, item["text"], entities=ents, **extra)
        if t not in ("sticker", "video_note"):
            extra.update(caption=item["text"], caption_entities=ents)
        await getattr(bot, f"send_{t}")(chat, item["file"], **extra)

    try:
        await go(item["entities"])
    except TelegramBadRequest as e:
        # premium emoji ruxsat etilmasa, oddiy emoji bilan yuboramiz
        plain = [x for x in item["entities"] if x["type"] != "custom_emoji"]
        if len(plain) == len(item["entities"]):
            raise
        logging.warning("Premium emoji yuborilmadi: %s", e)
        await go(plain)


# ---------- AKKAUNT NOMIDAN JAVOB ----------
async def save_conn(bc: BusinessConnection):
    can = bool(bc.rights and bc.rights.can_reply)
    await q("INSERT OR REPLACE INTO conns VALUES(?,?,?,?)", bc.id, bc.user.id, int(bc.is_enabled), int(can))


@router.business_connection()
async def on_connect(bc: BusinessConnection, bot: Bot):
    await save_conn(bc)
    try:
        await bot.send_message(bc.user_chat_id, "✅ Akkaunt ulandi. /start" if bc.is_enabled else "🔌 Akkaunt uzildi.")
    except (TelegramForbiddenError, TelegramBadRequest):
        pass


@router.business_message()
async def on_business(m: Message, bot: Bot):
    cid = m.business_connection_id
    rows = await q("SELECT * FROM conns WHERE id=?", cid)
    if not rows:
        await save_conn(await bot.get_business_connection(cid))
        rows = await q("SELECT * FROM conns WHERE id=?", cid)
    conn = rows[0]
    owner, chat, now = conn["owner"], m.chat.id, time.time()
    if m.sender_business_bot or not (conn["active"] and conn["can_reply"]):
        return
    u = await get_user(owner)
    if not u or not u["agreed"] or u["banned"] or not u["enabled"]:
        return
    await q("INSERT OR IGNORE INTO chats(owner,chat) VALUES(?,?)", owner, chat)
    if m.from_user.id == owner:  # egasi o'zi yozdi: bot jim turadi
        await q("UPDATE chats SET pending=0, reminded=0, paused_until=? WHERE owner=? AND chat=?", now + u["pause"] * 60, owner, chat)
        return
    if m.from_user.is_bot:
        return
    await q("UPDATE chats SET name=? WHERE owner=? AND chat=?", m.chat.full_name, owner, chat)
    await q("UPDATE chats SET last_in=? WHERE owner=? AND chat=?", now, owner, chat)
    listed = bool(await q("SELECT 1 FROM lists WHERE owner=? AND chat=?", owner, chat))
    if listed != bool(u["white"]):  # qora ro'yxatda bor yoki oq ro'yxatda yo'q
        return
    await q("UPDATE chats SET pending=? WHERE owner=? AND chat=? AND pending=0", now, owner, chat)
    c = (await q("SELECT * FROM chats WHERE owner=? AND chat=?", owner, chat))[0]
    text = (m.text or m.caption or "").casefold()
    if BOT_QUESTION.search(text):  # aldamaymiz: jim turib egasini chaqiramiz
        await q("UPDATE chats SET paused_until=? WHERE owner=? AND chat=?", now + max(u["pause"], 30) * 60, owner, chat)
        try:
            await bot.send_message(owner, f'❗ <a href="tg://user?id={chat}">{html.escape(m.chat.full_name)}</a> '
                                   "bot haqida so'rayapti. O'zingiz javob bering.", parse_mode="HTML")
        except (TelegramForbiddenError, TelegramBadRequest):
            pass
        return
    if now < c["paused_until"] or not in_hours(u["h_from"], u["h_to"], time.gmtime(now + TZ * 3600).tm_hour):
        return
    rules = await q("SELECT * FROM rules WHERE owner=?", owner)
    greet = next((r for r in rules if r["keyword"] == GREET), None)
    rules = [r for r in rules if r["keyword"] not in (GREET, AUTO)]
    exact = next((r for r in rules if r["keyword"] != "*"
                  and any(match(w, text) for w in r["keyword"].split(","))), None)
    send = []
    if greet and not c["greeted"]:
        send = [greet] + ([exact] if exact else [])
    elif now - c["last_reply"] >= u["cooldown"]:
        rule = exact or next((r for r in rules if r["keyword"] == "*"), None)
        send = [rule] if rule else []
    # aniq javob topilmasa egasiga xabar (bir chat uchun soatiga bir marta)
    if not exact and now - c["notified"] >= 3600:
        await q("UPDATE chats SET notified=? WHERE owner=? AND chat=?", now, owner, chat)
        try:
            await bot.send_message(owner, f'❓ <a href="tg://user?id={chat}">{html.escape(m.chat.full_name)}</a>: '
                                   f'{html.escape((m.text or m.caption or "[fayl]")[:500])}', parse_mode="HTML",
                                   reply_markup=kb([("🚫 Bu chatga yozma", f"block:{chat}")]))
        except (TelegramForbiddenError, TelegramBadRequest):
            pass
    if not send:
        return
    await q("UPDATE chats SET last_reply=?, greeted=1 WHERE owner=? AND chat=?", now, owner, chat)
    for rule in send:
        sent = False
        for item in json.loads(rule["items"]):
            for _ in range(2):
                try:
                    await send_item(bot, chat, item, cid, m.message_id)
                    sent = True
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    logging.warning("Yuborilmadi: %s", e)
                    break
            await asyncio.sleep(1)
        if sent:
            await q("INSERT INTO log VALUES(?,?,?)", owner, today(), rule["keyword"])
            if rule is exact:  # aniq javob berildi
                await q("UPDATE chats SET pending=0, reminded=0 WHERE owner=? AND chat=?", owner, chat)


async def start_web():
    app = web.Application()

    async def home(_):
        return web.Response(text="Javobix ishlayapti")

    async def policy(_):
        return web.Response(text=PRIVACY, content_type="text/plain", charset="utf-8")

    app.router.add_get("/", home)
    app.router.add_get("/privacy", policy)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    return runner


async def main():
    global db
    logging.basicConfig(level=logging.INFO)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript(SCHEMA)
    await migrate()
    bot = Bot(TOKEN)
    bot.session.middleware(premium_emoji)
    for row in await q("SELECT value FROM settings WHERE key='emoji'"):
        EMOJI.update(json.loads(row["value"]))
    dp = Dispatcher()
    dp.include_router(router)
    runner = await start_web()
    task = asyncio.create_task(scheduler(bot))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        task.cancel()
        await runner.cleanup()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
