import hmac
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from .notifications import email_address
from .settings import Settings, callsign
from .sip_status import read_status as sip_status
from .storage import Maintenance, admission, db, lock, normalize
from .system_status import configured, connections, mail_counts, services


def create_app(settings=None):
    settings = settings or Settings.load()
    if len(settings.secret) < 32:
        raise ValueError("Lokalen Sitzungsschlüssel konfigurieren.")
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.secret, SESSION_COOKIE_SECURE=settings.secure_cookie,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30), SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=32768,
    )
    release = Path(__file__).resolve().parents[1]
    commit_file = release / "COMMIT"
    commit = commit_file.read_text().strip() if commit_file.exists() else "Entwicklung"
    version = (release / "VERSION").read_text().strip()

    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    def account_token(password_hash):
        return hmac.digest(settings.secret.encode(), password_hash.encode(), "sha256").hex()

    app.jinja_env.globals["csrf"] = csrf

    @app.before_request
    def protect():
        if request.endpoint not in ("login", "health", "static") and not session.get("auth"):
            if request.method == "GET":
                return redirect(url_for("login"))
            abort(401)
        if session.get("auth") and request.endpoint not in ("health", "static"):
            with db(settings.db) as connection:
                admin = connection.execute("SELECT password FROM admin WHERE id=1").fetchone()
            if not admin or not hmac.compare_digest(session["auth"], account_token(admin[0])):
                session.clear()
                if request.endpoint != "login":
                    if request.method == "GET":
                        return redirect(url_for("login"))
                    abort(401)
        if request.method == "POST":
            token = request.form.get("csrf", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
                abort(403)

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        return response

    @app.get("/health")
    def health():
        with db(settings.db) as connection:
            for table in ("numbers", "admin", "jobs"):
                connection.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
        return {"commit": commit}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            now = int(time.time())
            with admission(settings, "admin"), db(settings.db) as connection:
                connection.execute("DELETE FROM attempts WHERE time < ?", (now - 300,))
                if connection.execute("SELECT count(*) FROM attempts").fetchone()[0] >= 8:
                    return render_template("login.html", error="Zu viele Versuche. Bitte warte einige Minuten."), 429
                row = connection.execute("SELECT password FROM admin WHERE id=1").fetchone()
                if row and check_password_hash(row[0], request.form.get("password", "")):
                    connection.execute("DELETE FROM attempts")
                    session.clear()
                    session["auth"] = account_token(row[0])
                    session.permanent = True
                    return redirect(url_for("index"))
                connection.execute("INSERT INTO attempts VALUES (?)", (now,))
            return render_template("login.html", error="Anmeldung fehlgeschlagen."), 401
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        query = request.args.get("q", "").strip()
        status = request.args.get("status", "")
        edit = request.args.get("edit")
        with db(settings.db) as connection:
            rows = connection.execute(
                """SELECT * FROM numbers WHERE
                (instr(number, ?) OR instr(call, upper(?)) OR instr(lower(note), lower(?)))
                AND (? NOT IN ('0','1') OR active=?) ORDER BY call, number""",
                (query, query, query, status, status),
            ).fetchall()
            selected = connection.execute("SELECT * FROM numbers WHERE number=?", (edit,)).fetchone()
            job = connection.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
            checked = connection.execute(
                "SELECT * FROM jobs WHERE target IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_install = connection.execute(
                "SELECT * FROM jobs WHERE action='install' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return render_template("index.html", rows=rows, selected=selected, q=query, status=status,
                               job=job, checked=checked, last_install=last_install,
                               commit=commit, version=version, updates=bool(settings.repository))

    @app.get("/status")
    def status():
        return render_template("status.html", services=services(), sip=sip_status(),
                               mail=mail_counts(settings), setup=configured(settings),
                               checked=session.get("status_check"), commit=commit, version=version)

    @app.post("/status")
    def check_status():
        try:
            with lock(settings.state, "status-probe", blocking=False):
                results = connections(settings)
                session["status_check"] = {
                    "at": datetime.now(settings.tz).strftime("%d.%m.%Y %H:%M:%S %Z"),
                    "results": results,
                }
        except BlockingIOError:
            flash("Es läuft bereits eine Verbindungsprüfung.")
        return redirect(url_for("status"), code=303)

    @app.errorhandler(Maintenance)
    def maintenance(_):
        return render_template("message.html", message="Wartung läuft. Änderungen sind vorübergehend gesperrt."), 503

    @app.post("/numbers")
    def numbers():
        operation = request.form.get("operation")
        old = request.form.get("old", "")
        with admission(settings, "admin"), lock(settings.state, "booking"), db(settings.db) as connection:
            try:
                if operation == "save":
                    number = normalize(request.form.get("number", ""), settings.country)
                    call = callsign(request.form.get("call", ""))
                    note = request.form.get("note", "").strip()
                    email = email_address(request.form.get("email", ""))
                    enabled = int(request.form.get("active") == "1")
                    if len(note) > 500:
                        raise ValueError("Notiz darf höchstens 500 Zeichen lang sein.")
                    if old:
                        updated = connection.execute(
                            "UPDATE numbers SET number=?, call=?, active=?, note=?, email=?, modified=CURRENT_TIMESTAMP WHERE number=?",
                            (number, call, enabled, note, email, old),
                        )
                        if not updated.rowcount:
                            raise ValueError("Zuordnung wurde inzwischen gelöscht.")
                    else:
                        connection.execute(
                            "INSERT INTO numbers(number,call,active,note,email) VALUES(?,?,?,?,?)",
                            (number, call, enabled, note, email),
                        )
                elif operation == "toggle":
                    connection.execute("UPDATE numbers SET active=1-active, modified=CURRENT_TIMESTAMP WHERE number=?", (old,))
                elif operation == "delete" and request.form.get("confirmed") == "1":
                    connection.execute("DELETE FROM numbers WHERE number=?", (old,))
                else:
                    abort(400)
            except ValueError as error:
                flash(str(error))
            except sqlite3.IntegrityError:
                flash("Diese Telefonnummer ist bereits zugeordnet.")
            else:
                flash("Änderung gespeichert.")
        return redirect(url_for("index"))

    @app.post("/update")
    def update():
        action = request.form.get("action")
        if not settings.repository or action not in ("check", "install"):
            abort(400)
        with admission(settings, "admin"), db(settings.db) as connection:
            try:
                connection.execute("INSERT INTO jobs(action) VALUES(?)", (action,))
            except sqlite3.IntegrityError:
                flash("Es gibt bereits einen offenen Update-Auftrag.")
            else:
                flash("Update-Auftrag gespeichert.")
        return redirect(url_for("index"), code=303)

    return app
