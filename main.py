import os
import asyncio
import logging
import html
import tempfile
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Filter
from aiogram.types import Message
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from email.utils import formatdate
import aiosmtplib
from typing import TypedDict
from time import time
from contextlib import suppress

# Настройка логгирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Загрузка переменных окружения
load_dotenv()


class SenderInfo(TypedDict):
    name: str
    username: str


class SecurityFilter(Filter):
    def __init__(self, allowed_users: list[int]):
        self.allowed_users = allowed_users

    async def __call__(self, message: Message) -> bool:
        if message.from_user is None:
            logger.warning("Message without from_user ignored (channel post or anonymous admin)")
            return False
        if message.from_user.id not in self.allowed_users:
            logger.warning(f"Unauthorized access attempt from {message.from_user.id}")
            return False
        return True


# Конфигурация
CONFIG = {
    "TOKEN": os.getenv("TELEGRAM_BOT_TOKEN"),
    "SMTP": {
        "SERVER": os.getenv("SMTP_SERVER"),
        "PORT": int(os.getenv("SMTP_PORT") or 465),
        "USER": os.getenv("EMAIL_USER"),
        "PASSWORD": os.getenv("EMAIL_PASSWORD"),
        "RECEIVER": os.getenv("EMAIL_RECEIVER")
    },
    "ALLOWED_USERS": [
        int(uid) for uid in os.getenv("ALLOWED_USERS", "").split(",") if uid.strip().isdigit()
    ],
    "RATE_LIMIT": {
        "MESSAGES": 3,
        "INTERVAL": 60
    }
}


def check_config():
    required = [
        "TOKEN", "SERVER", "PORT", "USER", "PASSWORD", "RECEIVER"
    ]
    for key in required:
        value = CONFIG["SMTP"].get(key) if key != "TOKEN" else CONFIG.get("TOKEN")
        if not value:
            raise ValueError(f"Missing config: {key}")


check_config()

# Bot API не отдаёт файлы больше 20 МБ на скачивание
MAX_FILE_SIZE = 20 * 1024 * 1024

# Инициализация
bot = Bot(token=CONFIG["TOKEN"])
dp = Dispatcher()
security_filter = SecurityFilter(CONFIG["ALLOWED_USERS"])

# Anti-flood лог
RATE_LOG_MAX_KEYS = 1000
user_message_log: dict[int, list[float]] = {}


async def is_allowed_to_send(user_id: int) -> bool:
    now = time()
    interval = CONFIG["RATE_LIMIT"]["INTERVAL"]
    limit = CONFIG["RATE_LIMIT"]["MESSAGES"]

    logs = [t for t in user_message_log.get(user_id, []) if now - t < interval]

    if len(user_message_log) > RATE_LOG_MAX_KEYS:
        stale = [uid for uid, stamps in user_message_log.items()
                 if not stamps or now - stamps[-1] >= interval]
        for uid in stale:
            user_message_log.pop(uid, None)

    if len(logs) < limit:
        logs.append(now)
        user_message_log[user_id] = logs
        return True

    if logs:
        user_message_log[user_id] = logs
    else:
        user_message_log.pop(user_id, None)
    return False


def one_line(text: str | None) -> str:
    """Collapse line breaks and extra spaces so text is safe for e-mail headers."""
    return " ".join((text or "").split())


def create_email_template(sender: SenderInfo, content: str, is_file: bool = False) -> MIMEMultipart:
    message = MIMEMultipart()
    message["From"] = f'Telegram Bot <{CONFIG["SMTP"]["USER"]}>'
    message["To"] = CONFIG["SMTP"]["RECEIVER"]
    message["Date"] = formatdate(localtime=True)

    safe_name = html.escape(sender["name"] or "")
    safe_username = html.escape(sender["username"] or "")
    username_part = f" (@{safe_username})" if safe_username else ""
    safe_content = html.escape(content or "")

    html_body = f"""
    <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; }}
                .header {{ color: #2c3e50; border-bottom: 1px solid #eee; }}
                .content {{ background: #f9f9f9; padding: 15px; border-radius: 5px; }}
                .footer {{ color: #7f8c8d; font-size: 0.9em; }}
            </style>
        </head>
        <body>
            <div class="header">
                <h2>📨 Новое сообщение из Telegram</h2>
                <p><strong>От:</strong> {safe_name}{username_part}</p>
                <p><strong>Время:</strong> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
            </div>
            <div class="content">
                {f'<p>📎 Прикрепленный файл: <strong>{safe_content}</strong></p>' if is_file else safe_content}
            </div>
            <div class="footer">
                <p>Это сообщение было отправлено автоматически.</p>
            </div>
        </body>
    </html>
    """
    message.attach(MIMEText(html_body, "html"))
    return message


