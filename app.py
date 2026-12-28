
import io
import os
import time
from functools import wraps
from xml.sax.saxutils import escape

import httpx
import jwt
from dotenv import load_dotenv

from flask import (
    Flask, abort, flash, g, redirect, render_template,
    request, send_file, session, url_for
)

from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError

from postgrest.exceptions import APIError
from storage3.exceptions import StorageApiError
from supabase_auth.errors import AuthError

from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate

import ai
from services.supabase_service import client


# --------------------------------------------------
# APPLICATION CONFIGURATION
# --------------------------------------------------

load_dotenv()

app = Flask(__name__)

secret_key = os.getenv("SECRET_KEY")

if not secret_key and os.getenv("VERCEL"):
    raise RuntimeError(
        "SECRET_KEY is missing. Configure it in Vercel Environment Variables."
    )

app.config.update(
    SECRET_KEY=secret_key or os.urandom(32),
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=(
        os.getenv("VERCEL") == "1"
        or os.getenv("HTTPS") == "1"
    ),
    MAX_CONTENT_LENGTH=4 * 1024 * 1024
)

csrf = CSRFProtect(app)

if os.getenv("VERCEL"):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_proto=1,
        x_host=1
    )


# --------------------------------------------------
# APPLICATION SETTINGS
# --------------------------------------------------

STYLES = [
    "detailed notes",
    "short notes",
    "beginner-friendly notes",
    "5-mark answers",
    "7-mark answers",
    "10-mark answers"
]

TYPES = {
    b"%PDF": ("application/pdf", "pdf"),
    b"\x89PNG": ("image/png", "png"),
    b"\xff\xd8\xff": ("image/jpeg", "jpg")
}

app.jinja_env.globals["STYLES"] = STYLES


# --------------------------------------------------
# CSRF ERROR HANDLING
# --------------------------------------------------

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    app.logger.warning("CSRF validation failed: %s", e.description)

    return (
        "Bad Request: CSRF token is missing or invalid. "
        "Refresh the page and try again.",
        400
    )


# --------------------------------------------------
# CONFIGURATION CHECK
# --------------------------------------------------

@app.before_request
def check_config():
    if os.getenv("VERCEL") and not os.getenv("SECRET_KEY"):
        return "SECRET_KEY is missing in Vercel settings.", 500


# --------------------------------------------------
# HELPER FUNCTIONS
# --------------------------------------------------

def file_type(data):
    return next(
        (value for signature, value in TYPES.items()
         if data.startswith(signature)),
        None
    )


def keep(auth_session):
    if not auth_session:
        raise RuntimeError("Authentication session is missing.")

    session["at"] = auth_session.access_token
    session["rt"] = auth_session.refresh_token


def topic_for(tid):
    rows = (
        g.db.table("topics")
        .select("*")
        .eq("id", tid)
        .execute()
        .data
    )

    if not rows:
        abort(404)

    return rows[0]


# --------------------------------------------------
# USER SESSION MANAGEMENT
# --------------------------------------------------

@app.before_request
def load_user():

    g.user = None
    g.db = None

    if "at" not in session:
        return

    if request.endpoint == "static":
        return

    try:
        claims = jwt.decode(
            session["at"],
            options={"verify_signature": False}
        )

        if claims.get("exp", 0) < time.time() + 60:
            refresh_token = session.get("rt")

            if not refresh_token:
                session.clear()
                return

            refreshed = client().auth.refresh_session(refresh_token)

            if not refreshed.session:
                session.clear()
                return

            keep(refreshed.session)

            claims = jwt.decode(
                session["at"],
                options={"verify_signature": False}
            )

        user_id = claims.get("sub")

        if not user_id:
            session.clear()
            return

        g.db = client(session["at"])

        rows = (
            g.db.table("users")
            .select("*")
            .eq("id", user_id)
            .execute()
            .data
        )

        g.user = rows[0] if rows else None

        if not g.user:
            session.clear()

    except (
        AuthError,
        APIError,
        jwt.PyJWTError,
        KeyError,
        TypeError,
        httpx.HTTPError
    ) as e:

        app.logger.warning("User session error: %r", e)
        session.clear()


# --------------------------------------------------
# APPLICATION ERROR HANDLING
# --------------------------------------------------

@app.errorhandler(APIError)
@app.errorhandler(AuthError)
@app.errorhandler(StorageApiError)
@app.errorhandler(httpx.HTTPError)
@app.errorhandler(RuntimeError)
def failed(e):

    app.logger.exception("Application service error")

    return (
        render_template(
            "error.html",
            message=getattr(e, "message", str(e))
        ),
        502
    )


# --------------------------------------------------
# ROLE-BASED ACCESS
# --------------------------------------------------

