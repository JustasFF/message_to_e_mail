import asyncio
import os
import sys
from email.utils import parsedate_to_datetime
from pathlib import Path

# Фиктивное окружение до импорта main: .env не должен влиять на тесты
os.environ["TELEGRAM_BOT_TOKEN"] = "123456789:" + "A" * 35
os.environ["SMTP_SERVER"] = "smtp.example.com"
os.environ["SMTP_PORT"] = "465"
os.environ["EMAIL_USER"] = "bot@example.com"
os.environ["EMAIL_PASSWORD"] = "test-password"
os.environ["EMAIL_RECEIVER"] = "to@example.com"
os.environ["ALLOWED_USERS"] = "111"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


def html_body(message):
    part = message.get_payload()[0]
    return part.get_payload(decode=True).decode("utf-8")


def test_one_line_collapses_newlines():
    assert main.one_line("Bob\nBcc: evil@x.y") == "Bob Bcc: evil@x.y"
    assert main.one_line("  Иван \r\n  Петров  ") == "Иван Петров"
    assert main.one_line(None) == ""


def test_email_template_escapes_html():
    message = main.create_email_template(
        {"name": 'Bob<b>x</b> & "q"', "username": "bob"},
        'Привет <script>alert(1)</script> & <a href="http://evil">ссылка</a>',
    )
    body = html_body(message)
    assert "<script>" not in body
    assert "&lt;script&gt;" in body
    assert 'Bob&lt;b&gt;x&lt;/b&gt; &amp; &quot;q&quot;' in body
    assert "@bob" in body


def test_email_template_username_none():
    body = html_body(main.create_email_template({"name": "Anon", "username": None}, "текст"))
    assert "@None" not in body
    assert "Anon" in body


def test_email_template_escapes_filename():
    body = html_body(
        main.create_email_template({"name": "A", "username": "a"}, "file<x>.pdf", is_file=True)
    )
    assert "file&lt;x&gt;.pdf" in body


def test_date_header_is_rfc_valid():
    message = main.create_email_template({"name": "T", "username": "t"}, "hi")
    parsed = parsedate_to_datetime(message["Date"])
    assert parsed.tzinfo is not None


def test_rate_limit(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(main, "time", lambda: clock["t"])
    monkeypatch.setattr(main, "user_message_log", {})

    async def scenario():
        results = [await main.is_allowed_to_send(1) for _ in range(4)]
        assert results == [True, True, True, False]
        clock["t"] += 61
        assert await main.is_allowed_to_send(1) is True

    asyncio.run(scenario())
