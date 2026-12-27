import asyncio
import csv
import io
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
import yt_dlp
from shazamio import Shazam

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
DOWNLOAD_DIR = "downloads"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable o'rnatilmagan!")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                is_blocked INTEGER DEFAULT 0,
                joined_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def upsert_user(user: types.User):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, is_blocked, joined_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
            """,
            (user.id, user.username or "", user.full_name or "", now),
        )
        conn.commit()


def is_user_blocked(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT is_blocked FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return bool(row and row[0] == 1)


def set_user_blocked(user_id: int, blocked: bool) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "UPDATE users SET is_blocked = ? WHERE user_id = ?",
            (1 if blocked else 0, user_id),
        )
        conn.commit()
        return cur.rowcount > 0


def log_event(user_id: int, event_type: str):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO stats (user_id, event_type, created_at) VALUES (?, ?, ?)",
            (user_id, event_type, now),
        )
        conn.commit()


def get_stats():
    today = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        blocked_users = conn.execute(
            "SELECT COUNT(*) FROM users WHERE is_blocked = 1"
        ).fetchone()[0]
        today_users = conn.execute(
            "SELECT COUNT(*) FROM users WHERE joined_at LIKE ?", (f"{today}%",)
        ).fetchone()[0]
        downloads_cnt = conn.execute(
            "SELECT COUNT(*) FROM stats WHERE event_type = 'download'"
        ).fetchone()[0]
        songs_cnt = conn.execute(
            "SELECT COUNT(*) FROM stats WHERE event_type = 'music'"
        ).fetchone()[0]
    return {
        "total_users": total_users,
        "blocked_users": blocked_users,
        "today_users": today_users,
        "downloads": downloads_cnt,
        "songs": songs_cnt,
    }


def get_all_active_user_ids():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT user_id FROM users WHERE is_blocked = 0"
        ).fetchall()
        return [r[0] for r in rows]


def export_users_csv() -> bytes:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT user_id, username, full_name, is_blocked, joined_at FROM users ORDER BY joined_at DESC"
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "username", "full_name", "is_blocked", "joined_at"])
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


class AdminStates(StatesGroup):
    waiting_broadcast = State()
    waiting_block_id = State()
    waiting_unblock_id = State()


def user_menu_kb(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📥 Media yuklash"), KeyboardButton(text="🎵 Musiqa topish")],
        [KeyboardButton(text="ℹ️ Yordam")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Statistika", callback_data="adm:stats"),
                InlineKeyboardButton(text="📤 CSV eksport", callback_data="adm:export"),
            ],
            [
                InlineKeyboardButton(text="📣 Broadcast", callback_data="adm:broadcast"),
            ],
            [
                InlineKeyboardButton(text="🚫 Bloklash", callback_data="adm:block"),
                InlineKeyboardButton(text="✅ Blokdan yechish", callback_data="adm:unblock"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="adm:exit"),
            ],
        ]
    )


def download_media(url: str, file_id: str):
    output_template = os.path.join(DOWNLOAD_DIR, f"{file_id}.%(ext)s")
    ydl_opts = {
        "outtmpl": output_template,
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "max_filesize": 50 * 1024 * 1024,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filename = ydl.prepare_filename(info)
        return filename, info.get("title", "Media")


def download_song_mp3(query: str, file_id: str):
    output_template = os.path.join(DOWNLOAD_DIR, f"song_{file_id}.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(f"ytsearch1:{query}", download=True)
        mp3_path = os.path.join(DOWNLOAD_DIR, f"song_{file_id}.mp3")
        return mp3_path if os.path.exists(mp3_path) else None


async def recognize_music(file_path: str):
    shazam = Shazam()
    out = await shazam.recognize(file_path)
    track = out.get("track")
    if track:
        title = track.get("title", "")
        subtitle = track.get("subtitle", "")
        return f"{subtitle} - {title}".strip(" -")
    return None


def cleanup_files(*paths):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    upsert_user(message.from_user)
    if is_user_blocked(message.from_user.id) and not is_admin(message.from_user.id):
        await message.answer("Sizning hisobingiz vaqtincha bloklangan.")
        return

    text = (
        f"Salom, <b>{message.from_user.first_name}</b>!\n\n"
        "Ijtimoiy tarmoqlardan video/rasm yuklab beraman va videodagi "
        "musiqani aniqlab, to'liq MP3 variantini yuboraman.\n\n"
        "Shunchaki link yuboring."
    )
    await message.answer(
        text, parse_mode="HTML", reply_markup=user_menu_kb(message.from_user.id)
    )


@dp.message(F.text == "📥 Media yuklash")
async def menu_download(message: types.Message):
    await message.answer("Video yoki rasm linkini yuboring (Instagram, TikTok, YouTube, Pinterest).")


@dp.message(F.text == "🎵 Musiqa topish")
async def menu_music(message: types.Message):
    await message.answer("Musiqasini topish uchun video linkini yuboring.")


@dp.message(F.text == "ℹ️ Yordam")
async def menu_help(message: types.Message):
    await message.answer(
        "1. Linkni nusxalab yuboring.\n"
        "2. Bot media faylni yuklaydi.\n"
        "3. Video bo'lsa, musiqani topib MP3 yuboradi.\n"
        "<i>Eslatma: 50 MB dan katta fayllar yuborilmaydi.</i>",
        parse_mode="HTML",
    )


async def render_admin_panel(message: types.Message, edit: bool = False):
    s = get_stats()
    text = (
        "🛠 <b>ADMIN PANEL</b> (faqat adminlar uchun)\n\n"
        f"👥 Jami foydalanuvchilar: <b>{s['total_users']}</b>\n"
        f"🆕 Bugun qo'shilgan: <b>{s['today_users']}</b>\n"
        f"🚫 Bloklanganlar: <b>{s['blocked_users']}</b>\n"
        f"📥 Yuklamalar soni: <b>{s['downloads']}</b>\n"
        f"🎵 Topilgan musiqalar: <b>{s['songs']}</b>"
    )
    if edit:
        await message.edit_text(text, parse_mode="HTML", reply_markup=admin_panel_kb())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=admin_panel_kb())


@dp.message(Command("admin"))
@dp.message(F.text == "🛠 Admin panel")
async def open_admin_panel(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await render_admin_panel(message, edit=False)


@dp.callback_query(F.data.startswith("adm:"))
async def admin_callbacks(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo'q.", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]

    if action == "stats":
        await render_admin_panel(callback.message, edit=True)
        await callback.answer("Yangilandi")

    elif action == "export":
        data = await asyncio.to_thread(export_users_csv)
        doc = BufferedInputFile(data, filename="users_export.csv")
        await callback.message.answer_document(doc, caption="📤 Foydalanuvchilar ro'yxati")
        await callback.answer()

    elif action == "broadcast":
        await state.set_state(AdminStates.waiting_broadcast)
        await callback.message.answer(
            "📣 Barcha faol foydalanuvchilarga yuboriladigan matnni kiriting (bekor qilish: /cancel):"
        )
        await callback.answer()

    elif action == "block":
        await state.set_state(AdminStates.waiting_block_id)
        await callback.message.answer("🚫 Bloklash uchun User ID yuboring (/cancel):")
        await callback.answer()

    elif action == "unblock":
        await state.set_state(AdminStates.waiting_unblock_id)
        await callback.message.answer("✅ Blokdan chiqarish uchun User ID yuboring (/cancel):")
        await callback.answer()

    elif action == "exit":
        await state.clear()
        await callback.message.delete()
        await callback.message.answer(
            "Asosiy menyuga qaytdingiz.",
            reply_markup=user_menu_kb(callback.from_user.id),
        )
        await callback.answer()


@dp.message(Command("cancel"))
async def cancel_state(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("Amal bekor qilindi.", reply_markup=user_menu_kb(message.from_user.id))


@dp.message(AdminStates.waiting_broadcast)
async def do_broadcast(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    user_ids = get_all_active_user_ids()
    sent, failed = 0, 0
    status = await message.answer(f"📤 Yuborilmoqda (0/{len(user_ids)})...")

    for uid in user_ids:
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await status.edit_text(f"✅ Broadcast tugadi.\nYuborildi: <b>{sent}</b>\nXato: <b>{failed}</b>", parse_mode="HTML")


@dp.message(AdminStates.waiting_block_id)
async def do_block(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    if not message.text or not message.text.strip().isdigit():
        await message.answer("Noto'g'ri ID.")
        return
    uid = int(message.text.strip())
    ok = set_user_blocked(uid, True)
    await message.answer("🚫 Bloklandi." if ok else "User bazada topilmadi.")


@dp.message(AdminStates.waiting_unblock_id)
async def do_unblock(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    if not message.text or not message.text.strip().isdigit():
        await message.answer("Noto'g'ri ID.")
        return
    uid = int(message.text.strip())
    ok = set_user_blocked(uid, False)
    await message.answer("✅ Blokdan chiqarildi." if ok else "User bazada topilmadi.")


@dp.message(F.text.regexp(r"https?://\S+"))
async def handle_link(message: types.Message):
    upsert_user(message.from_user)
    if is_user_blocked(message.from_user.id) and not is_admin(message.from_user.id):
        await message.answer("Sizning hisobingiz vaqtincha bloklangan.")
        return

    url = message.text.strip()
    status_msg = await message.answer("⏳ Yuklab olinmoqda...")
    file_id = str(uuid.uuid4())
    file_path = None
    mp3_path = None

    try:
        file_path, title = await asyncio.to_thread(download_media, url, file_id)
        ext = os.path.splitext(file_path)[1].lower()
        bot_username = (await bot.get_me()).username
        caption = f"🎬 <b>{title}</b>\n\n@{bot_username}"

        if ext in {".jpg", ".jpeg", ".png", ".webp"}:
            await message.answer_photo(
                FSInputFile(file_path), caption=caption, parse_mode="HTML"
            )
            log_event(message.from_user.id, "download")
            await status_msg.delete()
        else:
            await message.answer_video(
                FSInputFile(file_path), caption=caption, parse_mode="HTML"
            )
            log_event(message.from_user.id, "download")
            await status_msg.edit_text("🎵 Videodagi musiqa qidirilmoqda...")

            song_name = await recognize_music(file_path)
            if song_name:
                await status_msg.edit_text(
                    f"🎶 Topildi: <b>{song_name}</b>\nMP3 yuklanmoqda...",
                    parse_mode="HTML",
                )
                mp3_path = await asyncio.to_thread(download_song_mp3, song_name, file_id)
                if mp3_path:
                    await message.answer_audio(
                        FSInputFile(mp3_path), title=song_name, caption=f"🎵 {song_name}"
                    )
                    log_event(message.from_user.id, "music")
                await status_msg.delete()
            else:
                await status_msg.edit_text("Videodagi musiqani aniqlab bo'lmadi.")

    except Exception as e:
        logging.error(f"Download error: {e}")
        await status_msg.edit_text(
            "❌ Yuklab bo'lmadi (link yopiq, noto'g'ri yoki 50 MB dan katta bo'lishi mumkin)."
        )
    finally:
        cleanup_files(file_path, mp3_path)


async def start_health_server():
    app = web.Application()

    async def health(_request):
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Health server running on 0.0.0.0:{PORT}")


async def main():
    init_db()
    await start_health_server()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
