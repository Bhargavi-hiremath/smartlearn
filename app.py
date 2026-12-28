import io, os, time
from functools import wraps
from xml.sax.saxutils import escape
import httpx, jwt
from dotenv import load_dotenv
from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for
from flask_wtf import CSRFProtect
from postgrest.exceptions import APIError
from storage3.exceptions import StorageApiError
from supabase_auth.errors import AuthError
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate
import ai
from services.supabase_service import client

load_dotenv()
app = Flask(__name__)
app.config.update(SECRET_KEY=os.getenv("SECRET_KEY") or os.urandom(32),
    SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=4 * 1024 * 1024, SESSION_COOKIE_SECURE=os.getenv("HTTPS") == "1")
CSRFProtect(app)
if os.getenv("VERCEL"):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    app.config["SESSION_COOKIE_SECURE"] = True

@app.before_request
def check_config():
    if os.getenv("VERCEL") and not os.getenv("SECRET_KEY"):
        return "Set SECRET_KEY in the Vercel environment variables, then redeploy.", 500

STYLES = ["detailed notes", "short notes", "beginner-friendly notes", "5-mark answers", "7-mark answers", "10-mark answers"]
TYPES = {b"%PDF": ("application/pdf", "pdf"), b"\x89PNG": ("image/png", "png"), b"\xff\xd8\xff": ("image/jpeg", "jpg")}
app.jinja_env.globals["STYLES"] = STYLES

def file_type(data):
    return next((v for k, v in TYPES.items() if data.startswith(k)), None)

def keep(s):
    session["at"], session["rt"] = s.access_token, s.refresh_token

@app.before_request
def load_user():
    g.user = None
    if "at" not in session or request.endpoint == "static": return
    try:
        claims = jwt.decode(session["at"], options={"verify_signature": False})
        if claims["exp"] < time.time() + 60:
            keep(client().auth.refresh_session(session["rt"]).session)
            claims = jwt.decode(session["at"], options={"verify_signature": False})
        g.db = client(session["at"])
        rows = g.db.table("users").select("*").eq("id", claims["sub"]).execute().data  # Supabase verifies the token
        g.user = rows[0] if rows else None
    except (AuthError, APIError, jwt.PyJWTError):
        session.clear()

@app.errorhandler(APIError)
@app.errorhandler(AuthError)
@app.errorhandler(StorageApiError)
@app.errorhandler(httpx.HTTPError)
@app.errorhandler(RuntimeError)
def failed(e):
    app.logger.error("%r", e)
    return render_template("error.html", message=getattr(e, "message", str(e))), 502

def need(role=None):
    def wrap(f):
        @wraps(f)
        def inner(*a, **k):
            if not g.user: return redirect(url_for("login"))
            if role and g.user["role"] != role: abort(403)
            return f(*a, **k)
        return inner
    return wrap

def topic_for(tid):
    rows = g.db.table("topics").select("*").eq("id", tid).execute().data
    return rows[0] if rows else abort(404)

def make_pdf(t):
    buf, st = io.BytesIO(), getSampleStyleSheet()
    story = [Paragraph(escape(f"{t['subject']}: {t['name']}"), st["Title"])]
    for line in t["notes"].splitlines():
        if line.strip():
            story.append(Paragraph(escape(line.lstrip("# ")), st["Heading2" if line.startswith("#") else "BodyText"]))
    page = lambda c, d: c.drawRightString(550, 25, f"Page {d.page}")
    SimpleDocTemplate(buf).build(story, onFirstPage=page, onLaterPages=page)
    return buf.getvalue()