def need(role=None):

    def wrap(f):

        @wraps(f)
        def inner(*args, **kwargs):

            if not g.user:
                return redirect(url_for("login"))

            if role and g.user.get("role") != role:
                abort(403)

            return f(*args, **kwargs)

        return inner

    return wrap


# --------------------------------------------------
# PDF GENERATION
# --------------------------------------------------

def make_pdf(topic):

    buffer = io.BytesIO()
    styles = getSampleStyleSheet()

    story = [
        Paragraph(
            escape(f"{topic['subject']}: {topic['name']}"),
            styles["Title"]
        )
    ]

    for line in (topic.get("notes") or "").splitlines():

        if line.strip():

            style = (
                "Heading2"
                if line.startswith("#")
                else "BodyText"
            )

            story.append(
                Paragraph(
                    escape(line.lstrip("# ")),
                    styles[style]
                )
            )

    def add_page_number(canvas, document):
        canvas.drawRightString(
            550,
            25,
            f"Page {document.page}"
        )

    SimpleDocTemplate(buffer).build(
        story,
        onFirstPage=add_page_number,
        onLaterPages=add_page_number
    )

    return buffer.getvalue()


def save_notes(tid, **changes):

    g.db.table("topics").update(changes).eq(
        "id", tid
    ).execute()

    topic = topic_for(tid)

    g.db.storage.from_("generated-pdfs").upload(
        f"{tid}.pdf",
        make_pdf(topic),
        {
            "content-type": "application/pdf",
            "upsert": "true"
        }
    )


# --------------------------------------------------
# LOGIN AND REGISTRATION
# --------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        form = request.form

        email = form.get("email", "").strip().lower()
        password = form.get("password", "")

        if not email or not password:
            flash("Please enter your email and password.")
            return redirect(url_for("login"))

        try:

            auth = client().auth

            credentials = {
                "email": email,
                "password": password
            }

            if "reset" in form:

                auth.reset_password_for_email(
                    email,
                    {
                        "redirect_to": url_for(
                            "reset",
                            _external=True
                        )
                    }
                )

                flash(
                    "If that account exists, a reset link has been sent."
                )

                return redirect(url_for("login"))

            if "name" in form:

                result = auth.sign_up({
                    **credentials,
                    "options": {
                        "data": {
                            "name": form["name"]
                        }
                    }
                })

            else:

                result = auth.sign_in_with_password(credentials)

        except AuthError as e:

            app.logger.warning("Login failed: %r", e)
            flash(getattr(e, "message", "Login failed. Please try again."))

            return redirect(url_for("login"))

        session.clear()

        if not result.session:

            flash(
                "Check your email to confirm your account, then log in."
            )

            return redirect(url_for("login"))

        keep(result.session)

        return redirect(url_for("home"))

    return render_template("login.html")


# --------------------------------------------------
# PASSWORD RESET
# --------------------------------------------------

@app.route("/reset", methods=["GET", "POST"])
def reset():

    if request.method == "POST":

        try:

            auth = client().auth

            auth.set_session(
                request.form["at"],
                request.form["rt"]
            )

            auth.update_user({
                "password": request.form["password"]
            })

            session.clear()

            flash("Password changed. Log in with your new password.")

            return redirect(url_for("login"))

        except (AuthError, KeyError, ValueError) as e:

            app.logger.warning("Password reset failed: %r", e)

            flash("Password reset failed. Please try again.")

            return redirect(url_for("login"))

    return render_template("reset.html")


# --------------------------------------------------
# LOGOUT
# --------------------------------------------------

@app.post("/logout")
def logout():

    session.clear()

    return redirect(url_for("login"))


# --------------------------------------------------
# HOME DASHBOARD
# --------------------------------------------------

@app.route("/", methods=["GET", "POST"])
@need()
def home():

    if request.method == "POST":

        if g.user.get("role") != "faculty":
            abort(403)

        g.db.table("topics").insert({
            key: request.form[key]
            for key in ("subject", "name", "subtopics")
        }).execute()

        return redirect(url_for("home"))

    topics = (
        g.db.table("topics")
        .select("*")
        .order("id")
        .execute()
        .data
    )

    attempts = (
        g.db.table("attempts")
        .select("*")
        .neq("status", "open")
        .order("id")
        .execute()
        .data
    )

    return render_template(
        "home.html",
        topics=topics,
        attempts=attempts
    )


# --------------------------------------------------
# TOPIC DETAILS
# --------------------------------------------------

@app.route("/topic/<int:tid>")
@need()
def topic(tid):

    questions = (
        g.db.table("questions")
        .select("*")
        .eq("topic_id", tid)
        .execute()
        .data
    )

    return render_template(
        "topic.html",
        t=topic_for(tid),
        qs=questions
    )


