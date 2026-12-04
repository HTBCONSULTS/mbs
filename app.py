import hmac
import html
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
import requests
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

logging.basicConfig(level=logging.DEBUG, format="%(asctime)s [%(levelname)s] %(message)s")

app = Flask(__name__)

# Allow the cPanel-hosted frontend (a different origin) to call this API.
# Set FRONTEND_ORIGIN to your cPanel site's URL(s), comma-separated, e.g.
#   FRONTEND_ORIGIN=https://mindsetbeforeskillset.com,https://www.mindsetbeforeskillset.com
# Falls back to "*" (any origin) if not set, so it works out of the box.
_frontend_origins = os.environ.get("FRONTEND_ORIGIN", "*")
_origins = [o.strip() for o in _frontend_origins.split(",")] if _frontend_origins != "*" else "*"
CORS(app, resources={r"/api/*": {"origins": _origins}})

app.logger.info("=== STARTUP: CORS allowed origins = %r ===", _origins)

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is not set")
app.logger.info("=== STARTUP: DATABASE_URL is set ===")


@contextmanager
def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


NOTIFY_EMAIL = "subscribe@mindsetbeforeskillset.com"
SITE_URL = os.environ.get("SITE_URL", "https://www.mindsetbeforeskillset.com").rstrip("/")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

EMAILJS_SERVICE_ID = os.environ.get("EMAILJS_SERVICE_ID")
EMAILJS_TEMPLATE_ID = os.environ.get("EMAILJS_TEMPLATE_ID")
EMAILJS_PUBLIC_KEY = os.environ.get("EMAILJS_PUBLIC_KEY")
EMAILJS_PRIVATE_KEY = os.environ.get("EMAILJS_PRIVATE_KEY")
EMAILJS_API_URL = "https://api.emailjs.com/api/v1.0/email/send"


def emailjs_configured():
    return all([EMAILJS_SERVICE_ID, EMAILJS_TEMPLATE_ID, EMAILJS_PUBLIC_KEY, EMAILJS_PRIVATE_KEY])


def send_emailjs(to_email, subject, message):
    payload = {
        "service_id": EMAILJS_SERVICE_ID,
        "template_id": EMAILJS_TEMPLATE_ID,
        "user_id": EMAILJS_PUBLIC_KEY,
        "accessToken": EMAILJS_PRIVATE_KEY,
        "template_params": {
            "to_email": to_email,
            "subject": subject,
            "message": message,
        },
    }
    response = requests.post(EMAILJS_API_URL, json=payload, timeout=15)
    if not response.ok:
        raise RuntimeError(f"{response.status_code} {response.text}")
    return response


