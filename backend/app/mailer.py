"""Отправка уведомлений пациентам по e-mail через SMTP.

Если SMTP_ENABLED=false, письма остаются в журнале со статусом QUEUED.
"""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from .config import settings


def configuration_error() -> str | None:
    if not settings.smtp_enabled:
        return "SMTP выключен"
    if not settings.smtp_host.strip() or not settings.smtp_from.strip():
        return "Укажите SMTP_HOST и SMTP_FROM"
    if settings.smtp_user.strip() and (
        not settings.smtp_password or not settings.smtp_password.get_secret_value().strip()
    ):
        return "Для SMTP-аутентификации требуется пароль"
    return None


def is_configured() -> bool:
    return configuration_error() is None


def build_message(to_email: str, subject: str, text: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from
    msg["To"] = to_email
    msg.set_content(text)
    return msg


def send_email(to_email: str | None, subject: str, text: str) -> tuple[bool, str | None]:
    """Вернуть (отправлено, ошибка). Никогда не бросает исключение наружу."""
    if not to_email:
        return False, "у пациента не указан e-mail"
    config_error = configuration_error()
    if config_error:
        return False, config_error
    try:
        msg = build_message(to_email, subject, text)
        if settings.smtp_use_ssl:
            client = smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=settings.smtp_timeout_seconds,
                context=ssl.create_default_context(),
            )
        else:
            client = smtplib.SMTP(
                settings.smtp_host,
                settings.smtp_port,
                timeout=settings.smtp_timeout_seconds,
            )
        with client as smtp:
            smtp.ehlo()
            if settings.smtp_starttls and not settings.smtp_use_ssl:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if settings.smtp_user:
                if not settings.smtp_password:
                    return False, "для SMTP-аутентификации требуется пароль"
                smtp.login(settings.smtp_user, settings.smtp_password.get_secret_value())
            smtp.send_message(msg)
        return True, None
    except Exception as exc:  # сеть, авторизация, TLS — фиксируем в журнале
        return False, str(exc)[:300]
