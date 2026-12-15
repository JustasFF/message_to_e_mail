import asyncio
import os
import sys
import types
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
os.environ["ALLOWED_RECIPIENTS"] = ""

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


def test_parse_mail_command():
    assert main.parse_mail_command("/mail a@b.co") == ("a@b.co", "")
    assert main.parse_mail_command("/mail a@b.co hello\nworld") == ("a@b.co", "hello\nworld")
    assert main.parse_mail_command("/mail@mybot a@b.co hi") == ("a@b.co", "hi")
    assert main.parse_mail_command("/mail") == (None, "")
    assert main.parse_mail_command("просто текст") == (None, "")


def test_recipient_validation():
    assert main.is_valid_recipient("user.name+tag@example.co.uk")
    assert not main.is_valid_recipient("bad@")
    assert not main.is_valid_recipient("a@b.co\nBcc: x@y.co")
    assert not main.is_valid_recipient(None)


def test_template_recipient_override():
    sender = {"name": "T", "username": "t"}
    assert main.create_email_template(sender, "hi", recipient="other@example.com")["To"] == "other@example.com"
    assert main.create_email_template(sender, "hi")["To"] == "to@example.com"


def test_allowed_recipient_list(monkeypatch):
    monkeypatch.setitem(main.CONFIG, "ALLOWED_RECIPIENTS", ["ok@example.com"])
    assert main.is_allowed_recipient("ok@example.com")
    assert main.is_allowed_recipient("OK@example.com")
    assert not main.is_allowed_recipient("other@example.com")
    monkeypatch.setitem(main.CONFIG, "ALLOWED_RECIPIENTS", [])
    assert main.is_allowed_recipient("any@example.com")


class FakeMessage:
    def __init__(self, text, from_user, reply_to_message=None, content_type="text", caption=None):
        self.text = text
        self.from_user = from_user
        self.reply_to_message = reply_to_message
        self.content_type = content_type
        self.caption = caption
        self.replies = []

    async def reply(self, text):
        self.replies.append(text)


def fake_sender():
    return types.SimpleNamespace(full_name="Tester", username="tester", id=111)


def test_handle_mail_sends_to_manual_recipient(monkeypatch):
    sent = []
    async def fake_send(subject, message, attachment_path=None):
        sent.append((subject, message))
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main, "user_message_log", {})

    msg = FakeMessage("/mail other@example.com Привет из теста", fake_sender())
    asyncio.run(main.handle_mail(msg))

    assert len(sent) == 1
    assert sent[0][1]["To"] == "other@example.com"
    body = sent[0][1].get_payload()[0].get_payload(decode=True).decode("utf-8")
    assert "Привет из теста" in body
    assert "other@example.com" in msg.replies[-1]


def test_handle_mail_reply_to_text_message(monkeypatch):
    sent = []
    async def fake_send(subject, message, attachment_path=None):
        sent.append(message)
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main, "user_message_log", {})

    original = FakeMessage("Текст из reply", fake_sender())
    command = FakeMessage("/mail other@example.com", fake_sender(), reply_to_message=original)
    asyncio.run(main.handle_mail(command))

    assert len(sent) == 1 and sent[0]["To"] == "other@example.com"
    body = sent[0].get_payload()[0].get_payload(decode=True).decode("utf-8")
    assert "Текст из reply" in body


def test_handle_mail_rejects_bad_and_not_allowed(monkeypatch, ):
    async def fake_send(*a, **k):
        raise AssertionError("send_email must not be called")
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main, "user_message_log", {})

    bad = FakeMessage("/mail not-an-email текст", fake_sender())
    asyncio.run(main.handle_mail(bad))
    assert "корректный адрес" in bad.replies[-1]

    monkeypatch.setitem(main.CONFIG, "ALLOWED_RECIPIENTS", ["only@example.com"])
    blocked = FakeMessage("/mail other@example.com текст", fake_sender())
    asyncio.run(main.handle_mail(blocked))
    assert "ALLOWED_RECIPIENTS" in blocked.replies[-1]


def test_mail_filter_matches_caption():
    from aiogram import F

    flt = (F.text.regexp(r"^/mail(?:@\w+)?(?:\s|$)")
           | F.caption.regexp(r"^/mail(?:@\w+)?(?:\s|$)"))

    def match(msg):
        result = flt.resolve(msg)
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)
        return bool(result)

    assert match(types.SimpleNamespace(text="/mail a@b.co", caption=None))
    assert match(types.SimpleNamespace(text=None, caption="/mail a@b.co"))
    assert not match(types.SimpleNamespace(text=None, caption="просто подпись"))
    assert not match(types.SimpleNamespace(text=None, caption=None))


