"""Free website trial: visitors document up to TRIAL_SOP_LIMIT processes by
chat or browser voice, with no phone call, so each SOP costs cents instead of
dollars. Limits are enforced here, never trusted from the browser.

Flow: /signup emails a one-time link -> /verify swaps it for a session token
-> /chat runs the interview -> /finish turns the transcript into an SOP,
spends one credit, and emails a copy.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from flask import Blueprint, Response, jsonify, request

log = logging.getLogger("payments.trial")

trial_bp = Blueprint("trial", __name__, url_prefix="/trial")

SOP_LIMIT = int(os.environ.get("TRIAL_SOP_LIMIT", "10"))
MONTHLY_SIGNUP_CAP = int(os.environ.get("TRIAL_MONTHLY_SIGNUP_CAP", "30"))
MODEL = os.environ.get("TRIAL_MODEL", "claude-sonnet-4-6")
TRIAL_PAGE_URL = os.environ.get("TRIAL_PAGE_URL", "https://www.thesopbot.com/free-trial.html")
ALLOWED_ORIGINS = {o.strip() for o in os.environ.get(
    "TRIAL_ALLOWED_ORIGINS", "https://www.thesopbot.com,https://thesopbot.com").split(",") if o.strip()}
NOTIFY_EMAILS = [e.strip() for e in os.environ.get("TRIAL_NOTIFY_EMAILS", "").split(",") if e.strip()]
EMAIL_WEBHOOK_URL = os.environ.get("CUSTOMER_WELCOME_WEBHOOK_URL", "")
EMAIL_WEBHOOK_SECRET = os.environ.get("CUSTOMER_WELCOME_WEBHOOK_SECRET", "")
EMAIL_FROM = os.environ.get("WELCOME_EMAIL_FROM", "")

CRON_SECRET = os.environ.get("CRON_SECRET", "")
WIQ_MIN_SOPS = int(os.environ.get("TRIAL_WIQ_MIN_SOPS", "2"))
REMINDER_FIRST_AFTER = timedelta(hours=24)
REMINDER_SECOND_AFTER = timedelta(hours=72)
REMINDER_MAX_EACH = 2
REMINDER_WINDOW = timedelta(days=21)
REMINDER_MAX_PER_RUN = 50

MAX_USER_TURNS = 60
MAX_MESSAGE_CHARS = 2000
MAX_TRANSCRIPT_CHARS = 60000
MAX_CHAT_CALLS_PER_DAY = 300
VERIFY_LINK_HOURS = 48
RESEND_COOLDOWN_SECONDS = 120
MIN_USER_TURNS_TO_FINISH = 4
COMPLETE_MARKER = "[[INTERVIEW_COMPLETE]]"
START_TURN = "(The visitor has opened the interview. Greet them in one sentence and ask your first question.)"

FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "zoho.com", "yandex.com",
}
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org",
    "yopmail.com", "trashmail.com", "sharklasers.com", "getnada.com", "dispostable.com", "maildrop.cc",
    "throwawaymail.com", "fakeinbox.com", "mintemail.com", "emailondeck.com",
}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)

_HERE = Path(__file__).parent
INTERVIEW_PROMPT = (_HERE / "interview_prompt.txt").read_text(encoding="utf-8")
EXTRACTION_PROMPT = (_HERE / "extraction_prompt.txt").read_text(encoding="utf-8")

_db = None
_claude = None


def _supabase():
    global _db
    if _db is None:
        from supabase import create_client
        _db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    return _db


def _anthropic():
    global _claude
    if _claude is None:
        import anthropic
        _claude = anthropic.Anthropic()
    return _claude


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reason(e: Exception) -> str:
    """Short, key-free failure category for diagnosing upstream errors."""
    name = type(e).__name__
    if name in ("AuthenticationError", "PermissionDeniedError"):
        return name + ": check ANTHROPIC_API_KEY on the backend"
    if "api_key" in str(e) or "ANTHROPIC_API_KEY" in str(e):
        return name + ": ANTHROPIC_API_KEY is not set on the backend"
    return name + ": " + re.sub(r"sk-[A-Za-z0-9_-]+", "[key]", str(e))[:200]


def _err(message: str, status: int):
    return jsonify(error=message), status


# ── CORS: the page lives on the marketing domain, this API on Vercel ─────────

@trial_bp.after_request
def _cors(resp):
    origin = request.headers.get("Origin", "")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Max-Age"] = "600"
    return resp


@trial_bp.route("/<path:_any>", methods=["OPTIONS"])
def _preflight(_any):
    return "", 204


# ── Email (reuses the n8n -> GoHighLevel webhook the welcome email uses) ─────

def _send_email(to: str, subject: str, body_html: str) -> bool:
    if not EMAIL_WEBHOOK_URL:
        log.warning("Email webhook not configured - not sending '%s' to %s", subject, to)
        return False
    try:
        r = requests.post(
            EMAIL_WEBHOOK_URL,
            headers={"x-webhook-secret": EMAIL_WEBHOOK_SECRET, "Content-Type": "application/json"},
            json={"buyer_email": to, "from_email": EMAIL_FROM, "subject": subject, "html": body_html},
            timeout=10,
        )
        r.raise_for_status()
        return True
    except Exception as e:
        log.error("Trial email '%s' to %s failed: %s", subject, to, e)
        return False


def _email_shell(title: str, inner: str) -> str:
    return (
        '<html><body style="margin:0;background:#FAF6EF;font-family:Arial,Helvetica,sans-serif;color:#241F1A;">'
        '<table width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:32px 16px;">'
        '<table width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;background:#fff;'
        'border:1px solid #E3D9C6;border-radius:8px;">'
        '<tr><td style="background:#241F1A;padding:22px 28px;color:#FAF6EF;font:bold 20px Georgia,serif;">'
        'SOPBot<span style="color:#E2934F;">.</span></td></tr>'
        f'<tr><td style="padding:28px;font-size:15px;line-height:1.6;"><h2 style="margin:0 0 14px;'
        f'font-family:Georgia,serif;">{html.escape(title)}</h2>{inner}</td></tr>'
        '<tr><td style="padding:0 28px 24px;font-size:12px;color:#9B9184;">SOPBot by DadaAI</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def _sop_html(sop: dict) -> str:
    e = lambda s: html.escape(str(s or ""))  # noqa: E731
    p = sop.get("process") or {}
    out = [f'<p style="margin:0 0 4px;"><b>Process:</b> {e(p.get("process_name"))}</p>']
    for label, key in (("Purpose", "role_summary"), ("Trigger", "process_trigger"), ("Frequency", "frequency")):
        if p.get(key):
            out.append(f'<p style="margin:0 0 4px;"><b>{label}:</b> {e(p.get(key))}</p>')
    if p.get("tools_and_resources"):
        out.append(f'<p style="margin:0 0 12px;"><b>Tools:</b> {e(", ".join(p["tools_and_resources"]))}</p>')
    out.append('<h3 style="font-family:Georgia,serif;margin:18px 0 6px;">Steps</h3>')
    for s in p.get("steps") or []:
        out.append(f'<p style="margin:10px 0 2px;"><b>Step {e(s.get("step_number"))}: {e(s.get("title"))}</b></p>'
                   f'<p style="margin:0 0 2px;">{e(s.get("description"))}</p>')
        if s.get("tools_used"):
            out.append(f'<p style="margin:0;color:#5C5348;">Tools: {e(", ".join(s["tools_used"]))}</p>')
        if s.get("completion_indicator"):
            out.append(f'<p style="margin:0;color:#5C5348;">Done when: {e(s["completion_indicator"])}</p>')
    if p.get("exception_handling"):
        out.append('<h3 style="font-family:Georgia,serif;margin:18px 0 6px;">If something goes wrong</h3><ul>')
        out += [f"<li>{e(x)}</li>" for x in p["exception_handling"]]
        out.append("</ul>")
    if p.get("completion_criteria"):
        out.append(f'<p><b>Complete when:</b> {e(p["completion_criteria"])}</p>')
    if p.get("insider_notes"):
        out.append(f'<p><b>Tips for new hires:</b> {e(p["insider_notes"])}</p>')
    return "".join(out)


# ── Auth helpers ─────────────────────────────────────────────────────────────

def _current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    res = _supabase().table("trial_users").select("*").eq("session_token_hash", _hash(token)).limit(1).execute()
    return res.data[0] if res.data else None


def _public_profile(user: dict) -> dict:
    sops = (_supabase().table("trial_sops").select("id, process_name, created_at")
            .eq("trial_user_id", user["id"]).order("created_at", desc=True).execute().data or [])
    return {
        "name": user["name"], "company": user["company"], "email": user["email"],
        "sops_used": user["sops_used"], "sop_limit": SOP_LIMIT, "sops": sops,
        "wiq_requested": bool(user.get("wiq_requested_at")), "wiq_min_sops": WIQ_MIN_SOPS,
    }


def _validated_messages(raw):
    """Client keeps the conversation. Accept only alternating assistant/user
    plain-text turns, starting with the assistant greeting, within size caps."""
    if not isinstance(raw, list):
        return None, "messages must be a list"
    msgs = []
    for i, m in enumerate(raw):
        if not isinstance(m, dict) or not isinstance(m.get("content"), str):
            return None, "invalid message"
        role = m.get("role")
        expected = "assistant" if i % 2 == 0 else "user"
        if role != expected:
            return None, "messages must alternate, starting with the assistant"
        content = m["content"].strip()
        if not content or len(content) > MAX_MESSAGE_CHARS:
            return None, f"each message must be 1-{MAX_MESSAGE_CHARS} characters"
        msgs.append({"role": role, "content": content})
    if sum(1 for m in msgs if m["role"] == "user") > MAX_USER_TURNS:
        return None, "This interview is too long. Please generate your SOP or start a new one."
    if sum(len(m["content"]) for m in msgs) > MAX_TRANSCRIPT_CHARS:
        return None, "This interview is too long. Please generate your SOP or start a new one."
    return msgs, None


def _count_chat_call(user: dict) -> bool:
    today = date.today().isoformat()
    calls = user["chat_calls"] if user.get("chat_day") == today else 0
    if calls >= MAX_CHAT_CALLS_PER_DAY:
        return False
    _supabase().table("trial_users").update({"chat_day": today, "chat_calls": calls + 1}).eq("id", user["id"]).execute()
    return True


# ── Routes ───────────────────────────────────────────────────────────────────

@trial_bp.route("/signup", methods=["POST"])
def signup():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip()[:80]
    company = str(body.get("company", "")).strip()[:120]
    email = str(body.get("email", "")).strip().lower()[:200]
    phone_raw = str(body.get("phone", "")).strip()[:40]
    phone_digits = re.sub(r"\D", "", phone_raw)
    if not name or not company:
        return _err("Please enter your name and company.", 400)
    if not 10 <= len(phone_digits) <= 15:
        return _err("Please enter a valid mobile number, including area code.", 400)
    if body.get("sms_consent") is not True:
        return _err("Please agree to receive text messages so we can tell you when your SOPs are ready.", 400)
    phone = ("+" if phone_raw.startswith("+") else "") + phone_digits
    if not EMAIL_RE.match(email):
        return _err("Please enter a valid email address.", 400)
    domain = email.split("@", 1)[1]
    if domain in DISPOSABLE_DOMAINS:
        return _err("Please use your work email address.", 400)

    db = _supabase()
    existing = db.table("trial_users").select("*").eq("email", email).limit(1).execute().data
    if existing:
        user = existing[0]
        sent = user.get("verify_sent_at")
        if sent and _now() - datetime.fromisoformat(sent) < timedelta(seconds=RESEND_COOLDOWN_SECONDS):
            return jsonify(status="sent")
    else:
        if db.table("trial_users").select("id").eq("email", "h:" + _hash(email)).limit(1).execute().data:
            return _err("This email has already used its free trial. Contact us if you'd like to do more.", 409)
        if domain not in FREE_MAIL_DOMAINS:
            same_company = db.table("trial_users").select("id").eq("email_domain", domain).limit(1).execute().data
            if same_company:
                return _err("Someone at your company has already started a free trial. "
                            "Ask them to share it, or contact us for more.", 409)
        month_start = _now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        this_month = db.table("trial_users").select("id", count="exact").gte("created_at", month_start).execute()
        if (this_month.count or 0) >= MONTHLY_SIGNUP_CAP:
            return _err("Free trial spots are full for this month. Please check back next month.", 429)
        user = db.table("trial_users").insert({
            "email": email, "name": name, "company": company, "email_domain": domain,
        }).execute().data[0]

    token = secrets.token_urlsafe(32)
    db.table("trial_users").update({
        "verify_token_hash": _hash(token), "verify_sent_at": _now().isoformat(),
        "phone": phone, "sms_consent_at": _now().isoformat(),
    }).eq("id", user["id"]).execute()

    link = f"{TRIAL_PAGE_URL}?verify={token}"
    inner = (f"<p>Hi {html.escape(user['name'])},</p>"
             f"<p>Click below to start documenting your processes. You can create up to {SOP_LIMIT} SOPs for free.</p>"
             f'<p style="margin:22px 0;"><a href="{html.escape(link)}" style="background:#C1602A;color:#FAF6EF;'
             'padding:12px 26px;border-radius:4px;text-decoration:none;font-weight:bold;">Start my free SOPs</a></p>'
             f"<p style=\"color:#5C5348;font-size:13px;\">This link works for {VERIFY_LINK_HOURS} hours. "
             "If you didn't ask for it, you can ignore this email.</p>")
    if not _send_email(email, "Your free SOPBot trial link", _email_shell("Your free SOPBot trial", inner)):
        return _err("We couldn't send the email right now. Please try again in a few minutes.", 502)
    return jsonify(status="sent")


@trial_bp.route("/verify", methods=["POST"])
def verify():
    token = str((request.get_json(silent=True) or {}).get("token", "")).strip()
    if not token:
        return _err("Missing link token.", 400)
    db = _supabase()
    rows = db.table("trial_users").select("*").eq("verify_token_hash", _hash(token)).limit(1).execute().data
    if not rows:
        return _err("This link has already been used or is invalid. Request a new one below.", 404)
    user = rows[0]
    sent = user.get("verify_sent_at")
    if not sent or _now() - datetime.fromisoformat(sent) > timedelta(hours=VERIFY_LINK_HOURS):
        return _err("This link has expired. Request a new one below.", 410)

    session = secrets.token_urlsafe(32)
    first_time = not user.get("verified_at")
    update = {"session_token_hash": _hash(session), "verify_token_hash": None}
    if first_time:
        update["verified_at"] = _now().isoformat()
    user = db.table("trial_users").update(update).eq("id", user["id"]).execute().data[0]

    if first_time:
        for to in NOTIFY_EMAILS:
            _send_email(to, f"New SOPBot free trial: {user['company']}", _email_shell(
                "New free trial sign-up",
                f"<p><b>{html.escape(user['name'])}</b> from <b>{html.escape(user['company'])}</b> "
                f"({html.escape(user['email'])}, {html.escape(user.get('phone') or 'no phone')}) "
                "just started a free trial.</p>"))
    return jsonify(session=session, profile=_public_profile(user))


@trial_bp.route("/me", methods=["GET"])
def me():
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    return jsonify(profile=_public_profile(user))


@trial_bp.route("/sop/<sop_id>", methods=["GET"])
def get_sop(sop_id: str):
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    rows = (_supabase().table("trial_sops").select("id, process_name, sop, created_at")
            .eq("id", sop_id).eq("trial_user_id", user["id"]).limit(1).execute().data)
    if not rows:
        return _err("SOP not found.", 404)
    return jsonify(sop=rows[0])


@trial_bp.route("/sop/<sop_id>/pdf", methods=["GET"])
def get_sop_pdf(sop_id: str):
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    rows = (_supabase().table("trial_sops").select("sop")
            .eq("id", sop_id).eq("trial_user_id", user["id"]).limit(1).execute().data)
    if not rows:
        return _err("SOP not found.", 404)
    from app.trial.pdf import build_sop_pdf
    pdf = build_sop_pdf(rows[0]["sop"], user["company"], user["name"])
    name = re.sub(r"[^A-Za-z0-9]+", "-", (rows[0]["sop"].get("process") or {}).get("process_name") or "SOP").strip("-")
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="SOP-{name[:60]}.pdf"'})


@trial_bp.route("/chat", methods=["POST"])
def chat():
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    if user["sops_used"] >= SOP_LIMIT:
        return _err(f"You've used all {SOP_LIMIT} free SOPs.", 403)
    msgs, problem = _validated_messages((request.get_json(silent=True) or {}).get("messages", []))
    if problem:
        return _err(problem, 400)
    if msgs and msgs[-1]["role"] != "user":
        return _err("The last message must be from you.", 400)
    if not _count_chat_call(user):
        return _err("You've reached today's limit. Please come back tomorrow.", 429)

    system = INTERVIEW_PROMPT.replace("{name}", user["name"]).replace("{company}", user["company"])
    try:
        resp = _anthropic().messages.create(
            model=MODEL,
            max_tokens=400,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": START_TURN}] + msgs,
        )
    except Exception as e:
        log.error("Trial chat Claude call failed for %s: %s", user["id"], e)
        return jsonify(error="The interviewer is having trouble right now. Please try again in a moment.",
                       reason=_reason(e)), 502

    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    complete = COMPLETE_MARKER in text
    reply = text.replace(COMPLETE_MARKER, "").strip()
    return jsonify(reply=reply, complete=complete)


def _parse_json_object(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(raw[start:end + 1])


@trial_bp.route("/finish", methods=["POST"])
def finish():
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    if user["sops_used"] >= SOP_LIMIT:
        return _err(f"You've used all {SOP_LIMIT} free SOPs.", 403)
    msgs, problem = _validated_messages((request.get_json(silent=True) or {}).get("messages", []))
    if problem:
        return _err(problem, 400)
    if sum(1 for m in msgs if m["role"] == "user") < MIN_USER_TURNS_TO_FINISH:
        return _err("Tell me a bit more about the process first, then generate your SOP.", 422)

    transcript = "\n".join(
        f"{'Interviewer' if m['role'] == 'assistant' else user['name']}: {m['content']}" for m in msgs)
    sop = resp = None
    for attempt in (1, 2):
        try:
            resp = _anthropic().messages.create(
                model=MODEL,
                max_tokens=4096,
                system=EXTRACTION_PROMPT,
                messages=[{"role": "user", "content":
                           f"Company: {user['company']}\nInterviewee: {user['name']}\n\nTRANSCRIPT:\n{transcript}"}],
            )
            sop = _parse_json_object("".join(b.text for b in resp.content if getattr(b, "type", "") == "text"))
            break
        except Exception as e:
            log.error("Trial SOP extraction attempt %s failed for %s: %s", attempt, user["id"], e)
            if attempt == 2:
                return jsonify(error="We couldn't write your SOP just now. Please try again - your credit was not used.",
                               reason=_reason(e)), 502

    process = sop.get("process") or {}
    if not process.get("steps"):
        return _err("There aren't enough steps yet. Describe what you do step by step, then try again.", 422)

    db = _supabase()
    spent = (db.table("trial_users").update({"sops_used": user["sops_used"] + 1, "last_sop_at": _now().isoformat()})
             .eq("id", user["id"]).eq("sops_used", user["sops_used"]).execute().data)
    if not spent:
        return _err("Your SOP count changed in another tab. Please refresh and try again.", 409)

    usage = getattr(resp, "usage", None)
    row = db.table("trial_sops").insert({
        "trial_user_id": user["id"],
        "process_name": str(process.get("process_name") or "Untitled process")[:200],
        "sop": sop,
        "transcript": transcript,
        "input_tokens": getattr(usage, "input_tokens", None),
        "output_tokens": getattr(usage, "output_tokens", None),
    }).execute().data[0]

    title = f"Your SOP: {process.get('process_name') or 'Untitled process'}"
    _send_email(user["email"], title, _email_shell(title, _sop_html(sop)))
    for to in NOTIFY_EMAILS:
        _send_email(to, f"Free trial SOP from {user['company']}: {process.get('process_name')}",
                    _email_shell(f"{user['company']} - {user['name']} ({user['email']}, {user.get('phone') or 'no phone'})",
                                 _sop_html(sop)))

    return jsonify(sop_id=row["id"], sop=sop, sops_used=user["sops_used"] + 1, sop_limit=SOP_LIMIT)


# ── Free WorkflowIQ request ──────────────────────────────────────────────────

@trial_bp.route("/workflowiq-request", methods=["POST"])
def workflowiq_request():
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    if user.get("wiq_requested_at"):
        return jsonify(status="already")
    if user["sops_used"] < WIQ_MIN_SOPS:
        return _err(f"Document at least {WIQ_MIN_SOPS} processes to unlock your free WorkflowIQ report.", 403)

    db = _supabase()
    claimed = (db.table("trial_users").update({"wiq_requested_at": _now().isoformat()})
               .eq("id", user["id"]).is_("wiq_requested_at", "null").execute().data)
    if not claimed:
        return jsonify(status="already")

    sops = (db.table("trial_sops").select("process_name, sop, created_at")
            .eq("trial_user_id", user["id"]).order("created_at").execute().data or [])
    body = "".join(
        f'<h3 style="font-family:Georgia,serif;margin:22px 0 6px;border-top:1px solid #E3D9C6;padding-top:14px;">'
        f'SOP {i}: {html.escape(r["process_name"])}</h3>{_sop_html(r["sop"])}' for i, r in enumerate(sops, 1))
    contact = (f"<p><b>{html.escape(user['name'])}</b>, {html.escape(user['company'])}<br>"
               f"{html.escape(user['email'])} | {html.escape(user.get('phone') or 'no phone')}</p>"
               f"<p>Requested their <b>free WorkflowIQ report</b> on {len(sops)} SOPs. Run it in the WorkflowIQ "
               "tool and email them the PDF.</p>")
    for to in NOTIFY_EMAILS:
        _send_email(to, f"FREE WorkflowIQ request: {user['company']} ({len(sops)} SOPs)",
                    _email_shell("Free WorkflowIQ report requested", contact + body))
    _send_email(user["email"], "We're preparing your free WorkflowIQ report", _email_shell(
        "Your free WorkflowIQ report is on its way",
        f"<p>Hi {html.escape(user['name'])},</p><p>Thanks for requesting your free WorkflowIQ report. We're analysing "
        f"your {len(sops)} SOPs to find what's worth automating first, scored by impact and effort. "
        "We'll email it to you as soon as it's ready.</p>"))
    return jsonify(status="requested")


# ── Reminder emails ──────────────────────────────────────────────────────────

def _stop_sig(user_id: str) -> str:
    return hmac.new(CRON_SECRET.encode(), user_id.encode(), hashlib.sha256).hexdigest()[:32]


@trial_bp.route("/unsubscribe", methods=["POST"])
def unsubscribe():
    body = request.get_json(silent=True) or {}
    uid, sig = str(body.get("uid", "")), str(body.get("sig", ""))
    if not CRON_SECRET or not uid or not hmac.compare_digest(sig, _stop_sig(uid)):
        return _err("This opt-out link isn't valid.", 400)
    _supabase().table("trial_users").update({"reminders_paused": True}).eq("id", uid).execute()
    return jsonify(status="stopped")


def _parse(ts):
    return datetime.fromisoformat(ts) if ts else None


def _due_reminder(user: dict, now: datetime):
    """Return 'sop' or 'wiq' if this person should get a reminder now, else None."""
    if user.get("reminders_paused"):
        return None
    created = _parse(user["created_at"])
    if now - created > REMINDER_WINDOW:
        return None
    last = _parse(user.get("last_reminder_at"))

    def ready(sent: int, anchor) -> bool:
        if sent >= REMINDER_MAX_EACH:
            return False
        if sent == 0:
            return now - anchor >= REMINDER_FIRST_AFTER
        return bool(last) and now - last >= REMINDER_SECOND_AFTER

    if user["sops_used"] == 0:
        return "sop" if ready(user.get("sop_reminders_sent") or 0, _parse(user.get("verified_at")) or created) else None
    if user.get("wiq_requested_at"):
        return None
    anchor = _parse(user.get("last_sop_at")) or created
    return "wiq" if ready(user.get("wiq_reminders_sent") or 0, anchor) else None


def _reminder_email(kind: str, user: dict, link: str, stop_link: str, nth: int):
    name = html.escape(user["name"])
    button = (f'<p style="margin:22px 0;"><a href="{html.escape(link)}" style="background:#C1602A;color:#FAF6EF;'
              'padding:12px 26px;border-radius:4px;text-decoration:none;font-weight:bold;">%s</a></p>')
    footer = (f'<p style="color:#9B9184;font-size:12px;margin-top:22px;">Don\'t want reminders? '
              f'<a href="{html.escape(stop_link)}" style="color:#9B9184;">Stop them here</a>.</p>')
    used = user["sops_used"]
    if kind == "sop":
        started = bool(user.get("verified_at"))
        subject = ("Your free SOP is waiting" if nth == 0 else "Last reminder: your free SOP") + f", {user['name']}"
        intro = ("You started your free SOPBot trial for %s but haven't created an SOP yet." if started else
                 "You signed up for a free SOPBot trial for %s - you're one click from your first SOP.") % html.escape(user["company"])
        inner = (f"<p>Hi {name},</p><p>{intro}</p>"
                 "<p>It takes about 10-15 minutes. Talk or type through how you do one process, and SOPBot turns it into "
                 f"a clear, step-by-step document your team can follow. You have {SOP_LIMIT} free SOPs.</p>"
                 + button % ("Continue my free SOP") + footer)
        return subject, _email_shell("Finish your free SOP", inner)
    if used >= WIQ_MIN_SOPS:
        subject = "Your free WorkflowIQ report is ready to request" if nth == 0 else "Don't forget your free WorkflowIQ report"
        inner = (f"<p>Hi {name},</p><p>You've documented {used} processes - enough to unlock your <b>free WorkflowIQ "
                 "report</b>.</p><p>WorkflowIQ reads your SOPs and shows you exactly what to automate first, scored by "
                 "impact and effort, with the hours it could save each week.</p>"
                 "<p>Open your workspace and click <b>Request my free WorkflowIQ report</b>.</p>"
                 + button % "Request my free report" + footer)
    else:
        need = WIQ_MIN_SOPS - used
        subject = "One more SOP unlocks your free WorkflowIQ report" if nth == 0 else "Unlock your free WorkflowIQ report"
        inner = (f"<p>Hi {name},</p><p>Great start - you've documented {used} process. Document <b>{need} more</b> "
                 "and you unlock a <b>free WorkflowIQ report</b>: a scored list of what to automate first, with the "
                 "hours it could save each week.</p>" + button % "Document another process" + footer)
    return subject, _email_shell("Your free WorkflowIQ report", inner)


@trial_bp.route("/cron/reminders", methods=["GET"])
def cron_reminders():
    auth = request.headers.get("Authorization", "")
    if not CRON_SECRET or not hmac.compare_digest(auth, f"Bearer {CRON_SECRET}"):
        return _err("Not authorised.", 401)
    dry = request.args.get("dry") == "1"
    db = _supabase()
    now = _now()
    users = (db.table("trial_users").select("*").eq("reminders_paused", False)
             .gte("created_at", (now - REMINDER_WINDOW).isoformat()).execute().data or [])
    sent, plan = 0, []
    for user in users:
        kind = _due_reminder(user, now)
        if not kind:
            continue
        nth = (user.get("sop_reminders_sent") if kind == "sop" else user.get("wiq_reminders_sent")) or 0
        plan.append({"email": user["email"], "kind": kind, "nth": nth})
        if dry or sent >= REMINDER_MAX_PER_RUN:
            continue
        token = secrets.token_urlsafe(32)
        link = f"{TRIAL_PAGE_URL}?verify={token}"
        stop_link = f"{TRIAL_PAGE_URL}?stop={user['id']}.{_stop_sig(user['id'])}"
        subject, body = _reminder_email(kind, user, link, stop_link, nth)
        if not _send_email(user["email"], subject, body):
            continue
        counter = "sop_reminders_sent" if kind == "sop" else "wiq_reminders_sent"
        db.table("trial_users").update({
            counter: nth + 1, "last_reminder_at": now.isoformat(),
            "verify_token_hash": _hash(token), "verify_sent_at": now.isoformat(),
        }).eq("id", user["id"]).execute()
        sent += 1
    return jsonify(checked=len(users), due=len(plan), sent=sent, dry_run=dry, plan=plan if dry else None)


# ── Your data: instant download and delete ───────────────────────────────────

@trial_bp.route("/export", methods=["GET"])
def export_data():
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    sops = (_supabase().table("trial_sops").select("process_name, sop, transcript, created_at")
            .eq("trial_user_id", user["id"]).order("created_at").execute().data or [])
    data = {"name": user["name"], "company": user["company"], "email": user["email"], "phone": user.get("phone"),
            "signed_up": user["created_at"], "sops_created": user["sops_used"], "sops": sops}
    return Response(json.dumps(data, indent=2), mimetype="application/json",
                    headers={"Content-Disposition": 'attachment; filename="my-sopbot-data.json"'})


@trial_bp.route("/delete", methods=["POST"])
def delete_data():
    """Erase everything personal. Only a one-way fingerprint of the email, the company email domain and the
    SOP count are kept, so deleting and re-registering can't be used to get more free SOPs."""
    user = _current_user()
    if not user:
        return _err("Please sign in again.", 401)
    if (request.get_json(silent=True) or {}).get("confirm") is not True:
        return _err("Please confirm you want to delete your data.", 400)
    db = _supabase()
    email, name = user["email"], user["name"]
    db.table("trial_sops").delete().eq("trial_user_id", user["id"]).execute()
    db.table("trial_users").update({
        "email": "h:" + _hash(email), "name": "", "company": "", "phone": "", "sms_consent_at": None,
        "session_token_hash": None, "verify_token_hash": None, "verify_sent_at": None,
        "reminders_paused": True, "last_sop_at": None, "wiq_requested_at": None,
    }).eq("id", user["id"]).execute()
    _send_email(email, "Your SOPBot data has been deleted", _email_shell(
        "Your data has been deleted",
        f"<p>Hi {html.escape(name)},</p><p>As you asked, we've permanently deleted your name, company, phone number, "
        "interviews and SOPs from the SOPBot free trial. We keep only a one-way fingerprint of your email address so "
        "the free trial can't be repeated.</p><p>Thanks for trying SOPBot.</p>"))
    return jsonify(status="deleted")
