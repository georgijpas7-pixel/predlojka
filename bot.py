import asyncio
import logging
import os
import re
from typing import Dict, List, Optional
import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    BotCommand,
    BotCommandScopeDefault,
    InputMediaPhoto,
    InputMediaVideo,
    InputMediaDocument,
    InputMediaAudio,
)
from aiogram.utils.text_decorations import html_decoration

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Не найден BOT_TOKEN в переменных окружения (.env)")

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

DB_PATH = "submissions.db"
# Бот не скачивает медиа на диск, но ограничиваем размер, чтобы не принимать
# неподходящие для Telegram Bot API файлы и не перегружать модерацию.
MAX_MEDIA_BYTES = 49 * 1024 * 1024

# Хранилище для медиагрупп (альбомов) в памяти, чтобы собирать фото/видео вместе
# media_group_id -> {
#     "messages": [Message, ...],
#     "timer": asyncio.Task
# }
ALBUM_BUFFERS: Dict[str, dict] = {}


class AdminStates(StatesGroup):
    waiting_for_admin_id = State()
    waiting_for_channel_id = State()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        # Таблица конфигурации бота
        await db.execute("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # Таблица предложек
        await db.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                full_name TEXT,
                status TEXT DEFAULT 'pending', -- pending, approved, rejected
                admin_id INTEGER,
                channel_message_id INTEGER
            )
        """)
        await db.commit()


async def get_config(key: str) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM config WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_config(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
            (key, value, value),
        )
        await db.commit()


def normalize_chat_id(value: str) -> str:
    """Accept @username, numeric ID, or a t.me link."""
    value = value.strip()
    value = re.sub(r"^https?://t\.me/", "", value, flags=re.IGNORECASE)
    value = value.split("?", 1)[0].split("/", 1)[0].strip()
    if value.startswith("+"):
        return value
    if value.lstrip("-").isdigit():
        return value
    return value if value.startswith("@") else f"@{value}"


async def ensure_bootstrap_admin(user_id: int) -> bool:
    """Kept for compatibility; admins are configured explicitly in .env."""
    return False


def get_admin_ids() -> List[int]:
    env_admins = os.getenv("ADMIN_IDS", "")
    admins = []
    if env_admins.strip():
        for aid in env_admins.split(","):
            aid = aid.strip()
            if aid.isdigit():
                admins.append(int(aid))
    return admins


router = Router()


def get_moderation_keyboard(sub_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_{sub_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_{sub_id}"),
            ]
        ]
    )


def get_message_media_size(message: Message) -> Optional[int]:
    """Return the largest known size of a media file in the message."""
    candidates = []
    if message.photo:
        candidates.extend(photo.file_size for photo in message.photo if photo.file_size)
    for media in (
        message.video,
        message.document,
        message.audio,
        message.animation,
        message.voice,
        message.video_note,
    ):
        if media and media.file_size:
            candidates.append(media.file_size)
    return max(candidates) if candidates else None


# Проверка, является ли пользователь админом (из .env или БД)
async def is_admin(user_id: int) -> bool:
    if user_id in get_admin_ids():
        return True
    mod_chat = await get_config("moderation_chat_id")
    if mod_chat and str(user_id) == str(mod_chat):
        return True
    return False


@router.message(CommandStart())
async def cmd_start(message: Message):
    if message.chat.type != "private":
        return
    
    user_id = message.from_user.id
    became_admin = await ensure_bootstrap_admin(user_id)
    if await is_admin(user_id):
        await message.answer(
            "👋 <b>Панель администратора бота-предложки</b>\n\n"
            "Пришлите новость, фото, видео или текст — они уйдут на модерацию.\n\n"
            "⚙️ <b>Команды управления:</b>\n"
            "/set_channel — Указать канал для публикации (@channel или ID)\n"
            "/set_modchat — Указать чат/группу модераторов\n"
            "/settings — Посмотреть текущие настройки",
            parse_mode=ParseMode.HTML,
        )
        if became_admin:
            await message.answer(
                "🔐 Ты стал первым администратором. Теперь настрой канал командой "
                "<code>/set_channel @username_канала</code> или укажи ID канала.",
                parse_mode=ParseMode.HTML,
            )
    else:
        await message.answer(
            "👋 Привет! Это официальный бот-предложка нашего канала.\n\n"
            "Отправьте сюда вашу новость, фото, видео или текст, и наша редакция обязательно рассмотрит её!",
            parse_mode=ParseMode.HTML,
        )


@router.message(Command("settings"))
async def cmd_settings(message: Message):
    if not await is_admin(message.from_user.id):
        return
    
    channel = await get_config("channel_id") or os.getenv("CHANNEL_ID") or "Не задан"
    mod_chat = await get_config("moderation_chat_id") or os.getenv("MODERATION_CHAT_ID") or "Не задан (личка админов)"
    env_admins = get_admin_ids()
    
    await message.answer(
        "⚙️ <b>Текущие настройки бота:</b>\n\n"
        f"📢 Канал для публикаций: <code>{channel}</code>\n"
        f"🛡 Чат модераторов: <code>{mod_chat}</code>\n"
        f"👑 Админы из .env: <code>{env_admins}</code>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("set_channel"))
async def cmd_set_channel(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) > 1:
        channel = normalize_chat_id(args[1])
        await set_config("channel_id", channel)
        await message.answer(f"✅ Канал успешно установлен: <code>{channel}</code>", parse_mode=ParseMode.HTML)
    else:
        await state.set_state(AdminStates.waiting_for_channel_id)
        await message.answer(
            "📢 Введите username канала (например, <code>@my_channel</code>) или его ID (например, <code>-1001234567890</code>):",
            parse_mode=ParseMode.HTML,
        )


@router.message(AdminStates.waiting_for_channel_id)
async def process_channel_id(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    channel = normalize_chat_id(message.text)
    await set_config("channel_id", channel)
    await state.clear()
    await message.answer(f"✅ Канал успешно сохранен: <code>{channel}</code>", parse_mode=ParseMode.HTML)


@router.message(Command("set_modchat"))
async def cmd_set_modchat(message: Message):
    if not await is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) > 1:
        chat_id = args[1].strip()
        await set_config("moderation_chat_id", chat_id)
        await message.answer(f"✅ Чат модераторов установлен: <code>{chat_id}</code>", parse_mode=ParseMode.HTML)
    else:
        chat_id = str(message.chat.id)
        await set_config("moderation_chat_id", chat_id)
        await message.answer(f"✅ Этот чат ({chat_id}) назначен чатом модераторов!", parse_mode=ParseMode.HTML)


async def get_target_moderation_chats() -> List[int]:
    targets = []
    mod_chat = await get_config("moderation_chat_id") or os.getenv("MODERATION_CHAT_ID")
    if mod_chat:
        try:
            targets.append(int(mod_chat))
        except ValueError:
            targets.append(mod_chat) # может быть строковым username канала/чата
    
    # Также добавляем админов из .env
    for aid in get_admin_ids():
        if aid not in targets:
            targets.append(aid)
            
    return targets


# Обработка входящих предложек от пользователей
@router.message(F.chat.type == "private")
async def handle_user_submission(message: Message):
    # Если это админ отправляет команды или настраивает
    if await is_admin(message.from_user.id) and message.text and message.text.startswith("/"):
        return

    # Защита от пустых сообщений без текста и медиа
    if not message.text and not message.caption and not message.photo and not message.video and not message.document and not message.audio and not message.animation and not message.voice:
        await message.answer("Пожалуйста, отправьте текст, фото, видео или документ.")
        return

    media_size = get_message_media_size(message)
    if media_size and media_size > MAX_MEDIA_BYTES:
        await message.answer(
            "❌ Файл слишком большой. Максимальный размер предложки — 49 МБ.\n"
            "Сожмите видео и отправьте его повторно."
        )
        return

    user = message.from_user
    
    # Проверяем, является ли сообщение частью медиагруппы (альбома)
    if message.media_group_id:
        mg_id = message.media_group_id
        if mg_id not in ALBUM_BUFFERS:
            ALBUM_BUFFERS[mg_id] = {
                "messages": [],
                "timer": asyncio.create_task(process_album_timer(message.bot, mg_id, user))
            }
        ALBUM_BUFFERS[mg_id]["messages"].append(message)
        return

    # Одиночное сообщение
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO submissions (user_id, username, full_name, status) VALUES (?, ?, ?, 'pending')",
            (user.id, user.username, user.full_name),
        )
        await db.commit()
        sub_id = cursor.lastrowid

    # Формируем текст уведомления модераторам
    author_name = html_decoration.quote(user.full_name)
    username_str = f" (@{user.username})" if user.username else ""
    header = f"📩 <b>Новая предложка #{sub_id}</b>\n👤 От: {author_name}{username_str} (ID: <code>{user.id}</code>)\n\n"

    targets = await get_target_moderation_chats()
    if not targets:
        await message.answer("⚠️ Внимание: не настроен чат модераторов или администраторы! Обратитесь к создателю бота.")
        return

    keyboard = get_moderation_keyboard(sub_id)
    user_text = html_decoration.quote(message.text or "")
    user_caption = html_decoration.quote(message.caption or "")

    for chat_id in targets:
        try:
            if message.photo:
                caption = header + user_caption
                await message.bot.send_photo(
                    chat_id=chat_id,
                    photo=message.photo[-1].file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            elif message.video:
                caption = header + user_caption
                await message.bot.send_video(
                    chat_id=chat_id,
                    video=message.video.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            elif message.document:
                caption = header + user_caption
                await message.bot.send_document(
                    chat_id=chat_id,
                    document=message.document.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            elif message.audio:
                caption = header + user_caption
                await message.bot.send_audio(
                    chat_id=chat_id,
                    audio=message.audio.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            elif message.animation:
                caption = header + user_caption
                await message.bot.send_animation(
                    chat_id=chat_id,
                    animation=message.animation.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            elif message.voice:
                caption = header + user_caption
                await message.bot.send_voice(
                    chat_id=chat_id,
                    voice=message.voice.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            else:
                text = header + user_text
                await message.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )
        except Exception as e:
            logger.error(f"Ошибка отправки модераторам в чат {chat_id}: {e}")

    await message.answer("✅ Ваша предложка успешно отправлена модераторам! Спасибо.")


async def process_album_timer(bot: Bot, mg_id: str, user):
    await asyncio.sleep(1.0) # ждем сбора всех фоток альбома
    data = ALBUM_BUFFERS.pop(mg_id, None)
    if not data:
        return
    messages: List[Message] = data["messages"]
    
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO submissions (user_id, username, full_name, status) VALUES (?, ?, ?, 'pending')",
            (user.id, user.username, user.full_name),
        )
        await db.commit()
        sub_id = cursor.lastrowid

    author_name = html_decoration.quote(user.full_name)
    username_str = f" (@{user.username})" if user.username else ""
    header = f"📩 <b>Новая предложка #{sub_id} (альбом)</b>\n👤 От: {author_name}{username_str} (ID: <code>{user.id}</code>)\n\n"

    media_group = []
    first_caption_added = False

    for idx, msg in enumerate(messages):
        cap = ""
        if not first_caption_added:
            cap = header + (msg.caption or "")
            first_caption_added = True

        if msg.photo:
            media_group.append(InputMediaPhoto(media=msg.photo[-1].file_id, caption=cap, parse_mode=ParseMode.HTML if cap else None))
        elif msg.video:
            media_group.append(InputMediaVideo(media=msg.video.file_id, caption=cap, parse_mode=ParseMode.HTML if cap else None))
        elif msg.document:
            media_group.append(InputMediaDocument(media=msg.document.file_id, caption=cap, parse_mode=ParseMode.HTML if cap else None))
        elif msg.audio:
            media_group.append(InputMediaAudio(media=msg.audio.file_id, caption=cap, parse_mode=ParseMode.HTML if cap else None))

    targets = await get_target_moderation_chats()
    keyboard = get_moderation_keyboard(sub_id)

    for chat_id in targets:
        try:
            if media_group:
                sent_msgs = await bot.send_media_group(chat_id=chat_id, media=media_group)
                # Отправляем кнопку одобрения к альбому отдельным сообщением с привязкой
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"📌 Решение по предложке #{sub_id}:",
                    reply_markup=keyboard,
                )
        except Exception as e:
            logger.error(f"Ошибка отправки альбома модераторам в {chat_id}: {e}")

    # Подтверждаем пользователю
    try:
        await bot.send_message(user.id, "✅ Ваша предложка (альбом) успешно отправлена модераторам! Спасибо.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("approve_") | F.data.startswith("reject_"))
async def callback_moderation(callback: CallbackQuery):
    user_id = callback.from_user.id
    if not await is_admin(user_id):
        await callback.answer("⛔️ У вас нет прав модератора!", show_alert=True)
        return

    action, sub_id_str = callback.data.split("_", 1)
    sub_id = int(sub_id_str)

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id, status FROM submissions WHERE id = ?", (sub_id,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                await callback.answer("❌ Предложка не найдена в базе.", show_alert=True)
                return
            author_id, current_status = row

        if current_status != "pending":
            status_text = "одобрена ✅" if current_status == "approved" else "отклонена ❌"
            await callback.answer(f"⚠️ Предложка уже была {status_text} ранее!", show_alert=True)
            return

        channel_id = await get_config("channel_id") or os.getenv("CHANNEL_ID")
        if channel_id:
            channel_id = normalize_chat_id(channel_id)
        if not channel_id:
            await callback.answer("❌ Не задан канал для публикации! Используйте /set_channel", show_alert=True)
            return

        if action == "approve":
            # Публикуем в канал
            try:
                # Получаем автора для подписи
                async with aiosqlite.connect(DB_PATH) as db_u:
                    async with db_u.execute("SELECT username, full_name FROM submissions WHERE id = ?", (sub_id,)) as cur:
                        u_row = await cur.fetchone()
                        author_username, author_fullname = u_row if u_row else (None, "Аноним")

                if author_username:
                    signature = f"\n\n👤 Отправитель: @{author_username}"
                else:
                    signature = f"\n\n👤 Отправитель: {author_fullname}"

                # Копируем сообщение или содержимое из сообщения модератора
                # Поскольку исходное сообщение пользователя может быть любым, копируем через copy_message если это возможно,
                # либо пересылаем / публикуем контент. Самый надежный способ - скопировать текст/медиа из сообщения модератора (callback.message),
                # убрав из него шапку предложки.
                
                msg_to_pub = callback.message
                # У модератора сообщение содержит шапку 📩 Новая предложка...
                # Если сообщение текстовое или с подписью:
                original_text = msg_to_pub.text or msg_to_pub.caption or ""
                # Отрезаем шапку (всё до первого переноса строк после "Новая предложка")
                lines = original_text.split("\n")
                clean_lines = []
                skipping = True
                for line in lines:
                    if skipping and ("Новая предложка" in line or "От:" in line or line.strip() == ""):
                        continue
                    skipping = False
                    clean_lines.append(line)
                
                clean_content = "\n".join(clean_lines).strip()
                final_content = clean_content + signature

                # Публикуем в канал
                published_msg = None
                if msg_to_pub.photo:
                    published_msg = await callback.bot.send_photo(
                        chat_id=channel_id,
                        photo=msg_to_pub.photo[-1].file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                elif msg_to_pub.video:
                    published_msg = await callback.bot.send_video(
                        chat_id=channel_id,
                        video=msg_to_pub.video.file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                elif msg_to_pub.document:
                    published_msg = await callback.bot.send_document(
                        chat_id=channel_id,
                        document=msg_to_pub.document.file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                elif msg_to_pub.audio:
                    published_msg = await callback.bot.send_audio(
                        chat_id=channel_id,
                        audio=msg_to_pub.audio.file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                elif msg_to_pub.animation:
                    published_msg = await callback.bot.send_animation(
                        chat_id=channel_id,
                        animation=msg_to_pub.animation.file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                elif msg_to_pub.voice:
                    published_msg = await callback.bot.send_voice(
                        chat_id=channel_id,
                        voice=msg_to_pub.voice.file_id,
                        caption=final_content,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    published_msg = await callback.bot.send_message(
                        chat_id=channel_id,
                        text=final_content,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False,
                    )

                pub_msg_id = published_msg.message_id if published_msg else None

                await db.execute(
                    "UPDATE submissions SET status = 'approved', admin_id = ?, channel_message_id = ? WHERE id = ?",
                    (user_id, pub_msg_id, sub_id),
                )
                await db.commit()

            except Exception as e:
                logger.error(f"Ошибка публикации в канал {channel_id}: {e}")
                await callback.answer(f"❌ Ошибка публикации: {e}", show_alert=True)
                return

            # Уведомляем автора
            try:
                await callback.bot.send_message(
                    author_id,
                    f"🎉 Ваша предложка #{sub_id} была <b>одобрена</b> и опубликована в канале!",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

            # Обновляем сообщение у модераторов
            admin_name = html_decoration.quote(callback.from_user.full_name)
            new_text = (callback.message.text or callback.message.caption or "") + f"\n\n✅ <b>Одобрил:</b> {admin_name}"
            try:
                if callback.message.photo or callback.message.video or callback.message.document:
                    await callback.message.edit_caption(caption=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
                else:
                    await callback.message.edit_text(text=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
            except Exception:
                pass

            await callback.answer("✅ Предложка одобрена и опубликована!", show_alert=True)

        else:
            # Отклонить
            await db.execute(
                "UPDATE submissions SET status = 'rejected', admin_id = ? WHERE id = ?",
                (user_id, sub_id),
            )
            await db.commit()

            # Уведомляем автора
            try:
                await callback.bot.send_message(
                    author_id,
                    f"❌ К сожалению, ваша предложка #{sub_id} была отклонена модератором.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

            # Обновляем сообщение у модераторов
            admin_name = html_decoration.quote(callback.from_user.full_name)
            new_text = (callback.message.text or callback.message.caption or "") + f"\n\n❌ <b>Отклонил:</b> {admin_name}"
            try:
                if callback.message.photo or callback.message.video or callback.message.document:
                    await callback.message.edit_caption(caption=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
                else:
                    await callback.message.edit_text(text=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
            except Exception:
                pass

            await callback.answer("❌ Предложка отклонена.", show_alert=True)


async def main():
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    # Показываем новым пользователям подсказку и кнопку запуска в меню Telegram.
    await bot.set_my_commands(
        commands=[BotCommand(command="start", description="Нажмите /start, чтобы начать")],
        scope=BotCommandScopeDefault(),
    )
    await bot.set_my_short_description(
        short_description="Предложить новость каналу — нажмите /start"
    )
    await bot.set_my_description(
        description="Это бот-предложка канала. Нажмите /start и отправьте текст, фото или видео."
    )

    logger.info("Бот-предложка запущен и готов к работе!")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
