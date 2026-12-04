
import os
import sqlite3
import asyncio
import logging
import html
import datetime
import contextvars

from telegram import (
    Update, InlineKeyboardButton as B, InlineKeyboardMarkup as M,
    ReplyKeyboardMarkup, Bot, ReplyParameters
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, TypeHandler, filters
)
from gradio_client import Client

# =========================================================
# CONFIG
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9195872355:AAHwuHpC0GXWElYfSVdXIxpLKsjqStyD7Tk").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in Render Environment Variables")

ADMIN_IDS = [
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "8546199829").split(",")
    if x.strip()
]

H = ParseMode.HTML
DEFAULT_SPACE = ""

RID = contextvars.ContextVar("rid", default=None)

# =========================================================
# REPLY SYSTEM
# =========================================================

def _wrap(name):
    orig = getattr(Bot, name)

    async def f(self, chat_id, *a, **k):
        r = RID.get()

        if r and not k.get("reply_parameters") and not k.get("reply_to_message_id"):
            k["reply_parameters"] = ReplyParameters(
                r,
                allow_sending_without_reply=True
            )

        return await orig(self, chat_id, *a, **k)

    setattr(Bot, name, f)


for _n in ("send_message", "send_photo", "send_video"):
    _wrap(_n)


async def setrid(u, c):
    if u.effective_message:
        RID.set(u.effective_message.message_id)


# =========================================================
# DATABASE
# =========================================================

DB = sqlite3.connect("bot.db", check_same_thread=False)
DB.execute("PRAGMA journal_mode=WAL")