async def send_email(subject: str, message: MIMEMultipart, attachment_path: str = None):
    message["Subject"] = subject
    if attachment_path:
        with open(attachment_path, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f"attachment; filename={Path(attachment_path).name}")
            message.attach(part)

    try:
        async with aiosmtplib.SMTP(
            hostname=CONFIG["SMTP"]["SERVER"],
            port=CONFIG["SMTP"]["PORT"],
            use_tls=True,
            timeout=30
        ) as smtp:
            await smtp.login(CONFIG["SMTP"]["USER"], CONFIG["SMTP"]["PASSWORD"])
            await smtp.send_message(message)
        logger.info(f"Email sent: {subject}")
    except Exception as e:
        logger.error(f"Email sending failed: {e}", exc_info=True)
        raise


@dp.message(security_filter, F.content_type == "text")
async def handle_text(message: types.Message):
    sender = {
        "name": message.from_user.full_name,
        "username": message.from_user.username
    }

    if not await is_allowed_to_send(message.from_user.id):
        await message.reply("🚫 Слишком много сообщений. Попробуйте позже.")
        return

    email = create_email_template(sender, message.text)

    try:
        await send_email(
            subject=f"💬 Сообщение от {one_line(sender['name'])}",
            message=email
        )
        await message.reply("✅ Сообщение отправлено на email!")
    except Exception as e:
        logger.error(f"Text handling error: {e}", exc_info=True)
        await message.reply("❌ Не удалось отправить сообщение")


@dp.message(security_filter, F.content_type.in_(["photo", "document"]))
async def handle_files(message: types.Message):
    sender = {
        "name": message.from_user.full_name,
        "username": message.from_user.username
    }

    if not await is_allowed_to_send(message.from_user.id):
        await message.reply("🚫 Слишком много сообщений. Попробуйте позже.")
        return

    file_path = None
    try:
        if message.content_type == "photo":
            file = message.photo[-1]
            ext = ".jpg"
        else:
            file = message.document
            ext = Path(file.file_name or "file.bin").suffix

        if file.file_size and file.file_size > MAX_FILE_SIZE:
            await message.reply("❌ Файл больше 20 МБ — Telegram не даёт скачать такой файл боту.")
            return

        file_path = Path(tempfile.gettempdir()) / f"{file.file_id}{ext}"
        file_path.parent.mkdir(exist_ok=True, parents=True)

        await bot.download(file, destination=file_path)

        email = create_email_template(
            sender,
            file_path.name,
            is_file=True
        )

        await send_email(
            subject=f"📎 Файл от {one_line(sender['name'])}",
            message=email,
            attachment_path=str(file_path)
        )

        await message.reply("✅ Файл успешно отправлен на email!")
    except Exception as e:
        logger.error(f"File handling error: {e}", exc_info=True)
        await message.reply("❌ Произошла ошибка при отправке файла")
    finally:
        with suppress(Exception):
            if file_path and file_path.exists():
                file_path.unlink()


@dp.message(security_filter)
async def handle_unsupported(message: types.Message):
    await message.reply(
        "⚠️ Этот тип сообщений не поддерживается.\n"
        "Отправьте текст, фото или документ."
    )


@dp.message()
async def handle_unauthorized(message: types.Message):
    if message.from_user is None:
        await message.reply("⛔️ Доступ запрещен")
        return
    await message.reply(
        "⛔️ Доступ запрещен\n\n"
        f"Ваш ID: {message.from_user.id}\n"
        "Обратитесь к администратору для получения доступа"
    )


async def main():
    logger.info("Starting bot...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
