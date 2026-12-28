
import io
import os
import time
import secrets
from functools import wraps
from xml.sax.saxutils import escape

from dotenv import load_dotenv

# Load environment variables before importing application modules
load_dotenv()

import httpx
import jwt
import ai

from flask import (
    Flask, abort, flash, g, redirect,
    render_template, request, send_file,
    session, url_for
)

from flask_wtf import CSRFProtect
from postgrest.exceptions import APIError
from storage3.exceptions import StorageApiError
from supabase_auth.errors import AuthError

from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate

from services.supabase_service import client


# --------------------------------------------------
# 1. APPLICATION CONFIGURATION
# --------------------------------------------------

app = Flask(__name__)

app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("HTTPS") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
)

CSRFProtect(app)


# --------------------------------------------------
# 2. AUTHENTICATION SESSION
# --------------------------------------------------

def keep(auth_session):
    if not auth_session:
        raise RuntimeError("Authentication session is unavailable.")

    session["at"] = auth_session.access_token
    session["rt"] = auth_session.refresh_token
    session.permanent = True


@app.before_request
def load_user():

    g.user = None
    g.db = None

    if "at" not in session:
        return

    if request.endpoint == "static":
        return

    try:
        # Decode token claims.
        # Supabase/PostgREST validates the token when the
        # authenticated database request is made.
        claims = jwt.decode(
            session["at"],
            options={
                "verify_signature": False,
                "verify_exp": False
            }
        )

        if not claims.get("sub"):
            session.clear()
            return

        # Refresh token before expiry.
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
                options={
                    "verify_signature": False,
                    "verify_exp": False
                }
            )

        # Create authenticated Supabase client.
        g.db = client(session["at"])

        # Fetch the current user's profile.
        rows = (
            g.db.table("users")
            .select("*")
            .eq("id", claims["sub"])
            .execute()
            .data
        )

        g.user = rows[0] if rows else None

        if not g.user:
            session.clear()
            g.db = None

    except (
        AuthError,
        APIError,
        jwt.PyJWTError,
        httpx.HTTPError,
        KeyError,
        TypeError,
        ValueError
    ) as e:

        app.logger.warning("Authentication error: %r", e)
        session.clear()
        g.user = None
        g.db = None


# --------------------------------------------------
# 3. ERROR HANDLING
# --------------------------------------------------

@app.errorhandler(APIError)
@app.errorhandler(AuthError)
@app.errorhandler(StorageApiError)
@app.errorhandler(httpx.HTTPError)
@app.errorhandler(RuntimeError)
def failed(e):

    app.logger.exception("Application service error")

    try:
        return render_template(
            "error.html",
            message=getattr(e, "message", str(e))
        ), 502

    except Exception:
        return "A service error occurred. Please try again.", 502


@app.errorhandler(403)
def forbidden(e):
    return render_template(
        "error.html",
        message="You do not have permission to access this page."
    ), 403


@app.errorhandler(404)
def not_found(e):
    return render_template(
        "error.html",
        message="The requested page was not found."
    ), 404


# --------------------------------------------------
# 4. LOGIN PROTECTION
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
# 5. TOPIC MANAGEMENT
# --------------------------------------------------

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
# 6. PDF GENERATION
# --------------------------------------------------

def make_pdf(topic_data):

    buffer = io.BytesIO()
    styles = getSampleStyleSheet()

    story = [
        Paragraph(
            escape(
                f"{topic_data['subject']}: "
                f"{topic_data['name']}"
            ),
            styles["Title"]
        )
    ]

    notes = topic_data.get("notes") or ""

    for line in notes.splitlines():

        if not line.strip():
            continue

        if line.startswith("#"):
            style = styles["Heading2"]
            text = line.lstrip("# ").strip()
        else:
            style = styles["BodyText"]
            text = line.strip()

        story.append(
            Paragraph(escape(text), style)
        )

    def add_page_number(canvas, document):
        canvas.drawRightString(
            550,
            25,
            f"Page {document.page}"
        )

    document = SimpleDocTemplate(buffer)

    document.build(
        story,
        onFirstPage=add_page_number,
        onLaterPages=add_page_number
    )

    buffer.seek(0)

    return buffer.getvalue()


# --------------------------------------------------
# 7. SAVE GENERATED NOTES
# --------------------------------------------------

def save_notes(tid, **changes):

    g.db.table("topics").update(
        changes
    ).eq("id", tid).execute()

    updated_topic = topic_for(tid)

    pdf_data = make_pdf(updated_topic)

    g.db.storage.from_("generated-pdfs").upload(
        f"{tid}.pdf",
        pdf_data,
        {
            "content-type": "application/pdf",
            "upsert": "true"
        }
    )


