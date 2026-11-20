"""Telegram-бот для загрузки собственных и разрешённых YouTube- и TikTok-роликов."""
import asyncio
import hashlib
import hmac
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlunparse

import yt_dlp
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from media import download_media, get_metadata, prepare_file

load_dotenv(Path(__file__).with_name('.env'))
TOKEN = os.getenv('BOT_TOKEN', '').strip()
MAX_FILE_MB = int(os.getenv('MAX_FILE_MB', '45'))
BOT_API_URL = os.getenv('BOT_API_URL', '').strip().rstrip('/')
API_LIMIT_MB = 2000 if BOT_API_URL else 50
MAX_BYTES = MAX_FILE_MB * 1_000_000
MAX_DURATION_MIN = int(os.getenv('MAX_DURATION_MIN', '45'))
MAX_DURATION = MAX_DURATION_MIN * 60
DATA_DIR = Path(os.getenv('DATA_DIR', str(Path(__file__).resolve().parent / 'data')))
USAGE_DB = DATA_DIR / 'usage.sqlite3'
ADMIN_IDS = {
    int(value.strip()) for value in os.getenv('ADMIN_IDS', '').split(',')
    if value.strip().isdigit()
}
METADATA_TTL = 240
METADATA_CACHE: OrderedDict[str, tuple[float, dict]] = OrderedDict()
COOLDOWN_SECONDS = 5
DOWNLOAD_SLOTS = asyncio.Semaphore(2)
BUSY_USERS: set[int] = set()
LAST_REQUEST: dict[int, float] = {}
LOG = logging.getLogger(__name__)
VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
TIKTOK_VIDEO_PATH_RE = re.compile(r'^/@[A-Za-z0-9._-]+/video/\d+/?$')
TIKTOK_SHARE_PATH_RE = re.compile(r'^/t/[A-Za-z0-9_-]+/?$')
FORWARD_ATTRIBUTION = '⬇️ Скачано с @save_youtube_free_bot'


def media_url(raw: str) -> str | None:
    """Принимает отдельную ссылку на ролик YouTube или TikTok."""
    try:
        parsed = urlparse(raw.strip())
        if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or parsed.port:
            return None
        host = (parsed.hostname or '').lower()
        path_parts = [x for x in parsed.path.split('/') if x]
        vid = None
        if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'):
            if parsed.path == '/watch':
                vid = parse_qs(parsed.query).get('v', [None])[0]
            elif len(path_parts) == 2 and path_parts[0] in ('shorts', 'live', 'embed'):
                vid = path_parts[1]
        elif host in ('youtu.be', 'www.youtu.be') and len(path_parts) == 1:
            vid = path_parts[0]
        if vid and VIDEO_ID_RE.fullmatch(vid):
            return f'https://www.youtube.com/watch?v={vid}'

        tiktok_hosts = {
            'tiktok.com', 'www.tiktok.com', 'm.tiktok.com',
            'vm.tiktok.com', 'vt.tiktok.com',
        }
        if host in tiktok_hosts:
            allowed_path = (
                TIKTOK_VIDEO_PATH_RE.fullmatch(parsed.path)
                or TIKTOK_SHARE_PATH_RE.fullmatch(parsed.path)
                or re.fullmatch(r'/share/video/\d+/?', parsed.path)
            )
            if host in ('vm.tiktok.com', 'vt.tiktok.com'):
                allowed_path = bool(re.fullmatch(r'/[A-Za-z0-9_-]+/?', parsed.path))
            if allowed_path:
                if host in ('tiktok.com', 'm.tiktok.com'):
                    parsed = parsed._replace(netloc='www.tiktok.com')
                return urlunparse(parsed._replace(fragment=''))
    except (ValueError, TypeError):
        pass
    return None


def is_tiktok_url(url: str) -> bool:
    return (urlparse(url).hostname or '').lower() in {
        'tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com'
    }


def media_caption(kind: str, title: str) -> str:
    icon = '🎵' if kind == 'mp3' else '🎬'
    return f'{icon} {title[:700]}\n\n{FORWARD_ATTRIBUTION}'


def user_key(user_id: int) -> str:
    """Храним для статистики HMAC, а не исходный Telegram ID."""
    return hmac.new(TOKEN.encode(), str(user_id).encode(), hashlib.sha256).hexdigest()