def init_db():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS waitlist (
                    id SERIAL PRIMARY KEY,
                    name TEXT,
                    email TEXT NOT NULL UNIQUE,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            # Consent record and per-subscriber unsubscribe token; existing rows get a token on first start.
            cur.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS consent_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS unsubscribed_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE waitlist ADD COLUMN IF NOT EXISTS unsub_token TEXT")
            cur.execute(
                "UPDATE waitlist SET unsub_token = md5(random()::text || clock_timestamp()::text || id::text) "
                "WHERE unsub_token IS NULL"
            )
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS waitlist_unsub_token_idx ON waitlist (unsub_token)")
    app.logger.info("=== STARTUP: DB table ready ===")


init_db()


@app.before_request
def log_request():
    app.logger.info(
        "REQUEST  %s %s | Origin: %r | Content-Type: %r",
        request.method,
        request.path,
        request.headers.get("Origin", "—"),
        request.headers.get("Content-Type", "—"),
    )


@app.after_request
def log_and_add_headers(response):
    app.logger.info(
        "RESPONSE %s %s → %s | Access-Control-Allow-Origin: %r",
        request.method,
        request.path,
        response.status_code,
        response.headers.get("Access-Control-Allow-Origin", "NOT SET"),
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.errorhandler(Exception)
def handle_exception(e):
    app.logger.exception("Unhandled exception on %s %s", request.method, request.path)
    return jsonify({"success": False, "message": "Internal server error"}), 500


@app.route("/api/subscribe", methods=["POST"])
def subscribe():
    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()

    app.logger.info("subscribe: name=%r email=%r", name, email)

    if not email or not EMAIL_RE.match(email):
        app.logger.warning("subscribe: invalid email %r", email)
        return jsonify({"success": False, "message": "Please enter a valid email address."}), 400
    if data.get("consent") not in (True, "true", "on", "1"):
        return jsonify({"success": False, "message": "Please tick the box to agree to receive emails from us."}), 400

    created_at = datetime.now(timezone.utc).isoformat()

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO waitlist (name, email, created_at, consent_at, unsub_token)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (email) DO UPDATE
                      SET consent_at = EXCLUDED.consent_at, unsubscribed_at = NULL
                    RETURNING (xmax = 0) AS inserted, unsub_token
                    """,
                    (name, email, created_at, created_at, secrets.token_urlsafe(24)),
                )
                inserted, unsub_token = cur.fetchone()
        if not inserted:
            app.logger.info("subscribe: existing email %r (re)confirmed", email)
            return jsonify({"success": True, "message": "You're on the waitlist!"}), 200
        app.logger.info("subscribe: inserted %r OK", email)
    except Exception as exc:
        app.logger.exception("subscribe: DB error for %r: %s", email, exc)
        return jsonify({"success": False, "message": "Database error, please try again."}), 500

    notify_sent = False
    welcome_sent = False

    if emailjs_configured():
        try:
            send_emailjs(
                to_email=NOTIFY_EMAIL,
                subject="New Waitlist Signup",
                message=(
                    f"New signup for the waitlist:\n\n"
                    f"Name: {name or 'N/A'}\n"
                    f"Email: {email}\n"
                    f"Submitted: {created_at}\n\n"
                    f"{name or 'This person'} has subscribed to the waitlist."
                ),
            )
            notify_sent = True
        except Exception as exc:
            app.logger.error("Failed to send EmailJS notification to %s: %s", NOTIFY_EMAIL, exc)

        try:
            greeting_name = name.split(" ")[0] if name else "there"
            send_emailjs(
                to_email=email,
                subject="Welcome to the Mindset Before Skillset® Waitlist",
                message=(
                    f"Hi {greeting_name},\n\n"
                    f"Thank you for joining the Mindset Before Skillset® waitlist.\n\n"
                    f"We’re delighted to have you with us.\n\n"
                    f"As a waitlist member, you’ll be among the first to receive updates on the book’s release, "
                    f"exclusive insights, behind the scenes content, and early access opportunities before the official launch.\n\n"
                    f"This is more than a book. It’s the beginning of a community committed to developing the mindset "
                    f"that comes before lasting success.\n\n"
                    f"Thank you for being part of the journey. We look forward to sharing more with you soon.\n\n"
                    f"Warm regards,\n\n"
                    f"Oluwasegun Ajibola\n"
                    f"Author & Founder, Mindset Before Skillset®\n"
                    f"Founder & Managing Director, HTB Consult\n"
                    f"www.mindsetbeforeskillset.com"
                    f"{unsubscribe_footer(unsub_token)}"
                ),
            )
            welcome_sent = True
        except Exception as exc:
            app.logger.error("Failed to send EmailJS welcome email to %s: %s", email, exc)
    else:
        app.logger.warning("EmailJS is not fully configured; skipping emails")

    return jsonify(
        {
            "success": True,
            "message": "Thank you for joining the waitlist! Check your inbox for a welcome email.",
            "notify_sent": notify_sent,
            "welcome_sent": welcome_sent,
        }
    )


def unsubscribe_footer(token):
    return (
        "\n\n—\nYou are receiving this because you joined the Mindset Before Skillset® waitlist.\n"
        f"Unsubscribe: {SITE_URL}/unsubscribe?token={token}"
    )


def simple_page(title, body_html, status=200):
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><meta name="robots" content="noindex">
<title>{title} — Mindset Before Skillset®</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#08131D;color:#F0E8D6;
font-family:system-ui,-apple-system,'Segoe UI',sans-serif;text-align:center;padding:2rem;box-sizing:border-box}}
main{{max-width:520px}}h1{{font-family:Georgia,serif;font-weight:400;color:#C8A65A}}p{{line-height:1.7;opacity:.85}}
a{{color:#C8A65A}}button{{padding:.85rem 1.5rem;border-radius:8px;border:0;background:#C8A65A;color:#08131D;
font:inherit;font-weight:600;cursor:pointer}}</style></head><body><main><h1>{title}</h1>{body_html}
<p><a href="{SITE_URL}/">Back to Mindset Before Skillset®</a></p></main></body></html>"""
    return page, status, {"Content-Type": "text/html; charset=utf-8"}


# GET only shows a button: mail scanners that open links must not unsubscribe people by themselves.
@app.route("/api/unsubscribe", methods=["GET", "POST"])
def unsubscribe():
    token = (request.values.get("token") or "").strip()
    if not token or len(token) > 100:
        return simple_page("Link not valid", "<p>This unsubscribe link is incomplete. Please use the link in your email.</p>", 400)
    if request.method == "GET":
        safe = html.escape(token, quote=True)
        return simple_page(
            "Unsubscribe",
            "<p>Stop receiving emails about the Mindset Before Skillset® book launch?</p>"
            f'<form method="post" action="{SITE_URL}/unsubscribe"><input type="hidden" name="token" value="{safe}">'
            '<button type="submit">Unsubscribe me</button></form>',
        )
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE waitlist SET unsubscribed_at = COALESCE(unsubscribed_at, NOW()) WHERE unsub_token = %s",
                (token,),
            )
            found = cur.rowcount
    if not found:
        return simple_page("Link not valid", "<p>We could not find this subscription. You may already have been removed.</p>", 404)
    return simple_page("You're unsubscribed", "<p>You will no longer receive emails from us. You can rejoin the waitlist on the website at any time.</p>")


def require_admin():
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(ADMIN_TOKEN) and hmac.compare_digest(supplied.encode(), ADMIN_TOKEN.encode())


@app.route("/api/admin/stats", methods=["GET"])
def admin_stats():
    if not require_admin():
        return jsonify({"success": False, "message": "Wrong admin key."}), 401
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FILTER (WHERE unsubscribed_at IS NULL), COUNT(*) FILTER (WHERE unsubscribed_at IS NOT NULL) FROM waitlist")
            active, unsubscribed = cur.fetchone()
    return jsonify({"active": active, "unsubscribed": unsubscribed})


def personalise(message, name):
    return message.replace("{name}", (name or "").split(" ")[0] or "there")


_broadcast_lock = threading.Lock()


def run_broadcast(subject, message, recipients):
    sent = failed = 0
    try:
        for email, name, token in recipients:
            try:
                send_emailjs(email, subject, personalise(message, name) + unsubscribe_footer(token))
                sent += 1
            except Exception as exc:
                failed += 1
                app.logger.error("broadcast: failed for %s: %s", email, exc)
            time.sleep(1.1)  # EmailJS allows about one request per second
    finally:
        _broadcast_lock.release()
        app.logger.info("broadcast %r finished: %d sent, %d failed", subject, sent, failed)


@app.route("/api/admin/broadcast", methods=["POST"])
def admin_broadcast():
    if not require_admin():
        return jsonify({"success": False, "message": "Wrong admin key."}), 401
    if not emailjs_configured():
        return jsonify({"success": False, "message": "Email sending is not configured on the server."}), 503
    data = request.get_json(silent=True) or {}
    subject = (data.get("subject") or "").strip()[:200]
    message = (data.get("message") or "").strip()
    if not subject or not message:
        return jsonify({"success": False, "message": "Subject and message are required."}), 400

    test_email = (data.get("test_email") or "").strip().lower()
    if test_email:
        if not EMAIL_RE.match(test_email):
            return jsonify({"success": False, "message": "The test address is not valid."}), 400
        send_emailjs(test_email, "[TEST] " + subject, personalise(message, "Test Reader") + unsubscribe_footer("test-preview"))
        return jsonify({"success": True, "queued": 1})

    # shortcut: the lock is per gunicorn worker and sends run in a thread; move to a job queue if the list grows past a few thousand.
    if not _broadcast_lock.acquire(blocking=False):
        return jsonify({"success": False, "message": "A send is already in progress. Try again when it finishes."}), 409
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT email, name, unsub_token FROM waitlist WHERE unsubscribed_at IS NULL ORDER BY id")
                recipients = cur.fetchall()
    except Exception:
        _broadcast_lock.release()
        raise
    threading.Thread(target=run_broadcast, args=(subject, message, recipients), daemon=True).start()
    app.logger.info("broadcast %r queued for %d recipients", subject, len(recipients))
    return jsonify({"success": True, "queued": len(recipients)})


@app.route("/api/waitlist/count", methods=["GET"])
def waitlist_count():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM waitlist")
            count = cur.fetchone()[0]
    return jsonify({"count": count})


@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
