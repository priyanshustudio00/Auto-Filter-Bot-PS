"""
Telegram Auto Filter Bot (Pyrogram + SQLite full-text search)

- Admin connects one or more channels; the bot indexes their files (old ones and new posts)
- In an authorized group (or in private chat) a user types a name -> the bot shows matching
  files as buttons with pages; the file is sent to the user's private chat
- Force-subscribe, auto-delete, protect content, custom caption
- No external database: everything is in one SQLite file
"""

import os
import re
import time
import secrets
import sqlite3
import asyncio
import logging

# Event loop fix for Pyrogram on newer Python versions (must run BEFORE importing pyrogram)
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters, idle
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import (
    FloodWait,
    InputUserDeactivated,
    UserIsBlocked,
    UserNotParticipant,
)
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("autofilter")

# =====================================================
# CONFIGURATION (from environment variables)
# =====================================================
try:
    API_ID = int(os.environ["API_ID"])
    API_HASH = os.environ["API_HASH"]
    BOT_TOKEN = os.environ["BOT_TOKEN"]
except KeyError as missing:
    raise SystemExit(f"Missing environment variable: {missing}")
except ValueError:
    raise SystemExit("API_ID must be a number.")

OWNER_ID = int(os.environ.get("OWNER_ID", "8881437011"))
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}
ADMIN_IDS.add(OWNER_ID)

# Starting values; admins can change most of them with commands
DEFAULT_AUTO_DELETE_MIN = int(os.environ.get("AUTO_DELETE_MINUTES", "0"))      # delivered files
DEFAULT_RESULT_DELETE_MIN = int(os.environ.get("RESULT_DELETE_MINUTES", "5"))  # result lists in groups
DEFAULT_PROTECT = os.environ.get("PROTECT_CONTENT", "false").lower() in ("1", "true", "yes", "on")
PER_PAGE = max(3, min(15, int(os.environ.get("RESULTS_PER_PAGE", "10"))))
SEARCH_COOLDOWN = float(os.environ.get("SEARCH_COOLDOWN_SECONDS", "3"))
DELETE_CHECK_SECONDS = int(os.environ.get("DELETE_CHECK_SECONDS", "30"))

DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "autofilter.db")