def init_usage_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(USAGE_DB, timeout=10) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS users (
            user_key TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            duration INTEGER NOT NULL DEFAULT 0,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )''')


def record_user(user_id: int) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        with sqlite3.connect(USAGE_DB, timeout=10) as db:
            db.execute('''INSERT INTO users(user_key, first_seen, last_seen)
                VALUES (?, ?, ?) ON CONFLICT(user_key) DO UPDATE SET last_seen=excluded.last_seen''',
                       (user_key(user_id), now, now))
    except sqlite3.Error:
        LOG.exception('Не удалось записать статистику пользователя')


def record_download_start(user_id: int, kind: str, duration: int) -> int | None:
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        with sqlite3.connect(USAGE_DB, timeout=10) as db:
            cursor = db.execute('''INSERT INTO downloads
                (user_key, kind, duration, status, created_at) VALUES (?, ?, ?, 'started', ?)''',
                                (user_key(user_id), kind, duration, now))
            return cursor.lastrowid
    except sqlite3.Error:
        LOG.exception('Не удалось записать начало загрузки')
        return None


def record_download_finish(download_id: int | None, status: str, size_bytes: int = 0) -> None:
    if download_id is None:
        return
    try:
        with sqlite3.connect(USAGE_DB, timeout=10) as db:
            db.execute('UPDATE downloads SET status=?, size_bytes=? WHERE id=?',
                       (status, size_bytes, download_id))
    except sqlite3.Error:
        LOG.exception('Не удалось обновить статистику загрузки')


def admin_stats_text() -> str:
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec='seconds')
    week = (now - timedelta(days=7)).isoformat(timespec='seconds')
    with sqlite3.connect(USAGE_DB, timeout=10) as db:
        total_users = db.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        active_today = db.execute('SELECT COUNT(*) FROM users WHERE last_seen >= ?', (today,)).fetchone()[0]
        active_week = db.execute('SELECT COUNT(*) FROM users WHERE last_seen >= ?', (week,)).fetchone()[0]
        totals = db.execute('''SELECT COUNT(*),
            SUM(CASE WHEN status='success' THEN 1 ELSE 0 END),
            SUM(CASE WHEN status='error' THEN 1 ELSE 0 END)
            FROM downloads''').fetchone()
        today_totals = db.execute('''SELECT COUNT(*),
            SUM(CASE WHEN status='success' THEN 1 ELSE 0 END),
            SUM(CASE WHEN status='error' THEN 1 ELSE 0 END)
            FROM downloads WHERE created_at >= ?''', (today,)).fetchone()
        formats = db.execute('''SELECT kind, COUNT(*) FROM downloads
            WHERE created_at >= ? GROUP BY kind ORDER BY COUNT(*) DESC''', (week,)).fetchall()

    def number(value):
        return int(value or 0)

    labels = {'360': '360p', '1080': '1080p', 'mp3': 'MP3'}
    format_lines = '\n'.join(f"• {labels.get(kind, kind)}: {count}" for kind, count in formats)
    if not format_lines:
        format_lines = '• Пока нет загрузок'
    return (
        '🔐 <b>Статистика бота</b>\n\n'
        f'👥 Пользователи: <b>{total_users}</b> всего · {active_today} сегодня · {active_week} за 7 дней\n'
        f'⬇️ Загрузки: <b>{number(totals[0])}</b> всего · '
        f'✅ {number(totals[1])} успешно · ❌ {number(totals[2])} с ошибкой\n'
        f'📅 Сегодня: {number(today_totals[0])} попыток · '
        f'✅ {number(today_totals[1])} · ❌ {number(today_totals[2])}\n\n'
        f'🎞️ Форматы за 7 дней:\n{format_lines}'
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton('🔄 Обновить', callback_data='admin:refresh')]])


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    if user.id not in ADMIN_IDS:
        await message.reply_text('Команда недоступна.')
        return
    await message.reply_text(admin_stats_text(), parse_mode='HTML', reply_markup=admin_keyboard())


async def admin_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if user.id not in ADMIN_IDS:
        await query.answer('Команда недоступна.', show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(admin_stats_text(), parse_mode='HTML', reply_markup=admin_keyboard())


async def metadata(url: str) -> dict:
    cached = METADATA_CACHE.get(url)
    if cached and time.monotonic() - cached[0] < METADATA_TTL:
        METADATA_CACHE.move_to_end(url)
        return cached[1]
    info = await asyncio.to_thread(get_metadata, url, MAX_DURATION)
    METADATA_CACHE[url] = (time.monotonic(), info)
    METADATA_CACHE.move_to_end(url)
    if len(METADATA_CACHE) > 32:
        METADATA_CACHE.popitem(last=False)
    return info


def media_error(exc: yt_dlp.utils.DownloadError) -> str:
    message = str(exc).lower()
    if 'sign in' in message or 'login required' in message or 'private video' in message:
        return 'Видео закрыто или платформа требует авторизацию.'
    if 'requested format' in message or 'no video formats' in message:
        return 'Платформа не предоставила подходящий формат. Попробуй ещё раз позже.'
    return 'Не удалось скачать видео. Проверь, что ссылка публичная, и попробуй ещё раз.'


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user:
        record_user(update.effective_user.id)
    await update.effective_message.reply_text(
        '👋 Привет! Отправь ссылку на YouTube, Shorts или TikTok.\n\n'
        'Для YouTube выбери 360p, 1080p или MP3. TikTok скачивается автоматически в 1080p, '
        'а звук приходит отдельным MP3.\n'
        'Отправляй только материалы, на скачивание которых у тебя есть право.\n\n'
        'Команда /help — помощь.'
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        '1. Пришли одну ссылку на YouTube или TikTok.\n'
        '2. Для YouTube выбери формат; TikTok скачается автоматически в 1080p и отдельным MP3.\n'
        '3. Получи файл в чате.\n\n'
        f'Лимит: {MAX_FILE_MB} МБ, длительность — до {MAX_DURATION_MIN} мин. '\
        'Прямые эфиры и плейлисты не поддерживаются.'
    )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    url = media_url(message.text or '')
    if not url:
        await message.reply_text('❌ Пришли одну ссылку на видео YouTube, Shorts или TikTok.')
        return
    record_user(user.id)
    if user.id in BUSY_USERS:
        await message.reply_text('⏳ Твоя предыдущая загрузка ещё выполняется.')
        return
    now = time.monotonic()
    if now - LAST_REQUEST.get(user.id, -1000) < COOLDOWN_SECONDS:
        await message.reply_text('⌛ Подожди несколько секунд перед новой ссылкой.')
        return
    LAST_REQUEST[user.id] = now
    status = await message.reply_text('🔎 Проверяю видео…')
    try:
        info = await metadata(url)
        title = str(info.get('title') or 'Без названия')[:150]
        if is_tiktok_url(url):
            if user.id in BUSY_USERS:
                await status.edit_text('⏳ Твоя предыдущая загрузка ещё выполняется.')
                return
            BUSY_USERS.add(user.id)
            try:
                context.application.create_task(
                    run_download(message, user.id, {'url': url, 'title': title},
                                 '1080', context, initial_status=status),
                    update=update,
                )
            except BaseException:
                BUSY_USERS.discard(user.id)
                raise
            return
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton('⚡ Быстро · 360p', callback_data='dl:360'),
             InlineKeyboardButton('✨ Качество · 1080p', callback_data='dl:1080')],
            [InlineKeyboardButton('🎵 MP3 · аудио', callback_data='dl:mp3')],
        ])
        videos = context.user_data.setdefault('videos', {})
        videos[(message.chat_id, status.message_id)] = {'url': url, 'title': title}
        if len(videos) > 8:
            del videos[next(iter(videos))]
        await status.edit_text(f'🎬 {title}\n\nВыбери формат:', reply_markup=keyboard)
    except ValueError as exc:
        await status.edit_text(f'❌ {exc}')
    except yt_dlp.utils.DownloadError as exc:
        LOG.warning('Ошибка проверки видео: %s', exc)
        await status.edit_text(f'❌ {media_error(exc)}')
    except Exception:
        LOG.exception('Ошибка проверки ссылки')
        await status.edit_text('❌ Не получилось открыть видео. Детали записаны в консоль.')


async def handle_download(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not query.message or not user:
        return
    kind = (query.data or '').removeprefix('dl:')
    if kind not in ('360', '1080', 'mp3'):
        await query.answer('Неизвестный формат', show_alert=True)
        return
    info = context.user_data.get('videos', {}).get((query.message.chat_id, query.message.message_id))
    if not info:
        await query.answer('Ссылка устарела. Отправь её ещё раз.', show_alert=True)
        return
    if user.id in BUSY_USERS:
        await query.answer('Загрузка уже выполняется', show_alert=True)
        return
    record_user(user.id)
    BUSY_USERS.add(user.id)
    try:
        await query.answer('В очереди' if DOWNLOAD_SLOTS.locked() else 'Начинаю загрузку')
        context.application.create_task(
            run_download(query.message, user.id, info, kind, context), update=update)
    except BaseException:
        BUSY_USERS.discard(user.id)
        raise


async def run_download(message, user_id: int, info: dict, kind: str,
                       context: ContextTypes.DEFAULT_TYPE, initial_status=None) -> None:
    status = initial_status
    download_id = None
    completed = False
    output_size = 0
    try:
        initial_text = ('⏳ В очереди…' if DOWNLOAD_SLOTS.locked()
                        else '⏳ Скачиваю и подготавливаю файл…')
        if status is None:
            status = await message.reply_text(initial_text)
        else:
            status = await status.edit_text(initial_text)
        async with DOWNLOAD_SLOTS:
            if status.text == '⏳ В очереди…':
                status = await status.edit_text('⏳ Скачиваю и подготавливаю файл…')
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix='ytbot_') as temp:
                folder = Path(temp)
                raw = await metadata(info['url'])
                download_id = record_download_start(
                    user_id, kind, int(raw.get('duration') or 0)
                )
                try:
                    file = await download_with_progress(raw, kind, folder, status)
                except yt_dlp.utils.DownloadError as exc:
                    if not any(code in str(exc) for code in ('HTTP Error 403', 'HTTP Error 410')):
                        raise
                    if METADATA_CACHE.get(info['url'], (None, None))[1] is raw:
                        METADATA_CACHE.pop(info['url'], None)
                    raw = await metadata(info['url'])
                    # Новые URL потоков могут отличаться. Старые частичные файлы не используем.
                    for partial in folder.iterdir():
                        partial.unlink()
                    file = await download_with_progress(raw, kind, folder, status)
                LOG.info('Файл подготовлен за %.1f с, %.1f МБ',
                         time.monotonic() - started, file.stat().st_size / 1_000_000)

                audio_file = None
                audio_error = False
                if is_tiktok_url(info['url']) and kind != 'mp3':
                    await status.edit_text('🎵 Готовлю отдельный аудиофайл…')
                    try:
                        audio_file = await asyncio.to_thread(prepare_file, file, 'mp3', MAX_BYTES)
                    except (ValueError, RuntimeError):
                        audio_error = True
                        LOG.info('У TikTok-ролика нет доступной аудиодорожки для отдельного файла')

                await status.edit_text('📤 Отправляю файл в Telegram…')
                started = time.monotonic()
                caption = media_caption(kind, info['title'])
                with file.open('rb') as stream:
                    upload = InputFile(stream, filename=f"{raw['id']}{file.suffix}",
                                       read_file_handle=False)
                    if kind == 'mp3':
                        await context.bot.send_audio(chat_id=message.chat_id, audio=upload,
                                                     caption=caption, read_timeout=180)
                    else:
                        await context.bot.send_video(chat_id=message.chat_id, video=upload,
                                                     caption=caption, supports_streaming=True,
                                                     read_timeout=180)
                output_size = file.stat().st_size
                completed = True
                record_download_finish(download_id, 'success', output_size)

                if audio_file:
                    try:
                        await status.edit_text('📤 Видео отправлено, отправляю отдельный звук…')
                    except TelegramError:
                        pass
                    try:
                        with audio_file.open('rb') as stream:
                            audio_upload = InputFile(
                                stream, filename=f"{raw['id']}_audio.mp3", read_file_handle=False
                            )
                            await context.bot.send_audio(
                                chat_id=message.chat_id, audio=audio_upload,
                                caption=media_caption('mp3', info['title']),
                                title=info['title'][:64], read_timeout=180,
                            )
                    except TelegramError:
                        LOG.exception('Не удалось отправить отдельную аудиодорожку TikTok')
                        await status.edit_text(
                            '✅ Видео отправлено, но отдельно отправить звук не удалось.'
                        )
                        return
                LOG.info('Отправка в Telegram заняла %.1f с', time.monotonic() - started)
        if audio_error:
            await status.edit_text('✅ Видео отправлено. В ролике не удалось отдельно извлечь звук.')
        else:
            await status.edit_text('✅ Готово! Можешь прислать следующую ссылку.')
    except ValueError as exc:
        if status:
            await status.edit_text(f'❌ {exc}')
    except yt_dlp.utils.DownloadError as exc:
        LOG.warning('Ошибка скачивания: %s', exc)
        if status:
            await status.edit_text(f'❌ {media_error(exc)}')
    except TelegramError as exc:
        LOG.warning('Ошибка Telegram: %s', type(exc).__name__)
        if status:
            await status.edit_text('❌ Telegram не подтвердил отправку. Проверь соединение и историю чата.')
    except Exception:
        LOG.exception('Ошибка подготовки файла')
        if status:
            await status.edit_text('❌ Не удалось подготовить файл. Детали записаны в консоль.')
    finally:
        if not completed:
            record_download_finish(download_id, 'error')
        BUSY_USERS.discard(user_id)


async def download_with_progress(raw: dict, kind: str, folder: Path, status_message):
    """Скачивает в отдельном потоке и обновляет прогресс в Telegram-чате."""
    loop = asyncio.get_running_loop()
    progress_queue: asyncio.Queue[dict] = asyncio.Queue()
    last_emit = 0.0

    def progress_hook(data: dict) -> None:
        nonlocal last_emit
        stage = data.get('status')
        if stage == 'finished':
            loop.call_soon_threadsafe(
                progress_queue.put_nowait, {'stage': 'preparing'}
            )
            return
        if stage != 'downloading':
            return
        now = time.monotonic()
        if now - last_emit < 2.5:
            return
        last_emit = now
        update = {
            'stage': 'downloading',
            'downloaded': data.get('downloaded_bytes') or 0,
            'total': data.get('total_bytes') or data.get('total_bytes_estimate'),
            'speed': data.get('speed'),
            'eta': data.get('eta'),
        }
        loop.call_soon_threadsafe(progress_queue.put_nowait, update)

    task = asyncio.create_task(asyncio.to_thread(
        download_media, deepcopy(raw), kind, folder, MAX_BYTES, progress_hook
    ))
    last_text = ''
    while not task.done():
        try:
            update = await asyncio.wait_for(progress_queue.get(), timeout=1.5)
        except asyncio.TimeoutError:
            continue
        while not progress_queue.empty():
            update = progress_queue.get_nowait()
        if update.get('stage') == 'preparing':
            text = '🛠️ Скачивание завершено, подготавливаю видео…'
            if text != last_text:
                try:
                    await status_message.edit_text(text)
                    last_text = text
                except TelegramError:
                    LOG.debug('Не удалось обновить сообщение прогресса', exc_info=True)
            continue
        downloaded = update['downloaded']
        total = update['total']
        if total:
            percent = min(100, int(downloaded * 100 / total))
            text = (f"⬇️ Скачиваю: {percent}% · "
                    f"{downloaded / 1_000_000:.1f}/{total / 1_000_000:.1f} МБ")
        else:
            text = f"⬇️ Скачиваю: {downloaded / 1_000_000:.1f} МБ"
        if update['speed']:
            text += f" · {update['speed'] / 1_000_000:.1f} МБ/с"
        if update['eta'] is not None:
            eta = int(update['eta'])
            text += f" · осталось ~{eta // 60} мин {eta % 60} сек"
        if text != last_text:
            try:
                await status_message.edit_text(text)
                last_text = text
            except TelegramError:
                # Не останавливаем скачивание, если не удалось обновить статус.
                LOG.debug('Не удалось обновить сообщение прогресса', exc_info=True)
    return await task


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s')
    if not TOKEN:
        raise SystemExit('Нет BOT_TOKEN. Создай .env по образцу .env.example')
    init_usage_db()
    logging.getLogger('httpx').setLevel(logging.WARNING)
    if not 1 <= MAX_FILE_MB <= API_LIMIT_MB:
        raise SystemExit(f'MAX_FILE_MB должен быть от 1 до {API_LIMIT_MB}.')
    if MAX_DURATION_MIN < 1:
        raise SystemExit('MAX_DURATION_MIN должен быть больше нуля.')
    if not all(shutil.which(name) for name in ('ffmpeg', 'ffprobe')):
        raise SystemExit('Добавь FFmpeg и FFprobe в PATH и перезапусти терминал.')
    if not any(shutil.which(name) for name in ('deno', 'node')):
        raise SystemExit('Добавь Deno 2.3+ или Node.js 22+ в PATH и перезапусти терминал.')
    builder = Application.builder().token(TOKEN).concurrent_updates(8).media_write_timeout(180)
    if BOT_API_URL:
        builder.base_url(f'{BOT_API_URL}/bot')
    application = builder.build()
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('help', help_command))
    application.add_handler(CommandHandler('admin', admin_command))
    application.add_handler(CallbackQueryHandler(admin_refresh, pattern=r'^admin:refresh$'))
    application.add_handler(CallbackQueryHandler(handle_download, pattern=r'^dl:(360|1080|mp3)$'))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_link))
    LOG.info('Бот запущен')
    application.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
