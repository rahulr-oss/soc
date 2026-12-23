from email.message import EmailMessage
import logging
import os
import smtplib

logger = logging.getLogger(__name__)


def send_adjustment_request_email(
    request_record: dict,
    accept_url: str,
    reject_url: str,
    period_timing: str,
    app_config: dict | None = None,
) -> bool:
    """
    Send takeover request email to Faculty-2 with signed single-use Accept and Reject links.
    Supports custom `MAIL_SENDER` callable or `MAIL_OUTBOX` list in `app_config` for testing.
    """
    recipient = (request_record.get("target_email") or "").strip()
    if not recipient:
        return False

    subject = (
        f"[CSE Timetable] Class Takeover Request: {request_record['day_of_week']} "
        f"({request_record['adjustment_date']}) – Period {request_record['period']} ({period_timing})"
    )

    text_body = (
        f"Dear {request_record['target_name']} ({request_record['target_faculty_id']}),\n\n"
        f"{request_record['requester_name']} ({request_record['requester_faculty_id']}) has requested "
        f"a temporary class adjustment for the following slot:\n\n"
        f"  Date: {request_record['adjustment_date']} ({request_record['day_of_week']})\n"
        f"  Time Slot: Period {request_record['period']} ({period_timing})\n"
        f"  Class / Room: {request_record['subject_details']}\n"
        f"  Note: {request_record.get('reason') or 'None'}\n"
        f"  Links Expire At: {request_record['token_expires_at']}\n\n"
        f"Please respond using one of the single-use links below:\n"
        f"  ACCEPT: {accept_url}\n"
        f"  REJECT: {reject_url}\n\n"
        f"Note: Each request can be resolved once. Your permanent timetable remains unchanged; "
        f"after Coordinator approval, this temporary allocation applies only to {request_record['adjustment_date']} "
        f"and automatically reverts once the class time ends.\n"
    )

    html_body = f"""
    <div style="font-family: Inter, Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #0f172a;">
      <h2 style="color: #1e293b; margin-bottom: 8px;">Temporary Class Adjustment Request</h2>
      <p>Dear <strong>{request_record['target_name']}</strong> ({request_record['target_faculty_id']}),</p>
      <p>
        <strong>{request_record['requester_name']}</strong> ({request_record['requester_faculty_id']})
        has requested you to cover their class for a single date:
      </p>
      <table style="width: 100%; border-collapse: collapse; margin: 16px 0; background: #f8fafc;">
        <tr><td style="padding: 8px 12px; border: 1px solid #cbd5e1;"><strong>Date & Day</strong></td>
            <td style="padding: 8px 12px; border: 1px solid #cbd5e1;">{request_record['adjustment_date']} ({request_record['day_of_week']})</td></tr>
        <tr><td style="padding: 8px 12px; border: 1px solid #cbd5e1;"><strong>Period & Timing</strong></td>
            <td style="padding: 8px 12px; border: 1px solid #cbd5e1;">Period {request_record['period']} ({period_timing})</td></tr>
        <tr><td style="padding: 8px 12px; border: 1px solid #cbd5e1;"><strong>Class / Room</strong></td>
            <td style="padding: 8px 12px; border: 1px solid #cbd5e1;">{request_record['subject_details']}</td></tr>
        <tr><td style="padding: 8px 12px; border: 1px solid #cbd5e1;"><strong>Reason</strong></td>
            <td style="padding: 8px 12px; border: 1px solid #cbd5e1;">{request_record.get('reason') or '—'}</td></tr>
        <tr><td style="padding: 8px 12px; border: 1px solid #cbd5e1;"><strong>Link Expiry</strong></td>
            <td style="padding: 8px 12px; border: 1px solid #cbd5e1;">{request_record['token_expires_at']}</td></tr>
      </table>
      <div style="margin: 24px 0;">
        <a href="{accept_url}" style="display:inline-block;padding:10px 20px;background:#16a34a;color:#ffffff;text-decoration:none;border-radius:8px;font-weight:600;margin-right:10px;">
          Accept Takeover
        </a>
        <a href="{reject_url}" style="display:inline-block;padding:10px 20px;background:#dc2626;color:#ffffff;text-decoration:none;border-radius:8px;font-weight:600;">
          Reject Request
        </a>
      </div>
      <p style="font-size: 12px; color: #64748b;">
        These links are cryptographically signed and single-use. Once accepted, rejected, or expired, both links become invalid.
      </p>
    </div>
    """

    if app_config:
        custom_sender = app_config.get("MAIL_SENDER")
        if callable(custom_sender):
            custom_sender(
                to=recipient,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                accept_url=accept_url,
                reject_url=reject_url,
                request_record=request_record,
            )
            return True

        outbox = app_config.get("MAIL_OUTBOX")
        if isinstance(outbox, list):
            outbox.append(
                {
                    "to": recipient,
                    "subject": subject,
                    "text_body": text_body,
                    "html_body": html_body,
                    "accept_url": accept_url,
                    "reject_url": reject_url,
                    "request_uuid": request_record["request_uuid"],
                }
            )
            return True

    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    if not smtp_host:
        logger.warning(
            "SMTP_HOST not configured; skipping outbound email to %s for request %s",
            recipient,
            request_record["request_uuid"],
        )
        return False

    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USERNAME", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    use_tls = os.environ.get("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes")
    from_email = os.environ.get("SMTP_FROM_EMAIL", smtp_user or "noreply@cse-timetable.local")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_email
    msg["To"] = recipient
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
        if use_tls:
            server.starttls()
        if smtp_user and smtp_pass:
            server.login(smtp_user, smtp_pass)
        server.send_message(msg)

    return True