# --------------------------------------------------
# FACULTY TOPIC MANAGEMENT
# --------------------------------------------------

@app.post("/topic/<int:tid>/<action>")
@need("faculty")
def manage(tid, action):

    topic_data = topic_for(tid)

    try:

        if action == "notes":

            style_index = int(request.form.get("style", 0))

            if not 0 <= style_index < len(STYLES):
                abort(400)

            notes = ai.notes(
                topic_data["subject"],
                topic_data["name"],
                topic_data["subtopics"],
                STYLES[style_index]
            )

            save_notes(
                tid,
                notes=notes,
                approved=False
            )

        elif action == "save":

            save_notes(
                tid,
                notes=request.form["notes"],
                approved="approve" in request.form
            )

        elif action == "questions":

            old_questions = [
                q["text"]
                for q in (
                    g.db.table("questions")
                    .select("text")
                    .eq("topic_id", tid)
                    .execute()
                    .data
                )
            ]

            new_questions = ai.questions(
                topic_data["subject"],
                topic_data["name"],
                topic_data["subtopics"],
                old_questions
            )

            rows = [
                {
                    "topic_id": tid,
                    **{
                        key: question.get(key)
                        for key in (
                            "text",
                            "kind",
                            "marks",
                            "options",
                            "answer"
                        )
                    }
                }
                for question in new_questions
            ]

            if rows:
                g.db.table("questions").insert(rows).execute()

            flash(f"Added {len(rows)} new questions.")

        else:
            abort(404)

    except (ValueError, KeyError, TypeError, AttributeError) as e:

        app.logger.exception("Topic management error")

        flash("The AI reply could not be used. Try again.")

    except Exception as e:

        if not type(e).__module__.startswith("anthropic"):
            raise

        app.logger.exception("AI service error")

        flash("AI service failed. Check the API key and try again.")

    return redirect(url_for("topic", tid=tid))


# --------------------------------------------------
# DOWNLOAD GENERATED PDF
# --------------------------------------------------

@app.route("/topic/<int:tid>/pdf")
@need()
def pdf(tid):

    topic_for(tid)

    link = (
        g.db.storage
        .from_("generated-pdfs")
        .create_signed_url(
            f"{tid}.pdf",
            60,
            {"download": True}
        )
    )

    return redirect(
        link.get("signedURL") or link.get("signedUrl")
    )


# --------------------------------------------------
# START EXAM
# --------------------------------------------------

@app.post("/topic/<int:tid>/test")
@need("student")
def start(tid):

    aid = (
        g.db.rpc(
            "start_test",
            {"tid": tid}
        )
        .execute()
        .data
    )

    if not aid:

        flash(
            "No unseen questions left. Ask your faculty to generate more."
        )

        return redirect(url_for("topic", tid=tid))

    return redirect(url_for("attempt", aid=aid))


# --------------------------------------------------
# EXAM ATTEMPT
# --------------------------------------------------

@app.route("/attempt/<int:aid>", methods=["GET", "POST"])
@need()
def attempt(aid):

    attempt_data = (
        g.db.rpc(
            "view_attempt",
            {"aid": aid}
        )
        .execute()
        .data
    )

    if not attempt_data:
        abort(404)

    questions = attempt_data["qs"]

    if request.method == "POST":

        form = request.form

        if (
            attempt_data["status"] == "open"
            and attempt_data["mine"]
        ):

            answers = {
                str(question["id"]):
                form.get(f"q{question['id']}", "")
                for question in questions
            }

            g.db.rpc(
                "submit_test",
                {
                    "aid": aid,
                    "answers": answers
                }
            ).execute()

            return redirect(url_for("attempt", aid=aid))

        if (
            not attempt_data["owner"]
            or attempt_data["status"] == "open"
        ):
            abort(403)

        try:

            results = [
                dict(
                    result,
                    marks=max(
                        0,
                        min(
                            float(form[f"m{i}"]),
                            questions[i]["marks"]
                        )
                    ),
                    feedback=form[f"f{i}"]
                )
                for i, result in enumerate(attempt_data["results"])
            ]

        except (ValueError, KeyError, IndexError):
            abort(400)

        if "suggest" in form:

            try:

                for question, result in zip(questions, results):

                    if (
                        question["kind"] == "written"
                        and result["answer"].strip()
                    ):

                        result["marks"], result["feedback"] = ai.mark(
                            question["text"],
                            question["answer"],
                            result["answer"],
                            question["marks"]
                        )

            except Exception:

                app.logger.exception("AI marking failed")

                flash("AI marking failed. Enter the marks yourself.")

            attempt_data["results"] = results

            return render_template(
                "attempt.html",
                a=attempt_data,
                qs=questions,
                owner=True
            )

        g.db.rpc(
            "release",
            {
                "aid": aid,
                "new_results": results
            }
        ).execute()

        return redirect(url_for("home"))

    return render_template(
        "attempt.html",
        a=attempt_data,
        qs=questions,
        owner=attempt_data["owner"],
        left=attempt_data["left"]
    )