def save_notes(tid, **changes):
    g.db.table("topics").update(changes).eq("id", tid).execute()
    g.db.storage.from_("generated-pdfs").upload(f"{tid}.pdf", make_pdf(topic_for(tid)),
        {"content-type": "application/pdf", "upsert": "true"})

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        f = request.form; auth = client().auth
        cred = {"email": f["email"].strip().lower(), "password": f.get("password", "")}
        try:
            if "reset" in f:
                auth.reset_password_for_email(cred["email"], {"redirect_to": url_for("reset", _external=True)})
                flash("If that account exists, a reset link has been sent.")
                return redirect(url_for("login"))
            if "name" in f:
                r = auth.sign_up({**cred, "options": {"data": {"name": f["name"]}}})
            else:
                r = auth.sign_in_with_password(cred)
        except AuthError as e:
            flash(e.message); return redirect(url_for("login"))
        session.clear()
        if not r.session:
            flash("Check your email to confirm your account, then log in."); return redirect(url_for("login"))
        keep(r.session); return redirect(url_for("home"))
    return render_template("login.html")

@app.route("/reset", methods=["GET", "POST"])
def reset():
    if request.method == "POST":
        auth = client().auth
        auth.set_session(request.form["at"], request.form["rt"])
        auth.update_user({"password": request.form["password"]})
        session.clear(); flash("Password changed. Log in with it.")
        return redirect(url_for("login"))
    return render_template("reset.html")

@app.post("/logout")
def logout():
    if g.user:
        try: g.db.auth.admin.sign_out(session["at"])
        except (AuthError, httpx.HTTPError) as e: app.logger.warning("%r", e)
    session.clear(); return redirect(url_for("login"))

@app.route("/", methods=["GET", "POST"])
@need()
def home():
    if request.method == "POST":
        if g.user["role"] != "faculty": abort(403)
        g.db.table("topics").insert({k: request.form[k] for k in ("subject", "name", "subtopics")}).execute()
        return redirect(url_for("home"))
    return render_template("home.html", topics=g.db.table("topics").select("*").order("id").execute().data,
        attempts=g.db.table("attempts").select("*").neq("status", "open").order("id").execute().data)

@app.route("/topic/<int:tid>")
@need()
def topic(tid):
    qs = g.db.table("questions").select("*").eq("topic_id", tid).execute().data
    return render_template("topic.html", t=topic_for(tid), qs=qs)

@app.post("/topic/<int:tid>/<action>")
@need("faculty")
def manage(tid, action):
    t = topic_for(tid)
    try:
        if action == "notes":
            save_notes(tid, notes=ai.notes(t["subject"], t["name"], t["subtopics"],
                STYLES[int(request.form.get("style", 0))]), approved=False)
        elif action == "save":
            save_notes(tid, notes=request.form["notes"], approved="approve" in request.form)
        elif action == "questions":
            old = [q["text"] for q in g.db.table("questions").select("text").eq("topic_id", tid).execute().data]
            new = ai.questions(t["subject"], t["name"], t["subtopics"], old)
            rows = [{"topic_id": tid, **{k: q.get(k) for k in ("text", "kind", "marks", "options", "answer")}} for q in new]
            if rows: g.db.table("questions").insert(rows).execute()
            flash(f"Added {len(rows)} new questions.")
        else: abort(404)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        app.logger.exception(e); flash("The AI reply could not be used. Try again.")
    except Exception as e:
        if not type(e).__module__.startswith("anthropic"): raise
        app.logger.exception(e); flash("AI service failed. Check the API key and try again.")
    return redirect(url_for("topic", tid=tid))

@app.route("/topic/<int:tid>/pdf")
@need()
def pdf(tid):
    topic_for(tid)
    link = g.db.storage.from_("generated-pdfs").create_signed_url(f"{tid}.pdf", 60, {"download": True})
    return redirect(link["signedURL"])

@app.post("/topic/<int:tid>/test")
@need("student")
def start(tid):
    aid = g.db.rpc("start_test", {"tid": tid}).execute().data
    if not aid:
        flash("No unseen questions left. Ask your faculty to generate more."); return redirect(url_for("topic", tid=tid))
    return redirect(url_for("attempt", aid=aid))