# =====================================================
# DATABASE (SQLite + FTS5)
# =====================================================
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
try:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS files (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id    INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        unique_id  TEXT UNIQUE,
        file_name  TEXT NOT NULL,
        caption    TEXT,
        file_size  INTEGER,
        kind       TEXT,
        added_at   INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_files_chat ON files(chat_id);
    CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
        text, tokenize='unicode61 remove_diacritics 2'
    );
    CREATE TABLE IF NOT EXISTS index_channels (chat_id INTEGER PRIMARY KEY, title TEXT);
    CREATE TABLE IF NOT EXISTS groups (chat_id INTEGER PRIMARY KEY, title TEXT);
    CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_seen INTEGER);
    CREATE TABLE IF NOT EXISTS fsub (chat_id INTEGER PRIMARY KEY, title TEXT, link TEXT);
    CREATE TABLE IF NOT EXISTS deletions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, delete_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_deletions_time ON deletions(delete_at);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
    """)
except sqlite3.OperationalError as e:
    raise SystemExit(f"Your SQLite build has no FTS5 full-text search ({e}). Install a newer Python/SQLite.")
db.commit()


def q_all(sql, params=()):
    return db.execute(sql, params).fetchall()


def q_one(sql, params=()):
    return db.execute(sql, params).fetchone()


def q_run(sql, params=()):
    cur = db.execute(sql, params)
    db.commit()
    return cur


def get_setting(key, default=None):
    row = q_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key, value):
    q_run(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def auto_delete_minutes():
    return int(get_setting("auto_delete", DEFAULT_AUTO_DELETE_MIN))


def result_delete_minutes():
    return int(get_setting("result_delete", DEFAULT_RESULT_DELETE_MIN))


def protect_enabled():
    return str(get_setting("protect", "1" if DEFAULT_PROTECT else "0")) == "1"


def pm_search_enabled():
    return str(get_setting("pm_search", "1")) == "1"


def noresult_group_enabled():
    return str(get_setting("noresult_group", "0")) == "1"


# =====================================================
# CLIENT + STATE
# =====================================================
app = Client(
    "autofilter_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=DATA_DIR,
    parse_mode=ParseMode.DISABLED,
)

BOT_USERNAME = ""
JOINED = {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}
searches = {}          # search id -> {"q", "uid", "pm"}
last_search = {}       # user id -> time of the last search
index_job = {"running": False, "stop": False}
background_tasks = []

# =====================================================
# TEXT + SEARCH HELPERS
# =====================================================


def normalize(text):
    """Lower-case and turn dots, underscores, dashes and brackets into spaces."""
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def tokens_from(query):
    return [t for t in normalize(query).split() if len(t) >= 2][:8]


def human_size(num):
    size = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def is_admin_id(user_id):
    return user_id in ADMIN_IDS


def is_admin(message):
    return bool(message.from_user and is_admin_id(message.from_user.id))


def add_file_from_message(message):
    """Add one channel message to the index. Returns 'added', 'duplicate' or None (no file)."""
    for kind in ("document", "video", "audio"):
        media = getattr(message, kind, None)
        if media:
            break
    else:
        return None

    caption = (message.caption or "").strip()
    name = (getattr(media, "file_name", None) or "").strip()
    if not name:
        name = (caption.splitlines()[0][:80] if caption else f"{kind}_{message.id}")

    cur = db.execute(
        "INSERT OR IGNORE INTO files(chat_id, message_id, unique_id, file_name, caption, file_size, kind, added_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (message.chat.id, message.id, media.file_unique_id, name, caption[:500],
         getattr(media, "file_size", 0) or 0, kind, int(time.time())),
    )
    if cur.rowcount == 0:
        db.commit()
        return "duplicate"
    db.execute(
        "INSERT INTO files_fts(rowid, text) VALUES(?, ?)",
        (cur.lastrowid, normalize(f"{name} {caption[:300]}")),
    )
    db.commit()
    return "added"


def remove_files(file_ids):
    db.executemany("DELETE FROM files_fts WHERE rowid=?", [(i,) for i in file_ids])
    db.executemany("DELETE FROM files WHERE id=?", [(i,) for i in file_ids])
    db.commit()


def run_search(query, page):
    tokens = tokens_from(query)
    if not tokens:
        return 0, []
    # Every token is quoted and made of letters/digits only, so user text cannot break the query syntax
    match = " ".join(f'"{t}"*' for t in tokens)
    total = q_one("SELECT COUNT(*) AS c FROM files_fts WHERE files_fts MATCH ?", (match,))["c"]
    rows = q_all(
        "SELECT f.* FROM files_fts JOIN files f ON f.id = files_fts.rowid "
        "WHERE files_fts MATCH ? ORDER BY files_fts.rank LIMIT ? OFFSET ?",
        (match, PER_PAGE, (page - 1) * PER_PAGE),
    )
    return total, rows


def new_search(query, uid, pm):
    if len(searches) > 1000:
        for key in list(searches)[:200]:
            searches.pop(key, None)
    sid = secrets.token_urlsafe(4)
    searches[sid] = {"q": query, "uid": uid, "pm": pm}
    return sid


def build_results(sid, query, total, rows, page, pm):
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    buttons = []
    for r in rows:
        label = f"[{human_size(r['file_size'])}] {r['file_name']}"[:60]
        if pm:
            buttons.append([InlineKeyboardButton(label, callback_data=f"g:{r['id']}")])
        else:
            buttons.append([InlineKeyboardButton(label, url=f"https://t.me/{BOT_USERNAME}?start=f_{r['id']}")])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"p:{sid}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page}/{pages}", callback_data="noop"))
    if page < pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"p:{sid}:{page + 1}"))
    buttons.append(nav)
    buttons.append([InlineKeyboardButton("❌ Close", callback_data=f"x:{sid}")])
    text = f"🔎 Results for: {query[:60]}\n📄 {total} file(s) found"
    return text, InlineKeyboardMarkup(buttons)


def schedule_delete(chat_id, message_ids, minutes=None, seconds=None):
    delay = (minutes or 0) * 60 + (seconds or 0)
    if delay <= 0:
        return
    when = int(time.time()) + delay
    for mid in message_ids:
        db.execute("INSERT INTO deletions(chat_id, message_id, delete_at) VALUES(?,?,?)", (chat_id, mid, when))
    db.commit()


async def safe_send(client, chat_id, text, **kwargs):
    try:
        return await client.send_message(chat_id, text, **kwargs)
    except Exception as e:
        log.warning("Send error to %s: %r", chat_id, e)
        return None


def render_caption(row):
    """Custom caption template, or None to keep the original caption."""
    template = get_setting("caption", "")
    if not template:
        return None
    text = (
        template.replace("{filename}", row["file_name"])
        .replace("{size}", human_size(row["file_size"]))
        .replace("{caption}", row["caption"] or "")
    )
    return text[:1024]


# =====================================================
# FORCE SUBSCRIBE
# =====================================================
async def missing_fsub(client, user_id):
    missing = []
    for row in q_all("SELECT chat_id, title, link FROM fsub"):
        try:
            member = await client.get_chat_member(row["chat_id"], user_id)
            joined = member.status in JOINED or (
                member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False)
            )
            if not joined:
                missing.append(row)
        except UserNotParticipant:
            missing.append(row)
        except Exception as e:
            log.warning("Force-sub check failed for %s: %r", row["chat_id"], e)   # never lock everyone out
    return missing


def join_markup(missing, file_id):
    buttons = [[InlineKeyboardButton(f"📢 Join {m['title'] or 'channel'}", url=m["link"])] for m in missing]
    buttons.append([InlineKeyboardButton("✅ Try again", url=f"https://t.me/{BOT_USERNAME}?start=f_{file_id}")])
    return InlineKeyboardMarkup(buttons)


# =====================================================
# DELIVERY
# =====================================================
async def deliver_file(client, user_id, row):
    """Returns 'ok', 'blocked' or 'gone'."""
    kwargs = {}
    caption = render_caption(row)
    if caption is not None:
        kwargs["caption"] = caption

    for _ in range(2):
        try:
            copied = await client.copy_message(
                chat_id=user_id,
                from_chat_id=row["chat_id"],
                message_id=row["message_id"],
                protect_content=protect_enabled(),
                **kwargs,
            )
            break
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except (UserIsBlocked, InputUserDeactivated):
            return "blocked"
        except Exception as e:
            log.warning("Copy failed for file %s: %r", row["id"], e)
            if "MESSAGE_ID_INVALID" in str(e) or "MessageIdInvalid" in type(e).__name__:
                remove_files([row["id"]])      # the file was deleted from the channel
            return "gone"
    else:
        return "gone"

    ids = [copied.id]
    minutes = auto_delete_minutes()
    if minutes > 0:
        notice = await safe_send(
            client, user_id,
            f"⏳ This file will be deleted in {minutes} minute(s). Save or forward it now."
        )
        if notice:
            ids.append(notice.id)
        schedule_delete(user_id, ids, minutes=minutes)
    return "ok"


async def deliver_with_checks(client, user_id, file_id):
    """Shared by the /start deep link and the private-chat buttons. Returns a status string."""
    row = q_one("SELECT * FROM files WHERE id=?", (file_id,))
    if not row:
        return "gone"
    if not is_admin_id(user_id):
        missing = await missing_fsub(client, user_id)
        if missing:
            await safe_send(
                client, user_id,
                "🔒 Please join the channel(s) below first, then press 'Try again'.",
                reply_markup=join_markup(missing, file_id),
            )
            return "joinfirst"
    return await deliver_file(client, user_id, row)


# =====================================================
# USER: START + SEARCH
# =====================================================
@app.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    if not message.from_user:
        return
    uid = message.from_user.id
    q_run("INSERT OR IGNORE INTO users(user_id, first_seen) VALUES(?,?)", (uid, int(time.time())))

    if len(message.command) > 1:
        m = re.fullmatch(r"f_(\d+)", message.command[1])
        if not m:
            await message.reply_text("❌ This link is not valid.")
            return
        status = await deliver_with_checks(client, uid, int(m.group(1)))
        if status == "gone":
            await message.reply_text("❌ This file is no longer available.")
        return

    text = "👋 Welcome!\n\nType the name of a file to search for it."
    if is_admin(message):
        text += "\n\nYou are an admin. Use /help to see the admin commands."
    await message.reply_text(text)


@app.on_message(filters.command("myid"))
async def my_id(client, message):
    if message.from_user:
        await message.reply_text(f"🆔 {message.from_user.id}")


@app.on_message(filters.text & (filters.group | filters.private) & ~filters.regex(r"^[/!.]"))
async def on_text(client, message):
    if not message.from_user:
        return
    uid = message.from_user.id
    pm = message.chat.type == ChatType.PRIVATE

    if pm:
        if not pm_search_enabled() and not is_admin_id(uid):
            return
    elif not q_one("SELECT 1 FROM groups WHERE chat_id=?", (message.chat.id,)):
        return   # not an authorized group

    query = message.text.strip()
    if not tokens_from(query):
        if pm:
            await message.reply_text("Please type at least 2 letters of the name.")
        return
    if not pm and len(normalize(query).replace(" ", "")) < 3:
        return   # ordinary short chat like "hi" or "ok" is not a search

    now = time.monotonic()
    if now - last_search.get(uid, 0) < SEARCH_COOLDOWN:
        return
    last_search[uid] = now
    q_run("INSERT OR IGNORE INTO users(user_id, first_seen) VALUES(?,?)", (uid, int(time.time())))

    total, rows = run_search(query, 1)
    if not rows:
        # In groups, stay silent by default: normal chat would otherwise fill the group with "not found"
        if pm or noresult_group_enabled():
            reply = await message.reply_text(f"❌ No files found for: {query[:60]}")
            if not pm and reply:
                schedule_delete(message.chat.id, [reply.id], seconds=20)
        return

    sid = new_search(query, uid, pm)
    text, markup = build_results(sid, query, total, rows, 1, pm)
    reply = await message.reply_text(text, reply_markup=markup)
    if not pm and reply and result_delete_minutes() > 0:
        schedule_delete(message.chat.id, [reply.id], minutes=result_delete_minutes())


@app.on_callback_query(filters.regex(r"^(p:|x:|g:|noop)"))
async def on_callback(client, query):
    data = query.data
    uid = query.from_user.id

    if data == "noop":
        await query.answer()
        return

    if data.startswith("g:"):
        status = await deliver_with_checks(client, uid, int(data.split(":")[1]))
        if status == "ok":
            await query.answer("📤 Sent!")
        elif status == "joinfirst":
            await query.answer("Join the channel(s) first.", show_alert=True)
        elif status == "blocked":
            await query.answer()
        else:
            await query.answer("This file is no longer available.", show_alert=True)
        return

    parts = data.split(":")
    sid = parts[1] if len(parts) > 1 else ""
    s = searches.get(sid)
    if not s:
        await query.answer("This search has expired. Please search again.", show_alert=True)
        return
    if uid != s["uid"] and not is_admin_id(uid):
        await query.answer("This is not your search.", show_alert=True)
        return

    if data.startswith("x:"):
        searches.pop(sid, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer()
        return

    page = max(1, int(parts[2]))
    total, rows = run_search(s["q"], page)
    if not rows:
        await query.answer("No more results.", show_alert=True)
        return
    text, markup = build_results(sid, s["q"], total, rows, page, s["pm"])
    try:
        await query.message.edit_text(text, reply_markup=markup)
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            log.warning("Page edit error: %r", e)
    await query.answer()


# =====================================================
# AUTO-INDEX NEW CHANNEL POSTS
# =====================================================
@app.on_message(filters.channel & (filters.document | filters.video | filters.audio))
async def on_channel_post(client, message):
    if q_one("SELECT 1 FROM index_channels WHERE chat_id=?", (message.chat.id,)):
        add_file_from_message(message)


# =====================================================
# ADMIN: INDEXING
# =====================================================
async def index_channel(client, chat_id, last_id, status):
    index_job.update(running=True, stop=False)
    added = duplicate = scanned = 0
    last_edit = 0.0
    try:
        for start in range(1, last_id + 1, 200):
            if index_job["stop"]:
                break
            ids = list(range(start, min(start + 200, last_id + 1)))
            msgs = []
            for _ in range(3):
                try:
                    msgs = await client.get_messages(chat_id, ids)
                    break
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                except Exception as e:
                    log.warning("get_messages failed at %s: %r", start, e)
                    break
            for m in msgs or []:
                if not m or getattr(m, "empty", False):
                    continue
                result = add_file_from_message(m)
                if result == "added":
                    added += 1
                elif result == "duplicate":
                    duplicate += 1
            scanned = ids[-1]

            if time.monotonic() - last_edit > 5:
                last_edit = time.monotonic()
                try:
                    await status.edit_text(f"⏳ Indexing...\n\nScanned up to message {scanned} of {last_id}\n✅ New files: {added}\n♻️ Already known: {duplicate}")
                except Exception:
                    pass
            await asyncio.sleep(1)

        stopped = index_job["stop"]
        await status.edit_text(
            ("🛑 Indexing stopped.\n\n" if stopped else "✅ Indexing finished!\n\n")
            + f"Scanned up to message {scanned} of {last_id}\n✅ New files: {added}\n♻️ Already known: {duplicate}"
        )
    except Exception as e:
        log.error("Index error: %r", e)
        try:
            await status.edit_text(f"❌ Indexing failed: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        index_job.update(running=False, stop=False)


@app.on_message(filters.command(["addindex", "index"]) & filters.private)
async def addindex_command(client, message):
    if not is_admin(message):
        return
    usage = (
        "Usage: /addindex CHAT_ID LAST_MESSAGE_ID\n\n"
        "Example: /addindex -1001234567890 5200\n"
        "LAST_MESSAGE_ID is the number at the end of the link of the newest message in the channel "
        "(t.me/c/1234567890/5200)."
    )
    if len(message.command) < 3 or not message.command[1].lstrip("-").isdigit() or not message.command[2].isdigit():
        await message.reply_text(usage)
        return
    if index_job["running"]:
        await message.reply_text("⏳ An indexing job is already running. Use /stopindex to stop it.")
        return

    chat_id, last_id = int(message.command[1]), int(message.command[2])
    if last_id < 1 or last_id > 5_000_000:
        await message.reply_text("❌ LAST_MESSAGE_ID looks wrong.")
        return
    try:
        chat = await client.get_chat(chat_id)
        me = await client.get_chat_member(chat_id, "me")
    except Exception as e:
        await message.reply_text(f"❌ Cannot access that channel. Add the bot as an admin there first.\n\n{str(e)[:300]}")
        return
    if me.status != ChatMemberStatus.ADMINISTRATOR:
        await message.reply_text("❌ The bot must be an admin in that channel.")
        return

    q_run(
        "INSERT INTO index_channels(chat_id, title) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
        (chat_id, chat.title),
    )
    status = await message.reply_text(f"⏳ Indexing {chat.title}...")
    index_job.update(running=True, stop=False)   # reserve the slot before the task starts
    background_tasks.append(asyncio.create_task(index_channel(client, chat_id, last_id, status)))


@app.on_message(filters.command("stopindex") & filters.private)
async def stopindex_command(client, message):
    if not is_admin(message):
        return
    if not index_job["running"]:
        await message.reply_text("No indexing job is running.")
        return
    index_job["stop"] = True
    await message.reply_text("🛑 Stopping after the current batch...")


@app.on_message(filters.command("channels") & filters.private)
async def channels_command(client, message):
    if not is_admin(message):
        return
    rows = q_all("SELECT c.chat_id, c.title, (SELECT COUNT(*) FROM files f WHERE f.chat_id=c.chat_id) AS n FROM index_channels c")
    if not rows:
        await message.reply_text("No channels yet. Use /addindex.")
        return
    await message.reply_text("📺 Indexed channels\n\n" + "\n".join(f"• {r['title']} ({r['chat_id']}) - {r['n']} files" for r in rows))


@app.on_message(filters.command("removechannel") & filters.private)
async def removechannel_command(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].lstrip("-").isdigit():
        await message.reply_text("Usage: /removechannel -1001234567890")
        return
    chat_id = int(message.command[1])
    if not q_one("SELECT 1 FROM index_channels WHERE chat_id=?", (chat_id,)):
        await message.reply_text("❌ That channel is not indexed.")
        return
    ids = [r["id"] for r in q_all("SELECT id FROM files WHERE chat_id=?", (chat_id,))]
    remove_files(ids)
    q_run("DELETE FROM index_channels WHERE chat_id=?", (chat_id,))
    await message.reply_text(f"🗑️ Channel removed and {len(ids)} file(s) deleted from the index.")


# =====================================================
# ADMIN: GROUPS
# =====================================================
@app.on_message(filters.command("authorize") & filters.group)
async def authorize_command(client, message):
    if not is_admin(message):
        return
    q_run(
        "INSERT INTO groups(chat_id, title) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
        (message.chat.id, message.chat.title),
    )
    await message.reply_text("✅ This group is authorized. Members can now type a name to search.")


@app.on_message(filters.command("unauthorize") & filters.group)
async def unauthorize_command(client, message):
    if not is_admin(message):
        return
    q_run("DELETE FROM groups WHERE chat_id=?", (message.chat.id,))
    await message.reply_text("🛑 This group is no longer authorized.")


@app.on_message(filters.command("groups") & filters.private)
async def groups_command(client, message):
    if not is_admin(message):
        return
    rows = q_all("SELECT * FROM groups")
    if not rows:
        await message.reply_text("No authorized groups. Add the bot to a group and send /authorize there.")
        return
    await message.reply_text("👥 Authorized groups\n\n" + "\n".join(f"• {r['title']} ({r['chat_id']})" for r in rows))


# =====================================================
# ADMIN: SETTINGS
# =====================================================
async def number_setting(message, key, label, current, zero_off=True):
    if len(message.command) < 2 or not message.command[1].isdigit():
        await message.reply_text(f"Usage: /{message.command[0]} MINUTES   (0 = off)\nCurrent: {current} minute(s)")
        return
    value = int(message.command[1])
    set_setting(key, value)
    await message.reply_text(f"✅ {label}: " + ("OFF" if value == 0 else f"{value} minute(s)"))


@app.on_message(filters.command("setautodelete") & filters.private)
async def setautodelete_command(client, message):
    if is_admin(message):
        await number_setting(message, "auto_delete", "Delivered files are deleted after", auto_delete_minutes())


@app.on_message(filters.command("setresultdelete") & filters.private)
async def setresultdelete_command(client, message):
    if is_admin(message):
        await number_setting(message, "result_delete", "Result lists in groups are deleted after", result_delete_minutes())


async def on_off_setting(message, key, label, current):
    arg = message.command[1].lower() if len(message.command) > 1 else ""
    if arg not in ("on", "off"):
        await message.reply_text(f"Usage: /{message.command[0]} on|off\nCurrent: {'ON' if current else 'OFF'}")
        return
    set_setting(key, "1" if arg == "on" else "0")
    await message.reply_text(f"✅ {label}: {arg.upper()}")


@app.on_message(filters.command("protect") & filters.private)
async def protect_command(client, message):
    if is_admin(message):
        await on_off_setting(message, "protect", "Protect content", protect_enabled())


@app.on_message(filters.command("pmsearch") & filters.private)
async def pmsearch_command(client, message):
    if is_admin(message):
        await on_off_setting(message, "pm_search", "Search in private chat", pm_search_enabled())


@app.on_message(filters.command("noresultmsg") & filters.private)
async def noresultmsg_command(client, message):
    if is_admin(message):
        await on_off_setting(message, "noresult_group", "'No files found' replies in groups", noresult_group_enabled())


@app.on_message(filters.command("setcaption") & filters.private)
async def setcaption_command(client, message):
    if not is_admin(message):
        return
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        await message.reply_text(
            "Usage: /setcaption TEXT   or   /setcaption off\n"
            "You can use {filename}, {size} and {caption}.\n"
            f"Current: {get_setting('caption') or 'original caption'}"
        )
        return
    value = "" if parts[1].strip().lower() == "off" else parts[1].strip()[:900]
    set_setting("caption", value)
    await message.reply_text("✅ Custom caption saved." if value else "✅ Files keep their original caption.")


@app.on_message(filters.command("addfsub") & filters.private)
async def addfsub_command(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /addfsub -1001234567890   or   /addfsub @channelusername")
        return
    arg = message.command[1]
    target = int(arg) if arg.lstrip("-").isdigit() else arg
    try:
        chat = await client.get_chat(target)
        me = await client.get_chat_member(chat.id, "me")
    except Exception as e:
        await message.reply_text(f"❌ Could not access that chat. Add the bot as an admin first.\n\n{str(e)[:300]}")
        return
    if me.status != ChatMemberStatus.ADMINISTRATOR:
        await message.reply_text("❌ The bot must be an admin there to check who joined.")
        return
    try:
        link = f"https://t.me/{chat.username}" if chat.username else (
            await client.create_chat_invite_link(chat.id, name="autofilter")
        ).invite_link
    except Exception as e:
        await message.reply_text(f"❌ Could not create an invite link. Give the bot 'Invite users via link'.\n\n{str(e)[:300]}")
        return
    q_run(
        "INSERT INTO fsub(chat_id, title, link) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, link=excluded.link",
        (chat.id, chat.title, link),
    )
    await message.reply_text(f"✅ Force-subscribe added: {chat.title}")


@app.on_message(filters.command("delfsub") & filters.private)
async def delfsub_command(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].lstrip("-").isdigit():
        await message.reply_text("Usage: /delfsub -1001234567890")
        return
    cur = q_run("DELETE FROM fsub WHERE chat_id=?", (int(message.command[1]),))
    await message.reply_text("🗑️ Removed." if cur.rowcount else "❌ Not found.")


@app.on_message(filters.command("fsub") & filters.private)
async def fsub_command(client, message):
    if not is_admin(message):
        return
    rows = q_all("SELECT * FROM fsub")
    await message.reply_text(
        "📢 Force-subscribe channels\n\n" + "\n".join(f"• {r['title']} ({r['chat_id']})" for r in rows)
        if rows else "No force-subscribe channels. Add one with /addfsub."
    )


@app.on_message(filters.command("stats") & filters.private)
async def stats_command(client, message):
    if not is_admin(message):
        return
    await message.reply_text(
        "📊 Stats\n\n"
        f"📁 Files indexed: {q_one('SELECT COUNT(*) AS c FROM files')['c']}\n"
        f"📺 Channels: {q_one('SELECT COUNT(*) AS c FROM index_channels')['c']}\n"
        f"👥 Authorized groups: {q_one('SELECT COUNT(*) AS c FROM groups')['c']}\n"
        f"🙋 Users: {q_one('SELECT COUNT(*) AS c FROM users')['c']}\n"
        f"⏳ Auto-delete files: {auto_delete_minutes()} min\n"
        f"🧹 Auto-delete results in groups: {result_delete_minutes()} min\n"
        f"🛡️ Protect content: {'ON' if protect_enabled() else 'OFF'}\n"
        f"💬 Private search: {'ON' if pm_search_enabled() else 'OFF'}\n"
        f"📢 Force-subscribe channels: {q_one('SELECT COUNT(*) AS c FROM fsub')['c']}"
    )


@app.on_message(filters.command("help") & filters.private)
async def help_command(client, message):
    if not is_admin(message):
        return
    await message.reply_text(
        "👑 ADMIN COMMANDS\n\n"
        "INDEX\n"
        "/addindex CHAT_ID LAST_MESSAGE_ID - connect a channel and index its files\n"
        "/stopindex - stop a running index job\n"
        "/channels - list channels\n"
        "/removechannel CHAT_ID - remove a channel and its files\n\n"
        "GROUPS\n"
        "/authorize, /unauthorize - send inside a group\n"
        "/groups - list authorized groups\n"
        "/pmsearch on|off - allow search in private chat\n"
        "/noresultmsg on|off - reply 'No files found' in groups (default off)\n\n"
        "DELIVERY\n"
        "/setautodelete MIN - delete delivered files (0 = off)\n"
        "/setresultdelete MIN - delete result lists in groups\n"
        "/protect on|off - block forward and save\n"
        "/setcaption TEXT|off - custom caption ({filename} {size} {caption})\n"
        "/addfsub CHAT, /delfsub CHAT_ID, /fsub - force-subscribe\n\n"
        "/stats - summary\n"
        "/myid - your Telegram ID"
    )


# =====================================================
# DELETION WORKER
# =====================================================
async def run_deletions(client):
    now = int(time.time())
    rows = q_all("SELECT id, chat_id, message_id FROM deletions WHERE delete_at<=? LIMIT 200", (now,))
    if not rows:
        return
    by_chat = {}
    for r in rows:
        by_chat.setdefault(r["chat_id"], []).append(r["message_id"])
    for chat_id, ids in by_chat.items():
        try:
            await client.delete_messages(chat_id, ids)
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
            return                      # rows stay and are retried next pass
        except Exception as e:
            log.warning("Delete failed in %s: %r", chat_id, e)
    q_run(f"DELETE FROM deletions WHERE id IN ({','.join('?' * len(rows))})", [r["id"] for r in rows])


async def deletion_loop(client):
    while True:
        try:
            await run_deletions(client)
        except Exception as e:
            log.error("Deletion loop error: %r", e)
        await asyncio.sleep(DELETE_CHECK_SECONDS)


# =====================================================
# RUN
# =====================================================
async def main():
    global BOT_USERNAME
    await app.start()
    me = await app.get_me()
    BOT_USERNAME = me.username
    background_tasks.append(asyncio.create_task(deletion_loop(app)))
    log.info("Auto Filter Bot running as @%s | admins=%s | files indexed=%s",
             BOT_USERNAME, sorted(ADMIN_IDS), q_one("SELECT COUNT(*) AS c FROM files")["c"])
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