# --------------------------------------------------
# 8. LOGIN AND REGISTRATION
# --------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        form = request.form

        email = form.get("email", "").strip().lower()
        password = form.get("password", "")

        if not email:
            flash("Please enter your email address.")
            return redirect(url_for("login"))

        auth = client().auth

        credentials = {
            "email": email,
            "password": password
        }

        try:

            # Password reset request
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
                    "If that account exists, "
                    "a password reset link has been sent."
                )

                return redirect(url_for("login"))

            # Registration
            if "name" in form:

                name = form.get("name", "").strip()

                if not name or not password:
                    flash("Please complete all required fields.")
                    return redirect(url_for("login"))

                result = auth.sign_up({
                    **credentials,
                    "options": {
                        "data": {
                            "name": name
                        }
                    }
                })

            # Normal login
            else:

                if not password:
                    flash("Please enter your password.")
                    return redirect(url_for("login"))

                result = auth.sign_in_with_password(
                    credentials
                )

            session.clear()

            if not result.session:

                flash(
                    "Please check your email and confirm "
                    "your account before logging in."
                )

                return redirect(url_for("login"))

            keep(result.session)

            return redirect(url_for("home"))

        except AuthError as e:

            flash(getattr(e, "message", "Login failed."))
            return redirect(url_for("login"))

    return render_template("login.html")


# --------------------------------------------------
# 9. PASSWORD RESET
# --------------------------------------------------

@app.route("/reset", methods=["GET", "POST"])
def reset():

    if request.method == "POST":

        access_token = request.form.get("at", "")
        refresh_token = request.form.get("rt", "")
        password = request.form.get("password", "")

        if not access_token or not refresh_token or not password:
            flash("Please complete all password reset fields.")
            return redirect(url_for("reset"))

        auth = client().auth

        auth.set_session(
            access_token,
            refresh_token
        )

        auth.update_user({
            "password": password
        })

        session.clear()

        flash("Password changed successfully. Please log in.")

        return redirect(url_for("login"))

    return render_template("reset.html")


# --------------------------------------------------
# 10. LOGOUT
# --------------------------------------------------

@app.post("/logout")
def logout():

    # Clear the local application session.
    # Supabase access tokens expire independently.
    session.clear()

    return redirect(url_for("login"))


# --------------------------------------------------
# 11. HOME DASHBOARD
# --------------------------------------------------

@app.route("/", methods=["GET", "POST"])
@need()
def home():

    if request.method == "POST":

        if g.user.get("role") != "faculty":
            abort(403)

        subject = request.form.get("subject", "").strip()
        name = request.form.get("name", "").strip()
        subtopics = request.form.get("subtopics", "").strip()

        if not subject or not name or not subtopics:
            flash("Please enter subject, topic and subtopics.")
            return redirect(url_for("home"))

        g.db.table("topics").insert({
            "subject": subject,
            "name": name,
            "subtopics": subtopics
        }).execute()

        flash("Topic added successfully.")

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
# 12. TOPIC DETAILS
# --------------------------------------------------

@app.route("/topic/<int:tid>")
@need()
def topic(tid):

    topic_data = topic_for(tid)

    questions = (
        g.db.table("questions")
        .select("*")
        .eq("topic_id", tid)
        .execute()
        .data
    )

    return render_template(
        "topic.html",
        t=topic_data,
        qs=questions
    )


# --------------------------------------------------
# 13. FACULTY TOPIC ACTIONS
# --------------------------------------------------