@app.route("/attempt/<int:aid>", methods=["GET", "POST"])
@need()
def attempt(aid):
    a = g.db.rpc("view_attempt", {"aid": aid}).execute().data
    qs = a["qs"]
    if request.method == "POST":
        f = request.form
        if a["status"] == "open" and a["mine"]:
            g.db.rpc("submit_test", {"aid": aid, "answers": {str(q["id"]): f.get(f"q{q['id']}", "") for q in qs}}).execute()
            return redirect(url_for("attempt", aid=aid))
        if not a["owner"] or a["status"] == "open": abort(403)
        try:
            res = [dict(r, marks=max(0, min(float(f[f"m{i}"]), qs[i]["marks"])), feedback=f[f"f{i}"]) for i, r in enumerate(a["results"])]
        except ValueError: abort(400)
        if "suggest" in f:
            try:
                for q, r in zip(qs, res):
                    if q["kind"] == "written" and r["answer"].strip():
                        r["marks"], r["feedback"] = ai.mark(q["text"], q["answer"], r["answer"], q["marks"])
            except Exception as e:
                app.logger.exception(e); flash("AI marking failed. Enter the marks yourself.")
            a["results"] = res
            return render_template("attempt.html", a=a, qs=qs, owner=True)
        g.db.rpc("release", {"aid": aid, "new_results": res}).execute()
        return redirect(url_for("home"))
    return render_template("attempt.html", a=a, qs=qs, owner=a["owner"], left=a["left"])

@app.route("/topic/<int:tid>/audio")
@need()
def audio(tid):
    from gtts import gTTS, gTTSError
    t = topic_for(tid)
    if not t["notes"].strip(): abort(404)
    buf = io.BytesIO()
    try: gTTS(t["notes"].replace("#", ""), lang="en").write_to_fp(buf)
    except gTTSError as e: raise RuntimeError(f"Audio service failed: {e}")
    buf.seek(0)
    return send_file(buf, mimetype="audio/mpeg", as_attachment=True, download_name=f"topic-{tid}.mp3")

@app.post("/attempt/<int:aid>/script")
@need("student")
def upload_script(aid):
    a = g.db.rpc("view_attempt", {"aid": aid}).execute().data
    if not a["mine"] or a["status"] != "open": abort(403)
    up = request.files.get("script")
    data = up.read() if up else b""
    kind = file_type(data)
    if not kind:
        flash("Upload a PDF, PNG or JPG file up to 4 MB."); return redirect(url_for("attempt", aid=aid))
    g.db.storage.from_("answer-scripts").upload(f"{aid}/script.{kind[1]}", data, {"content-type": kind[0], "upsert": "true"})
    found = {}
    try:
        found = ai.read_script(data, kind[0], a["qs"])
        flash("Check the text read from your script, correct reading errors, then submit.")
    except Exception as e:
        app.logger.exception(e); flash("The script was saved but could not be read. Type your answers.")
    return render_template("attempt.html", a=a, qs=a["qs"], left=a["left"], found=found)

@app.route("/attempt/<int:aid>/script")
@need()
def get_script(aid):
    bucket = g.db.storage.from_("answer-scripts")
    files = bucket.list(str(aid))
    if not files:
        flash("No script was uploaded."); return redirect(url_for("attempt", aid=aid))
    newest = max(files, key=lambda x: x["updated_at"])["name"]
    return redirect(bucket.create_signed_url(f"{aid}/{newest}", 60, {"download": True})["signedURL"])

@app.route("/profile", methods=["GET", "POST"])
@need()
def profile():
    if request.method == "POST":
        g.db.rpc("rename_me", {"new_name": request.form["name"]}).execute()
        if request.form.get("password"):
            auth = client().auth
            keep(auth.set_session(session["at"], session["rt"]).session)
            auth.update_user({"password": request.form["password"]})
        flash("Profile saved."); return redirect(url_for("profile"))
    return render_template("profile.html")

@app.route("/report")
@need()
def report():
    return render_template("report.html", rows=g.db.rpc("report").execute().data)

@app.route("/admin", methods=["GET", "POST"])
@need("admin")
def admin():
    if request.method == "POST":
        g.db.rpc("set_role", {"uid": request.form["uid"], "new_role": request.form["role"]}).execute()
        flash("Role updated."); return redirect(url_for("admin"))
    return render_template("admin.html", users=g.db.table("users").select("*").order("created_at").execute().data)

if __name__ == "__main__": app.run()