# --------------------------------------------------
# AUDIO LEARNING
# --------------------------------------------------

@app.route("/topic/<int:tid>/audio")
@need()
def audio(tid):

    from gtts import gTTS, gTTSError

    topic_data = topic_for(tid)

    notes = topic_data.get("notes") or ""

    if not notes.strip():
        abort(404)

    buffer = io.BytesIO()

    try:

        gTTS(
            notes.replace("#", ""),
            lang="en"
        ).write_to_fp(buffer)

    except gTTSError as e:

        raise RuntimeError(f"Audio service failed: {e}")

    buffer.seek(0)

    return send_file(
        buffer,
        mimetype="audio/mpeg",
        as_attachment=True,
        download_name=f"topic-{tid}.mp3"
    )


# --------------------------------------------------
# ANSWER SCRIPT UPLOAD
# --------------------------------------------------

@app.post("/attempt/<int:aid>/script")
@need("student")
def upload_script(aid):

    attempt_data = (
        g.db.rpc(
            "view_attempt",
            {"aid": aid}
        )
        .execute()
        .data
    )

    if (
        not attempt_data["mine"]
        or attempt_data["status"] != "open"
    ):
        abort(403)

    uploaded_file = request.files.get("script")

    data = uploaded_file.read() if uploaded_file else b""

    kind = file_type(data)

    if not kind:

        flash("Upload a PDF, PNG or JPG file up to 4 MB.")

        return redirect(url_for("attempt", aid=aid))

    g.db.storage.from_("answer-scripts").upload(
        f"{aid}/script.{kind[1]}",
        data,
        {
            "content-type": kind[0],
            "upsert": "true"
        }
    )

    found = {}

    try:

        found = ai.read_script(
            data,
            kind[0],
            attempt_data["qs"]
        )

        flash(
            "Check the text read from your script, "
            "correct reading errors, then submit."
        )

    except Exception:

        app.logger.exception("Answer script reading failed")

        flash(
            "The script was saved but could not be read. "
            "Type your answers."
        )

    return render_template(
        "attempt.html",
        a=attempt_data,
        qs=attempt_data["qs"],
        left=attempt_data["left"],
        found=found
    )


# --------------------------------------------------
# DOWNLOAD ANSWER SCRIPT
# --------------------------------------------------

@app.route("/attempt/<int:aid>/script")
@need()
def get_script(aid):

    bucket = g.db.storage.from_("answer-scripts")

    files = bucket.list(str(aid))

    if not files:

        flash("No script was uploaded.")

        return redirect(url_for("attempt", aid=aid))

    newest = max(
        files,
        key=lambda item: item.get("updated_at") or ""
    )

    link = bucket.create_signed_url(
        f"{aid}/{newest['name']}",
        60,
        {"download": True}
    )

    return redirect(
        link.get("signedURL") or link.get("signedUrl")
    )


# --------------------------------------------------
# USER PROFILE
# --------------------------------------------------

@app.route("/profile", methods=["GET", "POST"])
@need()
def profile():

    if request.method == "POST":

        g.db.rpc(
            "rename_me",
            {
                "new_name": request.form["name"]
            }
        ).execute()

        if request.form.get("password"):

            auth = client().auth

            auth.set_session(
                session["at"],
                session["rt"]
            )

            auth.update_user({
                "password": request.form["password"]
            })

        flash("Profile saved.")

        return redirect(url_for("profile"))

    return render_template("profile.html")


# --------------------------------------------------
# PERFORMANCE REPORT
# --------------------------------------------------

@app.route("/report")
@need()
def report():

    rows = (
        g.db.rpc("report")
        .execute()
        .data
    )

    return render_template(
        "report.html",
        rows=rows
    )


# --------------------------------------------------
# ADMIN DASHBOARD
# --------------------------------------------------

@app.route("/admin", methods=["GET", "POST"])
@need("admin")
def admin():

    if request.method == "POST":

        g.db.rpc(
            "set_role",
            {
                "uid": request.form["uid"],
                "new_role": request.form["role"]
            }
        ).execute()

        flash("Role updated.")

        return redirect(url_for("admin"))

    users = (
        g.db.table("users")
        .select("*")
        .order("created_at")
        .execute()
        .data
    )

    return render_template(
        "admin.html",
        users=users
    )


# --------------------------------------------------
# RUN APPLICATION
# --------------------------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=False
    )
