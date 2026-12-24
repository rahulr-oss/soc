import html
import json
import os
import smtplib
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def _build_email_bodies(request_record: dict, accept_url: str, reject_url: str, period_timing: str):
    requester_name = request_record.get("requester_name", "")
    requester_id = request_record.get("requester_faculty_id", "")
    target_name = request_record.get("target_name", "")
    adj_date = str(request_record.get("adjustment_date", ""))
    day_of_week = request_record.get("day_of_week", "")
    period = request_record.get("period", "")
    subject_details = request_record.get("subject_details", "")
    reason = (request_record.get("reason") or "").strip()
    expires_at = str(request_record.get("token_expires_at", ""))

    subject = (
        f"Class Takeover Request: {adj_date} ({day_of_week}) – Period {period} "
        f"from {requester_name}"
    )

    reason_line_txt = f"Reason: {reason}\n" if reason else ""
    text_body = (
        f"Hello {target_name},\n\n"
        f"{requester_name} ({requester_id}) has requested you to cover their class:\n\n"
        f"Date & Day: {adj_date} ({day_of_week})\n"
        f"Period & Timing: Period {period} ({period_timing})\n"
        f"Class / Room: {subject_details}\n"
        f"{reason_line_txt}"
        f"Link Expires At: {expires_at}\n\n"
        f"Accept Takeover:\n{accept_url}\n\n"
        f"Reject Takeover:\n{reject_url}\n\n"
        f"Note: Timetable changes apply only after you accept and the Coordinator approves.\n"
    )

    reason_row_html = (
        f"<tr><td style='padding:8px;border:1px solid #cbd5e1;font-weight:600;'>Reason</td>"
        f"<td style='padding:8px;border:1px solid #cbd5e1;'>{html.escape(reason)}</td></tr>"
        if reason
        else ""
    )

    html_body = f"""
    <div style="font-family:Inter,Arial,sans-serif;max-width:600px;margin:0 auto;color:#0f172a;">
      <h2 style="margin-bottom:8px;color:#1d4ed8;">Class Takeover Request</h2>
      <p style="margin-top:0;">Hello <strong>{html.escape(target_name)}</strong>,</p>
      <p>
        <strong>{html.escape(requester_name)} ({html.escape(requester_id)})</strong> has requested you
        to cover the following scheduled class:
      </p>
      <table style="width:100%;border-collapse:collapse;margin:16px 0;font-size:14px;">
        <tr>
          <td style="padding:8px;border:1px solid #cbd5e1;font-weight:600;width:36%;">Date & Day</td>
          <td style="padding:8px;border:1px solid #cbd5e1;">{html.escape(adj_date)} ({html.escape(day_of_week)})</td>
        </tr>
        <tr>
          <td style="padding:8px;border:1px solid #cbd5e1;font-weight:600;">Period & Timing</td>
          <td style="padding:8px;border:1px solid #cbd5e1;">Period {html.escape(str(period))} ({html.escape(period_timing)})</td>
        </tr>
        <tr>
          <td style="padding:8px;border:1px solid #cbd5e1;font-weight:600;">Class / Room</td>
          <td style="padding:8px;border:1px solid #cbd5e1;">{html.escape(subject_details)}</td>
        </tr>
        {reason_row_html}
        <tr>
          <td style="padding:8px;border:1px solid #cbd5e1;font-weight:600;">Link Expires At</td>
          <td style="padding:8px;border:1px solid #cbd5e1;">{html.escape(expires_at)}</td>
        </tr>
      </table>
      <div style="margin:24px 0;">
        <a href="{html.escape(accept_url)}"
           style="display:inline-block;background:#16a34a;color:#ffffff;text-decoration:none;
                  padding:11px 20px;border-radius:6px;font-weight:600;margin-right:10px;">
          Accept Takeover
        </a>
        <a href="{html.escape(reject_url)}"
           style="display:inline-block;background:#dc2626;color:#ffffff;text-decoration:none;
                  padding:11px 20px;border-radius:6px;font-weight:600;">
          Reject Takeover
        </a>
      </div>
      <p style="font-size:12px;color:#64748b;">
        Both timetables remain unchanged until you accept and the Timetable Coordinator approves.
      </p>
    </div>
    """
    return subject, text_body, html_body


def _send_via_brevo(
    api_key: str,
    sender_email: str,
    sender_name: str,
    to_email: str,
    to_name: str,
    subject: str,
    text_body: str,
    html_body: str,
) -> bool:
    payload = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to_email, "name": to_name or to_email}],
        "subject": subject,
        "textContent": text_body,
        "htmlContent": html_body,
    }
    req = Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": api_key,
            "content-type": "application/json",
            "user-agent": "cse-timetable-coordinator/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except (HTTPError, URLError, OSError) as exc:
        print(f"[email_service] Brevo API send failed: {exc}")
        return False


def _send_via_smtp(
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_password: str,
    sender_email: str,
    sender_name: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
) -> bool:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{sender_name} <{sender_email}>" if sender_name else sender_email
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as server:
                if smtp_user and smtp_password:
                    server.login(smtp_user, smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                if smtp_user and smtp_password:
                    server.login(smtp_user, smtp_password)
                server.send_message(msg)
        return True
    except Exception as exc:
        print(f"[email_service] SMTP send failed: {exc}")
        return False


def send_adjustment_request_email(
    request_record: dict,
    accept_url: str,
    reject_url: str,
    period_timing: str,
    app_config=None,
) -> bool:
    """
    Send the Faculty-2 takeover approval email.
    Uses Brevo HTTPS API (port 443, works on Render Free Tier) if BREVO_API_KEY is set,
    otherwise falls back to SMTP if SMTP_HOST / SMTP_USER / SMTP_PASSWORD are set.
    """
    to_email = (request_record.get("target_email") or "").strip()
    to_name = (request_record.get("target_name") or "").strip()
    if not to_email:
        return False

    sender_name = (
        os.environ.get("MAIL_FROM_NAME", "").strip()
        or "CSE Timetable Coordinator"
    )
    sender_email = (
        os.environ.get("MAIL_FROM_EMAIL", "").strip()
        or os.environ.get("SMTP_USER", "").strip()
    )

    subject, text_body, html_body = _build_email_bodies(
        request_record=request_record,
        accept_url=accept_url,
        reject_url=reject_url,
        period_timing=period_timing,
    )

    brevo_api_key = os.environ.get("BREVO_API_KEY", "").strip()
    if brevo_api_key and sender_email:
        return _send_via_brevo(
            api_key=brevo_api_key,
            sender_email=sender_email,
            sender_name=sender_name,
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )

    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_password = os.environ.get("SMTP_PASSWORD", "").strip()

    if smtp_host and sender_email:
        return _send_via_smtp(
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            sender_email=sender_email,
            sender_name=sender_name,
            to_email=to_email,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )

    return False