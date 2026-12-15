import os
import asyncio
import logging
import html
import tempfile
import re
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
    "ALLOWED_RECIPIENTS": [
        addr.strip().lower()
        for addr in os.getenv("ALLOWED_RECIPIENTS", "").split(",")
        if addr.strip()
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


def create_email_template(sender: SenderInfo, content: str, is_file: bool = False, recipient: str | None = None) -> MIMEMultipart:
    message = MIMEMultipart()
    message["From"] = f'Telegram Bot <{CONFIG["SMTP"]["USER"]}>'
    message["To"] = recipient or CONFIG["SMTP"]["RECEIVER"]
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


async def send_email(subject: str, message: MIMEMultipart, attachment_path: str = None, attachment_name: str | None = None):
    message["Subject"] = subject
    if attachment_path:
        filename = attachment_name or Path(attachment_path).name
        with open(attachment_path, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=filename)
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


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class FileTooLarge(Exception):
    """Файл превышает лимит Bot API на скачивание."""


def parse_mail_command(text: str) -> tuple[str | None, str]:
    """/mail addr [text] (или /mail@bot ...) -> (addr, text)."""
    parts = (text or "").split(maxsplit=2)
    if not parts or not (parts[0] == "/mail" or parts[0].startswith("/mail@")):
        return None, ""
    recipient = parts[1] if len(parts) > 1 else None
    body = parts[2] if len(parts) > 2 else ""
    return recipient, body


def is_valid_recipient(addr: str | None) -> bool:
    return bool(addr) and len(addr) <= 254 and bool(EMAIL_RE.fullmatch(addr))


def is_allowed_recipient(addr: str) -> bool:
    """Если ALLOWED_RECIPIENTS пуст — разрешены любые валидные адреса."""
    allowed = CONFIG["ALLOWED_RECIPIENTS"]
    return not allowed or addr.lower() in allowed


async def email_text(sender: SenderInfo, text: str, recipient: str) -> None:
    email = create_email_template(sender, text, recipient=recipient)
    await send_email(
        subject=f"💬 Сообщение от {one_line(sender['name'])}",
        message=email
    )


def safe_attachment_name(file_name: str | None, default: str = "file.bin") -> str:
    """Оставить от имени файла только безопасное базовое имя."""
    name = (file_name or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '\r\n\t"')
    name = name.strip()
    if not name or name in (".", ".."):
        name = default
    return name[:200]


async def email_file(src_message: types.Message, sender: SenderInfo, recipient: str) -> None:
    if src_message.content_type == "photo":
        file = src_message.photo[-1]
        display_name = f"photo_{datetime.now():%Y%m%d_%H%M%S}.jpg"
    elif src_message.content_type == "document":
        file = src_message.document
        display_name = safe_attachment_name(file.file_name)
    else:
        raise ValueError("Unsupported content type for file sending")

    if file.file_size and file.file_size > MAX_FILE_SIZE:
        raise FileTooLarge()

    ext = Path(display_name).suffix or ".bin"
    file_path = Path(tempfile.gettempdir()) / f"{file.file_id}{ext}"
    file_path.parent.mkdir(exist_ok=True, parents=True)
    try:
        await bot.download(file, destination=file_path)
        email = create_email_template(sender, display_name, is_file=True, recipient=recipient)
        await send_email(
            subject=f"📎 Файл от {one_line(sender['name'])}",
            message=email,
            attachment_path=str(file_path),
            attachment_name=display_name
        )
    finally:
        with suppress(Exception):
            if file_path.exists():
                file_path.unlink()


@dp.message(security_filter, F.text.regexp(r"^/mail(?:@\w+)?(?:\s|$)") | F.caption.regexp(r"^/mail(?:@\w+)?(?:\s|$)"))
async def handle_mail(message: types.Message):
    sender = {
        "name": message.from_user.full_name,
        "username": message.from_user.username
    }

    recipient, body = parse_mail_command(message.text or message.caption or "")
    if not is_valid_recipient(recipient):
        await message.reply("❌ Укажите корректный адрес: /mail адрес@example.com [текст]")
        return
    if not is_allowed_recipient(recipient):
        await message.reply("❌ Этот адрес не входит в список разрешённых (ALLOWED_RECIPIENTS).")
        return
    if not await is_allowed_to_send(message.from_user.id):
        await message.reply("🚫 Слишком много сообщений. Попробуйте позже.")
        return

    src = message.reply_to_message
    if src is None:
        if message.content_type in ("photo", "document"):
            try:
                await email_file(message, sender, recipient)
                await message.reply(f"✅ Файл отправлен на {recipient}!")
            except FileTooLarge:
                await message.reply("❌ Файл больше 20 МБ — Telegram не даёт скачать такой файл боту.")
            except Exception as e:
                logger.error(f"Mail command error: {e}", exc_info=True)
                await message.reply("❌ Не удалось отправить сообщение")
            return

        if not body:
            await message.reply(
                "❌ Напишите текст после адреса или ответьте командой /mail "
                "на сообщение с текстом или файлом."
            )
            return
        try:
            await email_text(sender, body, recipient)
            await message.reply(f"✅ Сообщение отправлено на {recipient}!")
        except Exception as e:
            logger.error(f"Mail command error: {e}", exc_info=True)
            await message.reply("❌ Не удалось отправить сообщение")
        return

    try:
        if src.content_type == "text":
            await email_text(sender, src.text or "", recipient)
            await message.reply(f"✅ Сообщение отправлено на {recipient}!")
        elif src.content_type in ("photo", "document"):
            await email_file(src, sender, recipient)
            await message.reply(f"✅ Файл отправлен на {recipient}!")
        else:
            await message.reply("⚠️ Поддерживаются только текст, фото и документы.")
    except FileTooLarge:
        await message.reply("❌ Файл больше 20 МБ — Telegram не даёт скачать такой файл боту.")
    except Exception as e:
        logger.error(f"Mail command error: {e}", exc_info=True)
        await message.reply("❌ Не удалось отправить сообщение")


@dp.message(security_filter, F.content_type == "text")
async def handle_text(message: types.Message):
    sender = {
        "name": message.from_user.full_name,
        "username": message.from_user.username
    }

    if not await is_allowed_to_send(message.from_user.id):
        await message.reply("🚫 Слишком много сообщений. Попробуйте позже.")
        return

    try:
        await email_text(sender, message.text, CONFIG["SMTP"]["RECEIVER"])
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

    try:
        await email_file(message, sender, CONFIG["SMTP"]["RECEIVER"])
        await message.reply("✅ Файл успешно отправлен на email!")
    except FileTooLarge:
        await message.reply("❌ Файл больше 20 МБ — Telegram не даёт скачать такой файл боту.")
    except Exception as e:
        logger.error(f"File handling error: {e}", exc_info=True)
        await message.reply("❌ Произошла ошибка при отправке файла")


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