DB.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS banned(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS channels(chat TEXT PRIMARY KEY, link TEXT);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS clones(
    token TEXT PRIMARY KEY,
    owner INTEGER,
    uname TEXT
);
CREATE TABLE IF NOT EXISTS usage(
    id INTEGER,
    day TEXT,
    n INTEGER,
    PRIMARY KEY(id, day)
);
""")

# Add status column to existing databases.
clone_columns = [
    x[1] for x in DB.execute("PRAGMA table_info(clones)").fetchall()
]

if "status" not in clone_columns:
    DB.execute(
        "ALTER TABLE clones ADD COLUMN status TEXT DEFAULT 'active'"
    )

DB.commit()


def q(sql, args=()):
    result = DB.execute(sql, args).fetchall()
    DB.commit()
    return result


def S(key, default=""):
    r = q("SELECT v FROM settings WHERE k=?", (key,))
    return r[0][0] if r and r[0][0] else default


def setS(key, value):
    q(
        "INSERT OR REPLACE INTO settings VALUES(?,?)",
        (key, value)
    )


def is_admin(uid):
    return uid in ADMIN_IDS


def today():
    return datetime.date.today().isoformat()


def used(uid):
    r = q(
        "SELECT n FROM usage WHERE id=? AND day=?",
        (uid, today())
    )
    return r[0][0] if r else 0


def get_clone(uid):
    rows = q(
        "SELECT token, uname, status FROM clones WHERE owner=? LIMIT 1",
        (uid,)
    )
    return rows[0] if rows else None


# =========================================================
# UI TEXT
# =========================================================

WELCOME = (
    "🎬 <b>AI VIDEO STUDIO</b> 🎬\n\n"
    "✨ Turn your words into video\n"
    "⚡ Fast • Free • Easy\n\n"
    "<blockquote>"
    "1️⃣ Send your idea\n"
    "2️⃣ AI creates the video\n"
    "3️⃣ Download &amp; share"
    "</blockquote>\n\n"
    "💡 Just type your prompt below 👇"
)

HELP = (
    "❓ <b>HELP</b>\n\n"
    "✍️ Type any idea, e.g.\n"
    "<code>A cat riding a bike in the rain, cinematic</code>\n\n"
    "⏳ Video generation time depends on the Space\n"
    "📊 Daily free limit applies\n"
    "🤖 Clone Bots = your own bot\n\n"
    "Need help? Tap <b>Contact Admin</b>."
)

GEN = (
    "⏳ <b>Creating your video...</b>\n\n"
    "📝 <i>{p}</i>\n\n"
    "🎞 Please wait..."
)

MENU = ReplyKeyboardMarkup(
    [
        ["🎬 Create Video", "📊 My Usage"],
        ["🤖 Clone Bots", "❓ Help"],
        ["👤 Contact Admin"]
    ],
    resize_keyboard=True,
    input_field_placeholder="Type your video idea..."
)


# =========================================================
# COMMON FUNCTIONS
# =========================================================

async def show(bot, chat, img, text, kb=None):
    if img:
        try:
            return await bot.send_photo(
                chat,
                img,
                caption=text,
                parse_mode=H,
                reply_markup=kb
            )
        except Exception:
            pass

    return await bot.send_message(
        chat,
        text,
        parse_mode=H,
        reply_markup=kb
    )


async def missing(bot, uid):
    result = []

    if is_admin(uid):
        return result

    for chat, link in q("SELECT chat,link FROM channels"):
        try:
            member = await bot.get_chat_member(chat, uid)

            if member.status in ("left", "kicked"):
                result.append((chat, link))

        except Exception as e:
            logging.warning("Force join check: %s", e)

    return result


async def gate(bot, chat, uid, code="home"):
    miss = await missing(bot, uid)

    if not miss:
        return True

    rows = [
        [B(f"📢 Join Channel {i+1}", url=link)]
        for i, (channel, link) in enumerate(miss)
    ]

    rows.append([
        B("✅ I Joined", callback_data=f"chk:{code}")
    ])

    await show(
        bot,
        chat,
        S("join_img"),
        "🔒 <b>FORCE JOIN</b>\n\n"
        "Join all channels below, then tap <b>I Joined</b> ✅",
        M(rows)
    )

    return False


# =========================================================
# VIDEO GENERATION
# =========================================================

def find_video(value):
    if isinstance(value, str):
        if value.lower().endswith((".mp4", ".webm", ".mov")):
            return value

    if isinstance(value, dict):
        for v in value.values():
            result = find_video(v)
            if result:
                return result

    if isinstance(value, (list, tuple)):
        for v in value:
            result = find_video(v)
            if result:
                return result

    return None


def make_video(prompt, clone=False):
    if clone:
        token = S("clone_hf_token") or S("hf_token") or None
        spaces = S("clone_spaces") or S("spaces", DEFAULT_SPACE)
    else:
        token = S("hf_token") or None
        spaces = S("spaces", DEFAULT_SPACE)

    lines = [
        x.strip()
        for x in spaces.splitlines()
        if x.strip()
    ]

    if not lines:
        raise RuntimeError("No Hugging Face Space configured.")

    error = "No working Space found."

    for line in lines:
        space, _, api = line.partition("|")

        try:
            client = Client(space.strip(), token=token)

            apis = [api.strip()] if api.strip() else []

            if not apis:
                info = client.view_api(
                    return_format="dict",
                    print_info=False
                )

                endpoints = info.get("named_endpoints", {})

                video_apis = []

                for name, details in endpoints.items():
                    returns = details.get("returns", [])

                    if any(
                        x.get("component") == "Video"
                        for x in returns
                    ):
                        video_apis.append(name)

                apis = video_apis or list(endpoints.keys())

            for endpoint in apis:
                try:
                    result = client.predict(
                        prompt,
                        api_name=endpoint
                    )

                    path = find_video(result)

                    if path:
                        return path

                    error = "Space returned no video file."

                except Exception as e:
                    error = str(e)

        except Exception as e:
            error = str(e)

    raise RuntimeError(error[:300])


SEM = asyncio.Semaphore(2)


async def generate(bot, chat, uid, prompt):
    if q("SELECT 1 FROM banned WHERE id=?", (uid,)):
        return await bot.send_message(chat, "🚫 You are banned.")

    if not await gate(bot, chat, uid):
        return

    limit = int(S("limit", "5"))

    if not is_admin(uid) and used(uid) >= limit:
        return await bot.send_message(
            chat,
            f"⚠️ Daily limit reached ({limit}/day). Come back tomorrow! 🌙"
        )

    status = await show(
        bot,
        chat,
        S("gen_img"),
        GEN.format(p=html.escape(prompt[:300]))
    )

    try:
        async with SEM:
            path = await asyncio.wait_for(
                asyncio.to_thread(
                    make_video,
                    prompt,
                    bot.username != S("main_username")
                ),
                timeout=900
            )

        if not os.path.isfile(path):
            raise RuntimeError("Generated video file not found.")

        q(
            """
            INSERT INTO usage VALUES(?,?,1)
            ON CONFLICT(id,day) DO UPDATE SET n=n+1
            """,
            (uid, today())
        )

        with open(path, "rb") as video:
            await bot.send_video(
                chat,
                video,
                supports_streaming=True,
                read_timeout=180,
                write_timeout=180,
                caption=(
                    "🎬 <b>Your video is ready!</b>\n\n"
                    f"📝 <i>{html.escape(prompt[:300])}</i>\n\n"
                    f"🤖 @{bot.username}"
                ),
                parse_mode=H
            )

    except Exception as e:
        logging.exception("Video generation failed")
        await bot.send_message(
            chat,
            f"❌ Failed: {html.escape(str(e)[:200])}\nTry again later."
        )

    finally:
        try:
            await status.delete()
        except Exception:
            pass


# =========================================================
# CLONE MANAGEMENT
# =========================================================

CLONES = {}


def clone_settings_kb(status):
    if status == "active":
        buttons = [
            [B("⏸ Stop Bot", callback_data="cl:stop")]
        ]
    else:
        buttons = [
            [B("▶ Restart Bot", callback_data="cl:restart")]
        ]

    buttons.append([
        B("🗑 Delete Clone", callback_data="cl:delete")
    ])

    buttons.append([
        B("🔄 Refresh", callback_data="cl:settings")
    ])

    return M(buttons)


async def clone_panel(bot, chat, uid):
    main = S("main_username")

    if bot.username != main:
        return await bot.send_message(
            chat,
            "🤖 <b>CLONE YOUR BOT</b>\n\n"
            "Manage your bot from the main bot 👇",
            parse_mode=H,
            reply_markup=M([
                [B("🤖 Open Main Bot", url=f"https://t.me/{main}?start=clone")]
            ])
        )

    clone = get_clone(uid)

    if clone:
        return await show_clone_settings(bot, chat, uid)

    await bot.send_message(
        chat,
        "🤖 <b>CLONE YOUR BOT</b>\n\n"
        "You can create only ONE clone bot.\n\n"
        "1️⃣ Open @BotFather → /newbot\n"
        "2️⃣ Create your bot\n"
        "3️⃣ Copy your API token\n"
        "4️⃣ Tap Add Clone below",
        parse_mode=H,
        reply_markup=M([
            [B("➕ Add Clone", callback_data="clone_add")]
        ])
    )


async def show_clone_settings(bot, chat, uid):
    clone = get_clone(uid)

    if not clone:
        return await bot.send_message(
            chat,
            "❌ You do not have a Clone Bot.\n"
            "Create one using Add Clone."
        )

    token, username, status = clone

    state = (
        "🟢 Active"
        if status == "active"
        else "🔴 Stopped"
    )

    await bot.send_message(
        chat,
        "⚙️ <b>CLONE BOT SETTINGS</b>\n\n"
        f"🤖 Bot: @{html.escape(username)}\n"
        f"📡 Status: {state}\n\n"
        "Choose an action below:",
        parse_mode=H,
        reply_markup=clone_settings_kb(status)
    )


async def stop_clone(uid):
    clone = get_clone(uid)

    if not clone:
        return False

    token = clone[0]
    app = CLONES.get(token)

    if app:
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            logging.exception("Clone stop failed")

        CLONES.pop(token, None)

    q(
        "UPDATE clones SET status='stopped' WHERE owner=?",
        (uid,)
    )

    return True


async def restart_clone(uid):
    clone = get_clone(uid)

    if not clone:
        return False

    token = clone[0]

    if token in CLONES:
        await stop_clone(uid)

    try:
        await run_clone(token)

        q(
            "UPDATE clones SET status='active' WHERE owner=?",
            (uid,)
        )

        return True

    except Exception:
        logging.exception("Clone restart failed")
        return False


async def delete_clone(uid):
    clone = get_clone(uid)

    if not clone:
        return False

    token = clone[0]

    await stop_clone(uid)

    q(
        "DELETE FROM clones WHERE owner=?",
        (uid,)
    )

    return True


# =========================================================
# WELCOME AND START
# =========================================================

CLONE_NOTE = (
    "\n\n🤖 <b>Want your own AI video bot?</b>\n"
    "Tap <b>Clone Your Bot</b> below."
)


def clone_kb(bot):
    main = S("main_username")

    if bot.username == main:
        return M([
            [B("🤖 Clone Your Bot", callback_data="clone")]
        ])

    return M([
        [
            B(
                "🤖 Clone Your Bot",
                url=f"https://t.me/{main}?start=clone"
            )
        ]
    ])


async def welcome(bot, chat):
    await show(
        bot,
        chat,
        S("welcome_img"),
        S("welcome_txt", WELCOME) + CLONE_NOTE,
        clone_kb(bot)
    )

    await bot.send_message(
        chat,
        "👇 Choose an option",
        reply_markup=MENU
    )


async def start(u, c):
    uid = u.effective_user.id
    chat = u.effective_chat.id

    q("INSERT OR IGNORE INTO users VALUES(?)", (uid,))

    code = (
        "clone"
        if c.args and c.args[0] == "clone"
        else "home"
    )

    if await gate(c.bot, chat, uid, code):
        if code == "clone":
            await clone_panel(c.bot, chat, uid)
        else:
            await welcome(c.bot, chat)


# =========================================================
# ADMIN PANEL
# =========================================================

def admin_kb():
    b = lambda text, data: B(text, callback_data="adm:" + data)

    return M([
        [b("📊 Stats", "stats"), b("📣 Broadcast", "bc")],
        [b("➕ Add Channel", "addch"), b("➖ Remove Channel", "rmch")],
        [b("🖼 Welcome Image", "welcome_img"), b("🗑 Remove", "rm_welcome_img")],
        [b("🖼 Help Image", "help_img"), b("🗑 Remove", "rm_help_img")],
        [b("🖼 Force-Join Image", "join_img"), b("🗑 Remove", "rm_join_img")],
        [b("🖼 Generating Image", "gen_img"), b("🗑 Remove", "rm_gen_img")],
        [b("✏️ Welcome Text", "welcome_txt"), b("✏️ Help Text", "help_txt")],
        [b("👤 Contact Link", "contact"), b("📋 Channels", "chlist")],
        [b("🔑 HF Token", "hf_token"), b("🎞 Video Spaces", "spaces")],
        [b("🔑 Clone HF Token", "clone_hf_token"), b("🎞 Clone Spaces", "clone_spaces")],
        [b("📅 Daily Limit", "limit"), b("🚫 Ban", "ban"), b("✅ Unban", "unban")]
    ])


PROMPTS = {
    "welcome_img": "Send the new WELCOME image 🖼",
    "help_img": "Send the new HELP image 🖼",
    "join_img": "Send the new FORCE-JOIN image 🖼",
    "gen_img": "Send the new GENERATING image 🖼",
    "welcome_txt": "Send new welcome text (HTML allowed)",
    "help_txt": "Send new help text (HTML allowed)",
    "contact": "Send admin contact link",
    "addch": "Send: @channel https://t.me/channel\nBot must be admin there.",
    "rmch": "Send channel username or ID to remove",
    "bc": "Send the message to broadcast 📣",
    "hf_token": "Send Hugging Face token",
    "spaces": "Send Space name or Space|/api_name",
    "clone_hf_token": "Send Clone Hugging Face token",
    "clone_spaces": "Send Clone Space name or Space|/api_name",
    "limit": "Send daily video limit number",
    "ban": "Send user ID to ban",
    "unban": "Send user ID to unban"
}


async def admin(u, c):
    if is_admin(u.effective_user.id):
        await u.message.reply_text(
            "👑 <b>ADMIN PANEL</b>",
            parse_mode=H,
            reply_markup=admin_kb()
        )


async def cb(u, c):
    query = u.callback_query
    data = query.data
    uid = query.from_user.id
    chat = query.message.chat_id

    # Force join
    if data.startswith("chk:"):
        if await missing(c.bot, uid):
            return await query.answer(
                "❌ Join all channels first!",
                show_alert=True
            )

        await query.message.delete()

        if data == "chk:clone":
            return await clone_panel(c.bot, chat, uid)

        return await welcome(c.bot, chat)

    # Clone management
    if data.startswith("cl:"):
        if not await gate(c.bot, chat, uid):
            return await query.answer(
                "Join required channels first.",
                show_alert=True
            )

        action = data[3:]
        clone = get_clone(uid)

        if not clone:
            await query.answer("You do not have a clone.", show_alert=True)
            return await clone_panel(c.bot, chat, uid)

        if action == "settings":
            await query.answer("Settings refreshed")
            return await show_clone_settings(c.bot, chat, uid)

        if action == "stop":
            if clone[2] == "stopped":
                return await query.answer("Bot is already stopped.")

            await query.answer("Stopping clone...")
            ok = await stop_clone(uid)

            if ok:
                await query.message.edit_text(
                    "⚙️ <b>CLONE BOT SETTINGS</b>\n\n"
                    f"🤖 @{html.escape(clone[1])}\n"
                    "🔴 Status: Stopped",
                    parse_mode=H,
                    reply_markup=clone_settings_kb("stopped")
                )

            return

        if action == "restart":
            await query.answer("Restarting clone...")
            ok = await restart_clone(uid)

            if ok:
                await query.message.edit_text(
                    "⚙️ <b>CLONE BOT SETTINGS</b>\n\n"
                    f"🤖 @{html.escape(clone[1])}\n"
                    "🟢 Status: Active",
                    parse_mode=H,
                    reply_markup=clone_settings_kb("active")
                )
            else:
                await query.message.reply_text(
                    "❌ Could not restart the clone. Check Render logs."
                )

            return

        if action == "delete":
            await query.answer()
            return await query.message.reply_text(
                "⚠️ <b>DELETE CLONE BOT?</b>\n\n"
                "This will stop and remove your registered clone.",
                parse_mode=H,
                reply_markup=M([
                    [
                        B("✅ Confirm Delete", callback_data="cl:confirm_delete"),
                        B("❌ Cancel", callback_data="cl:settings")
                    ]
                ])
            )

        if action == "confirm_delete":
            await query.answer("Deleting clone...")
            ok = await delete_clone(uid)

            if ok:
                return await query.message.edit_text(
                    "🗑 <b>CLONE DELETED</b>\n\n"
                    "Your Clone Bot has been removed.\n"
                    "You can create a new Clone Bot now.",
                    parse_mode=H,
                    reply_markup=M([
                        [B("➕ Add New Clone", callback_data="clone_add")]
                    ])
                )

            return await query.message.reply_text("❌ Clone not found.")

    # Clone buttons
    if data == "clone":
        await query.answer()
        return await clone_panel(c.bot, chat, uid)

    if data == "clone_add":
        await query.answer()

        if get_clone(uid):
            return await show_clone_settings(c.bot, chat, uid)

        c.user_data["wait"] = "token"

        return await query.message.reply_text(
            "🔑 Send your new bot API token from @BotFather:"
        )

    # Admin panel
    if not data.startswith("adm:") or not is_admin(uid):
        return await query.answer()

    action = data[4:]

    if action == "stats":
        count = lambda table: q(
            f"SELECT COUNT(*) FROM {table}"
        )[0][0]

        videos = q(
            "SELECT COALESCE(SUM(n),0) FROM usage WHERE day=?",
            (today(),)
        )[0][0]

        return await query.answer(
            f"👥 Users: {count('users')}\n"
            f"🎬 Videos today: {videos}\n"
            f"📢 Channels: {count('channels')}\n"
            f"🤖 Clones: {count('clones')}\n"
            f"🚫 Banned: {count('banned')}",
            show_alert=True
        )

    if action == "chlist":
        text = "\n".join(
            f"{ch} → {link}"
            for ch, link in q("SELECT * FROM channels")
        ) or "None"

        return await query.message.reply_text("📢 Channels:\n" + text)

    if action.startswith("rm_"):
        setS(action[3:], "")
        return await query.answer("✅ Removed", show_alert=True)

    c.user_data["wait"] = action

    await query.answer()

    await query.message.reply_text(
        PROMPTS[action],
        parse_mode=H
    )


# =========================================================
# ADMIN INPUT
# =========================================================

async def admin_input(m, action, text):
    if action == "bc":
        sent = 0

        for (uid,) in q("SELECT id FROM users"):
            try:
                await m.copy(uid)
                sent += 1
            except Exception:
                pass

        return await m.reply_text(f"📣 Sent to {sent} users")

    if action.endswith("_img"):
        if m.photo:
            setS(action, m.photo[-1].file_id)
            return await m.reply_text("✅ Image updated")

        return await m.reply_text("❌ Send a photo")

    if action in ("welcome_txt", "help_txt"):
        setS(action, m.text_html)

    elif action in (
        "contact", "hf_token", "spaces", "limit",
        "clone_hf_token", "clone_spaces"
    ):
        setS(action, text.strip())

    elif action == "addch":
        parts = text.split()

        if not parts:
            return await m.reply_text("❌ Invalid channel details")

        link = (
            parts[1]
            if len(parts) > 1
            else f"https://t.me/{parts[0].lstrip('@')}"
        )

        q(
            "INSERT OR REPLACE INTO channels VALUES(?,?)",
            (parts[0], link)
        )

    elif action == "rmch":
        q("DELETE FROM channels WHERE chat=?", (text.strip(),))

    elif action == "ban":
        q(
            "INSERT OR IGNORE INTO banned VALUES(?)",
            (int(text),)
        )

    elif action == "unban":
        q("DELETE FROM banned WHERE id=?", (int(text),))

    await m.reply_text("✅ Saved")


# =========================================================
# MESSAGE HANDLER
# =========================================================

async def anymsg(u, c):
    m = u.message
    uid = u.effective_user.id
    chat = u.effective_chat.id

    waiting = c.user_data.pop("wait", None)
    text = m.text or ""

    q("INSERT OR IGNORE INTO users VALUES(?)", (uid,))

    # Add Clone
    if waiting == "token":
        if get_clone(uid):
            return await m.reply_text(
                "⚠️ You already have one Clone Bot.\n"
                "Open Clone Settings to manage it."
            )

        token = text.strip()

        try:
            test_bot = Bot(token)

            try:
                me = await test_bot.get_me()
            finally:
                await test_bot.shutdown()

            # Check duplicate token
            if q("SELECT 1 FROM clones WHERE token=?", (token,)):
                return await m.reply_text(
                    "⚠️ This bot is already registered."
                )

            # Start bot before saving
            await run_clone(token)

            q(
                """
                INSERT INTO clones(token,owner,uname,status)
                VALUES(?,?,?,'active')
                """,
                (token, uid, me.username)
            )

            return await m.reply_text(
                f"✅ Clone bot @{me.username} is LIVE! 🎉\n\n"
                "You can manage it from Clone Settings."
            )

        except Exception as e:
            logging.exception("Clone creation failed")

            return await m.reply_text(
                f"❌ Clone failed: {html.escape(str(e)[:200])}"
            )

    # Admin input
    if waiting and is_admin(uid):
        try:
            return await admin_input(m, waiting, text)
        except Exception as e:
            return await m.reply_text(
                f"❌ Error: {html.escape(str(e)[:200])}"
            )

    if text == "🎬 Create Video":
        return await m.reply_text(
            "✍️ <b>Send your video idea</b> now.\n\n"
            "Example: <code>A dragon flying over snowy mountains, cinematic</code>",
            parse_mode=H
        )

    if text == "📊 My Usage":
        return await m.reply_text(
            f"📊 Today: <b>{used(uid)}/{S('limit', '5')}</b> videos",
            parse_mode=H
        )

    if text == "❓ Help":
        return await show(
            c.bot, chat, S("help_img"), S("help_txt", HELP)
        )

    if text == "👤 Contact Admin":
        link = S("contact")

        if link:
            return await m.reply_text(
                "👤 <b>Contact Admin</b>",
                parse_mode=H,
                reply_markup=M([
                    [B("💬 Message Admin", url=link)]
                ])
            )

        return await m.reply_text("Admin contact not set.")

    if text == "🤖 Clone Bots":
        return await clone_panel(c.bot, chat, uid)

    if len(text) >= 5:
        return c.application.create_task(
            generate(c.bot, chat, uid, text)
        )

    await m.reply_text(
        "✍️ Send a longer video idea (min 5 characters).",
        reply_markup=MENU
    )


# =========================================================
# HANDLERS
# =========================================================

CLONES = {}


def add(app):
    app.add_handler(TypeHandler(Update, setrid), group=-1)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))

    app.add_handler(CallbackQueryHandler(cb))

    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, anymsg)
    )


# =========================================================
# START / STOP CLONE APPLICATIONS
# =========================================================

async def run_clone(token):
    if token in CLONES:
        return CLONES[token]

    app = Application.builder().token(token).build()
    add(app)

    try:
        await app.initialize()
        await app.start()
        await app.updater.start_polling()

        CLONES[token] = app

        logging.info("Clone started: %s", token[:8])

        return app

    except Exception:
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass

        raise


async def restore_clones():
    for token, owner, username, status in q(
        "SELECT token,owner,uname,status FROM clones"
    ):
        if status == "active":
            try:
                await run_clone(token)
            except Exception:
                logging.exception("Clone restore failed: %s", username)


# =========================================================
# RENDER HEALTH SERVER
# =========================================================

async def health_handler(reader, writer):
    try:
        await reader.read(4096)

        body = b"OK"

        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: 2\r\n"
            b"Connection: close\r\n\r\n"
            + body
        )

        writer.write(response)
        await writer.drain()

    except Exception:
        pass

    finally:
        writer.close()

        try:
            await writer.wait_closed()
        except Exception:
            pass


# =========================================================
# MAIN
# =========================================================

async def main():
    port = int(os.environ.get("PORT", "10000"))

    server = await asyncio.start_server(
        health_handler,
        "0.0.0.0",
        port
    )

    app = Application.builder().token(BOT_TOKEN).build()
    add(app)

    try:
        await app.initialize()

        me = await app.bot.get_me()

        setS("main_username", me.username)

        await app.start()
        await app.updater.start_polling()

        await restore_clones()

        logging.info(
            "Main bot @%s started on port %s",
            me.username,
            port
        )

        async with server:
            await asyncio.Event().wait()

    finally:
        for token, clone_app in list(CLONES.items()):
            try:
                await clone_app.updater.stop()
                await clone_app.stop()
                await clone_app.shutdown()
            except Exception:
                logging.exception("Clone shutdown failed")

        CLONES.clear()

        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass

        server.close()
        await server.wait_closed()

        DB.close()


if __name__ == "__main__":
    asyncio.run(main())