@app.post("/topic/<int:tid>/<action>")
@need("faculty")
def manage(tid, action):

    topic_data = topic_for(tid)

    try:

        # Generate study notes
        if action == "notes":

            generated_notes = ai.notes(
                topic_data["subject"],
                topic_data["name"],
                topic_data["subtopics"]
            )

            save_notes(
                tid,
                notes=generated_notes,
                approved=False
            )

            flash("Study notes generated successfully.")

        # Save or approve notes
        elif action == "save":

            notes = request.form.get("notes", "")
            approved = "approve" in request.form

            save_notes(
                tid,
                notes=notes,
                approved=approved
            )

            flash("Notes saved successfully.")

        # Generate questions
        elif action == "questions":

            old_questions = (
                g.db.table("questions")
                .select("text")
                .eq("topic_id", tid)
                .execute()
                .data
            )

            old_texts = [
                q["text"] for q in old_questions
            ]

            new_questions = ai.questions(
                topic_data["subject"],
                topic_data["name"],
                topic_data["subtopics"],
                old_texts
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
                g.db.table("questions").insert(
                    rows
                ).execute()

            flash(
                f"Successfully added {len(rows)} new questions."
            )

        else:
            abort(404)

    except (ValueError, KeyError, TypeError, AttributeError) as e:

        app.logger.exception("Topic processing error: %r", e)

        flash(
            "The generated content could not be processed. "
            "Please try again."
        )

    except Exception as e:

        if type(e).__module__.startswith("anthropic"):

            app.logger.exception("AI service error: %r", e)

            flash(
                "AI service failed. Check your API key and try again."
            )

        else:
            raise

    return redirect(
        url_for("topic", tid=tid)
    )


# --------------------------------------------------
# 14. DOWNLOAD PDF
# --------------------------------------------------

@app.route("/topic/<int:tid>/pdf")
@need()
def pdf(tid):

    topic_for(tid)

    result = (
        g.db.storage
        .from_("generated-pdfs")
        .create_signed_url(
            f"{tid}.pdf",
            60,
            {"download": True}
        )
    )

    signed_url = result.get("signedURL")

    if not signed_url:
        raise RuntimeError("Could not generate PDF download link.")

    return redirect(signed_url)


# --------------------------------------------------
# 15. START STUDENT TEST
# --------------------------------------------------

@app.post("/topic/<int:tid>/test")
@need("student")
def start(tid):

    topic_for(tid)

    attempt_id = (
        g.db.rpc(
            "start_test",
            {"tid": tid}
        )
        .execute()
        .data
    )

    if not attempt_id:

        flash(
            "No unseen questions are available. "
            "Ask your faculty to generate more questions."
        )

        return redirect(
            url_for("topic", tid=tid)
        )

    return redirect(
        url_for("attempt", aid=attempt_id)
    )


# --------------------------------------------------
# 16. STUDENT TEST AND FACULTY EVALUATION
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

        # Student submits answers
        if (
            attempt_data["status"] == "open"
            and attempt_data["mine"]
        ):

            answers = {
                str(question["id"]): form.get(
                    f"q{question['id']}", ""
                )
                for question in questions
            }

            g.db.rpc(
                "submit_test",
                {
                    "aid": aid,
                    "answers": answers
                }
            ).execute()

            flash("Your answers were submitted successfully.")

            return redirect(
                url_for("attempt", aid=aid)
            )

        # Only the owning faculty member can evaluate.
        if (
            not attempt_data["owner"]
            or attempt_data["status"] == "open"
        ):
            abort(403)

        try:

            results = []

            for index, result in enumerate(
                attempt_data["results"]
            ):

                marks = float(
                    form[f"m{index}"]
                )

                maximum = float(
                    questions[index]["marks"]
                )

                if not 0 <= marks <= maximum:
                    raise ValueError("Invalid marks.")

                results.append({
                    **result,
                    "marks": marks,
                    "feedback": form.get(
                        f"f{index}", ""
                    )
                })

        except (ValueError, KeyError, TypeError):
            abort(400)

        # AI-assisted answer evaluation
        if "suggest" in form:

            try:

                for question, result in zip(
                    questions,
                    results
                ):

                    if (
                        question["kind"] == "written"
                        and result["answer"].strip()
                    ):

                        marks, feedback = ai.mark(
                            question["text"],
                            question["answer"],
                            result["answer"],
                            question["marks"]
                        )

                        result["marks"] = max(
                            0,
                            min(float(marks), float(question["marks"]))
                        )

                        result["feedback"] = feedback

            except Exception as e:

                app.logger.exception(
                    "AI evaluation error: %r", e
                )

                flash(
                    "AI evaluation failed. "
                    "Please enter marks manually."
                )

            attempt_data["results"] = results

            return render_template(
                "attempt.html",
                a=attempt_data,
                qs=questions,
                owner=True
            )

        # Faculty releases evaluated results
        g.db.rpc(
            "release",
            {
                "aid": aid,
                "new_results": results
            }
        ).execute()

        flash("Evaluation completed successfully.")

        return redirect(
            url_for("home")
        )

    return render_template(
        "attempt.html",
        a=attempt_data,
        qs=questions,
        owner=attempt_data["owner"],
        left=attempt_data.get("left")
    )


# --------------------------------------------------
# 17. LOCAL DEVELOPMENT
# --------------------------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=False
    )