def test_handle_mail_caption_on_document(monkeypatch):
    calls = []

    async def fake_email_file(src_message, sender, recipient):
        calls.append((src_message, recipient))

    async def fake_send(*a, **k):
        raise AssertionError("send_email must not be called")

    monkeypatch.setattr(main, "email_file", fake_email_file)
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main, "user_message_log", {})

    doc = FakeMessage(None, fake_sender(), content_type="document",
                      caption="/mail other@example.com")
    asyncio.run(main.handle_mail(doc))

    assert len(calls) == 1
    assert calls[0][0] is doc
    assert calls[0][1] == "other@example.com"
    assert "✅" in doc.replies[-1]


def test_safe_attachment_name():
    assert main.safe_attachment_name("Договор №1 за 2026.pdf") == "Договор №1 за 2026.pdf"
    assert main.safe_attachment_name("C:\\Users\\x\\Отчёт (финал).docx") == "Отчёт (финал).docx"
    assert main.safe_attachment_name("../../etc/passwd") == "passwd"
    assert main.safe_attachment_name('bad\r\nname"file.txt') == "badnamefile.txt"
    assert main.safe_attachment_name(None) == "file.bin"
    assert main.safe_attachment_name("..") == "file.bin"


def test_email_file_preserves_document_name(monkeypatch, tmp_path):
    captured = {}

    async def fake_download(file, destination):
        destination.write_bytes(b"pdf-data")

    async def fake_send(subject, message, attachment_path=None, attachment_name=None):
        captured["name"] = attachment_name
        captured["path"] = Path(attachment_path)
        captured["body"] = message.get_payload()[0].get_payload(decode=True).decode("utf-8")

    monkeypatch.setattr(main, "bot", types.SimpleNamespace(download=fake_download))
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main.tempfile, "gettempdir", lambda: str(tmp_path))

    doc_msg = types.SimpleNamespace(
        content_type="document",
        document=types.SimpleNamespace(file_id="FILEID123", file_size=8, file_name="Счёт №42.pdf"),
    )
    asyncio.run(main.email_file(doc_msg, {"name": "T", "username": "t"}, "to@example.com"))

    assert captured["name"] == "Счёт №42.pdf"
    assert "Счёт №42.pdf" in captured["body"]
    assert captured["name"] == "Счёт №42.pdf"
    assert not captured["path"].exists()  # temp file removed in finally


def test_email_file_photo_gets_readable_name(monkeypatch, tmp_path):
    captured = {}

    async def fake_download(file, destination):
        destination.write_bytes(b"jpg-data")

    async def fake_send(subject, message, attachment_path=None, attachment_name=None):
        captured["name"] = attachment_name

    monkeypatch.setattr(main, "bot", types.SimpleNamespace(download=fake_download))
    monkeypatch.setattr(main, "send_email", fake_send)
    monkeypatch.setattr(main.tempfile, "gettempdir", lambda: str(tmp_path))

    photo_msg = types.SimpleNamespace(
        content_type="photo",
        photo=[types.SimpleNamespace(file_id="PHOTOID123", file_size=8)],
    )
    asyncio.run(main.email_file(photo_msg, {"name": "T", "username": "t"}, "to@example.com"))

    assert captured["name"].startswith("photo_") and captured["name"].endswith(".jpg")
    assert "PHOTOID123" not in captured["name"]


def test_send_email_uses_original_attachment_name(monkeypatch, tmp_path):
    sent = []

    class FakeSMTP:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def login(self, user, password):
            pass
        async def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(main.aiosmtplib, "SMTP", FakeSMTP)

    tmp_file = tmp_path / "BQACAgIAAxkBAAICnWshKDN0k2BUuRoLhyugDyMQzquGAAJ9sAACaGcRScfT_rguuqZIPQQ.pdf"
    tmp_file.write_bytes(b"data")
    msg = main.create_email_template({"name": "T", "username": "t"}, "file", is_file=True)
    asyncio.run(main.send_email("Тема", msg, attachment_path=str(tmp_file), attachment_name="Договор №1.pdf"))

    attachment = sent[0].get_payload()[-1]
    assert attachment.get_filename() == "Договор №1.pdf"
    assert "BQACAgIA" not in attachment.get("Content-Disposition", "")
