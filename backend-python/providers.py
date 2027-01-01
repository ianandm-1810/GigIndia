from __future__ import annotations

import asyncio
import smtplib
import ssl
import os
import logging
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

import httpx

logger = logging.getLogger("gigindia.providers")
BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"


def escape_html(value: Any = "") -> str:
    text = str(value or "")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")


async def send_email(to: str, subject: str, html: str, reply_to: str | None = None, sender_name: str = "GIG INDIA") -> None:
    api_key = os.getenv("BREVO_API_KEY", "").strip()
    sender_email = os.getenv("EMAIL_USER", "").strip()
    provider = os.getenv("EMAIL_PROVIDER", "").strip().lower() or ("brevo" if api_key else "smtp")

    if provider == "smtp":
        email_password = os.getenv("EMAIL_PASS", "").replace(" ", "").strip()
        if not sender_email or not email_password:
            raise RuntimeError("SMTP email is not configured. Set EMAIL_USER and EMAIL_PASS to a Gmail address and App Password.")

        message = EmailMessage()
        message["From"] = formataddr((sender_name, sender_email))
        message["To"] = to
        message["Subject"] = subject
        if reply_to:
            message["Reply-To"] = reply_to
        message.set_content("This email contains HTML content. Open it in an email app that supports HTML.")
        message.add_alternative(html, subtype="html")
        smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
        try:
            smtp_port = int(os.getenv("SMTP_PORT", "587"))
        except ValueError:
            raise RuntimeError("SMTP_PORT must be a valid port number.") from None

        def deliver() -> None:
            context = ssl.create_default_context()
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15, context=context) as client:
                    client.login(sender_email, email_password)
                    client.send_message(message)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as client:
                    client.ehlo()
                    client.starttls(context=context)
                    client.ehlo()
                    client.login(sender_email, email_password)
                    client.send_message(message)

        try:
            await asyncio.to_thread(deliver)
        except Exception as exc:
            logger.error("SMTP email delivery failed (%s)", exc.__class__.__name__)
            raise RuntimeError("SMTP email delivery failed. Check EMAIL_USER, the Gmail App Password, and SMTP settings.") from None
        logger.info("Email accepted by the SMTP provider")
        return

    if provider != "brevo":
        raise RuntimeError("EMAIL_PROVIDER must be set to 'brevo' or 'smtp'.")
    if not api_key or not sender_email:
        raise RuntimeError("Brevo email is not configured. Set BREVO_API_KEY and a verified EMAIL_USER sender.")
    payload: dict[str, Any] = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to}],
        "subject": subject,
        "htmlContent": html,
    }
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    async with httpx.AsyncClient(timeout=10) as client:
        result = await client.post(
            BREVO_ENDPOINT,
            json=payload,
            headers={"accept": "application/json", "api-key": api_key},
        )
    if not result.is_success:
        # Do not include provider bodies or credentials in logs/responses.
        logger.error("Transactional email provider rejected the request (HTTP %s)", result.status_code)
        raise RuntimeError(f"Email provider rejected the request (HTTP {result.status_code}).")
    logger.info("Email accepted by the transactional email provider")


def password_reset_template(reset_url: str) -> str:
    safe_url = escape_html(reset_url)
    return f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
      <h2 style="color: #7954f4;">GIG INDIA Password Reset</h2>
      <p>Tumne password reset request ki hai.</p>
      <p>Neeche wale button pe click karo:</p>
      <a href="{safe_url}" style="background:#7954f4;color:white;padding:12px 24px;text-decoration:none;border-radius:6px;display:inline-block;">Reset Password</a>
      <p style="color:#666;margin-top:20px;">Yeh link 10 minutes mein expire ho jaayega.</p>
      <p style="color:#666;">Agar tumne request nahi ki toh ignore karo.</p>
    </div>
    """


def proposal_accepted_template(gig_title: str, chat_url: str) -> str:
    return f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #17131b;">
      <h2>Good news from GIG INDIA</h2>
      <p>Your proposal for <strong>{escape_html(gig_title)}</strong> was accepted.</p>
      <p>Your private project chat is ready. Only you and the client assigned to this gig can access it.</p>
      <p><a href="{escape_html(chat_url)}" style="display:inline-block;padding:12px 20px;border-radius:8px;background:#7954f4;color:#fff;text-decoration:none;font-weight:bold;">Open project chat</a></p>
      <p>If you are not signed in, log in with your GIG INDIA account first, then open this link again.</p>
    </div>
    """


async def send_support_email(data: dict[str, Any]) -> None:
    recipient = os.getenv("SUPPORT_EMAIL", "").strip() or os.getenv("EMAIL_USER", "").strip()
    if not recipient:
        raise RuntimeError("Support email recipient is not configured")
    safe_name = escape_html(data.get("name"))
    safe_email = escape_html(data.get("email"))
    safe_role = escape_html(data.get("role"))
    safe_topic = escape_html(data.get("topic"))
    safe_message = escape_html(data.get("message")).replace("\r\n", "\n").replace("\n", "<br>")
    html = (
        '<div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;color:#17131b">'
        "<h2>New support request</h2>"
        f"<p><b>Name:</b> {safe_name}</p><p><b>Email:</b> {safe_email}</p>"
        f"<p><b>Account type:</b> {safe_role}</p><p><b>Topic:</b> {safe_topic}</p>"
        f"<p><b>Message:</b></p><p>{safe_message}</p></div>"
    )
    await send_email(recipient, f"[GIG INDIA support] {data.get('topic', '')}", html, reply_to=str(data.get("email", "")), sender_name="GIG INDIA Support")


def whatsapp_text(kind: str, *values: Any) -> str:
    if kind == "proposalReceived":
        return f'🎉 GIG INDIA: New proposal received on your gig "{values[0]}". Log in to review it.'
    if kind == "proposalAccepted":
        return f'✅ GIG INDIA: Your proposal was accepted for "{values[0]}". Open GIG INDIA to start working.'
    if kind == "paymentReceived":
        return f"💰 GIG INDIA: ₹{values[0]} has been released to your account. Great work!"
    if kind == "gigCompleted":
        return f'🏆 GIG INDIA: Gig "{values[0]}" marked complete. Leave a review!'
    if kind == "paymentEscrowed":
        return f'💳 GIG INDIA: ₹{values[1]} for "{values[0]}" has been received. After the client closes the project, an admin reviews and approves the student payout.'
    return ""


async def send_whatsapp(to: str | None, message: str) -> None:
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    sender = os.getenv("TWILIO_WHATSAPP_NUMBER", "").strip()
    if not to or not sid or not token or not sender:
        return
    normalized = str(to).strip()
    if normalized.startswith("whatsapp:"):
        normalized = normalized.removeprefix("whatsapp:")
    if normalized.startswith("+"):
        destination = normalized
    else:
        destination = f"+91{normalized}"
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    try:
        async with httpx.AsyncClient(timeout=10, auth=(sid, token)) as client:
            result = await client.post(url, data={"From": sender, "To": f"whatsapp:{destination}", "Body": message})
        if not result.is_success:
            logger.warning("WhatsApp provider rejected notification (HTTP %s)", result.status_code)
    except httpx.HTTPError as exc:
        logger.warning("WhatsApp notification failed: %s", exc.__class__.__name__)
