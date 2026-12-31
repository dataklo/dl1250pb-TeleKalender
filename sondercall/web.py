import hmac
import io
from .vault import protect as crypt_archive
import secrets
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .administration import register, verify_factor
from .dashboard import register_dashboard, active_calls
from .activity import recent, write as log_activity
from .call_log import recent as recent_calls
from .calendar_diagnostics import last_failure as last_calendar_failure
from .config_export import export_config
from .config_import import MAX_IMPORT_BYTES, ConfigImportError, import_config, publish_pending_sip
from .notifications import email_address
from .operator_settings import parse_preferences, store_preferences
from .settings import Settings, callsign
from .sip_configuration import read_request as read_sip_request, read_result as read_sip_result, save_request as save_sip_request
from .sip_status import read_status as sip_status
from .storage import ERROR_MAINTENANCE, MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, Maintenance, admission, db, lock, normalize
from .system_status import configured, connections, mail_counts, services
from .voice import piper_installed


def create_app(settings=None):
    settings = settings or Settings.load(effective=False)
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
        with db(settings.db) as con:
            factor = con.execute("SELECT otp FROM security").fetchone()[0]
        return hmac.digest(settings.secret.encode(), (password_hash + factor).encode(), "sha256").hex()

    def current_settings():
        if "operator_settings" not in g:
            g.operator_settings = settings.effective()
        return g.operator_settings

    app.jinja_env.globals["csrf"] = csrf
    manual_maintenance = settings.state / MANUAL_MAINTENANCE
    error_maintenance = settings.state / ERROR_MAINTENANCE

    def update_maintenance():
        return any((settings.state / name).exists() for name in (UPDATE_MAINTENANCE, "maintenance", "recovery.json"))

    def connection_maintenance():
        return manual_maintenance.exists() or update_maintenance()

    app.jinja_env.globals["maintenance_enabled"] = lambda: (
        manual_maintenance.exists() or error_maintenance.exists() or update_maintenance()
    )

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
            if request.endpoint == "management":
                request.max_content_length = 1024 * 1024
            if request.endpoint == "upload_config":
                request.max_content_length = MAX_IMPORT_BYTES + 32 * 1024
            token = request.form.get("csrf", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
                abort(403)

    @app.after_request
    def headers(response):
        if request.method == "POST" and request.endpoint in ("save_settings","set_maintenance","upload_config","change_password","update","download_config") and response.status_code < 400:
            with db(settings.db) as con:
                con.execute("INSERT INTO journal(action) VALUES(?)", ("Verwaltungsanfrage · " + request.path,))
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        return response

    @app.get("/health")
    def health():
        with db(settings.db) as connection:
            for table in ("numbers", "admin", "attempts", "jobs", "operator_settings", "telephone_bookings",
                          "cancellation_attempts", "notifications", "activity", "call_log", "security", "profiles",
                          "reservations", "outcomes", "groups_policy", "mail_text", "journal"):
                connection.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
        return {"commit": commit}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            now = int(time.time())
            with admission(settings, "admin", allow_manual=True), db(settings.db) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM attempts WHERE time < ?", (now - 300,))
                if connection.execute("SELECT count(*) FROM attempts").fetchone()[0] >= 8:
                    return render_template("login.html", error="Zu viele Versuche. Bitte warte einige Minuten."), 429
                row = connection.execute("SELECT password FROM admin WHERE id=1").fetchone()
                if (row and check_password_hash(row[0], request.form.get("password", ""))
                        and verify_factor(connection, request.form.get("otp", ""), now)):
                    connection.execute("DELETE FROM attempts")
                    session.clear()
                    session["auth"] = account_token(row[0])
                    session.permanent = True
                    return redirect(url_for("dashboard"))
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
            update_view = update_state(connection)
        return render_template("index.html", rows=rows, selected=selected, q=query, status=status,
                               **update_view)

    def update_state(connection):
        return dict(
            job=connection.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone(),
            checked=connection.execute("SELECT * FROM jobs WHERE target IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone(),
            last_install=connection.execute("SELECT * FROM jobs WHERE action='install' ORDER BY id DESC LIMIT 1").fetchone(),
            commit=commit, version=version, updates=bool(settings.repository),
        )

    @app.get("/updates/live")
    def live_update():
        with db(settings.db) as connection:
            view = update_state(connection)
        return render_template("update_summary.html", **view), 200, {"X-Sondercall-Fragment": "update"}

    @app.get("/status/live")
    def live_activity():
        return render_template("activity.html", activity=recent(current_settings()), active_count=active_calls(settings)), 200, {"X-Sondercall-Fragment": "activity"}

    @app.get("/calls")
    def calls_page():
        return render_template("calls.html", calls=recent_calls(current_settings()))

    @app.get("/calls/live")
    def live_calls():
        return render_template("call_entries.html", calls=recent_calls(current_settings())), 200, {"X-Sondercall-Fragment": "calls"}

    @app.get("/status")
    def status():
        active = current_settings()
        failure = last_calendar_failure(settings.state)
        if failure:
            failure["at"] = datetime.fromtimestamp(failure["at"], active.tz).strftime("%d.%m.%Y %H:%M:%S %Z")
        return render_template("status.html", services=services(), sip=sip_status(),
                               mail=mail_counts(settings), setup=configured(active), calendar_failure=failure,
                               piper_model=piper_installed(),
                               update_maintenance=update_maintenance(), error_maintenance=error_maintenance.exists(),
                               manual_maintenance=manual_maintenance.exists(),
                               activity=recent(active), calendar_public=bool(active.calendar_public),
                               pending_alerts=sum(1 for _ in settings.state.glob("operation-*.mail")),
                               checked=session.get("status_check"), commit=commit, version=version)

    @app.post("/status")
    def check_status():
        active = current_settings()
        with admission(settings, "admin", allow_manual=True):
            if connection_maintenance():
                raise Maintenance
            try:
                with lock(settings.state, "status-probe", blocking=False):
                    results = connections(active)
                    session["status_check"] = {
                        "at": datetime.now(active.tz).strftime("%d.%m.%Y %H:%M:%S %Z"),
                        "results": results,
                    }
            except BlockingIOError:
                flash("Es läuft bereits eine Verbindungsprüfung.")
        return redirect(url_for("status"), code=303)

    @app.post("/maintenance")
    def set_maintenance():
        action = request.form.get("action")
        if action not in ("enable", "disable"):
            abort(400)
        try:
            with lock(settings.state, "update", blocking=False), lock(settings.state, "gate", blocking=False):
                if update_maintenance():
                    raise Maintenance
                if action == "enable":
                    with lock(settings.state, "calls", blocking=False), lock(settings.state, "admin", blocking=False):
                        manual_maintenance.touch(exist_ok=True)
                    log_activity(settings, "Wartungsmodus manuell aktiviert")
                    flash("Wartungsmodus aktiviert.")
                else:
                    with lock(settings.state, "operations"):
                        error_maintenance.unlink(missing_ok=True)
                        manual_maintenance.unlink(missing_ok=True)
                    log_activity(settings, "Wartungsmodus manuell beendet")
                    flash("Wartungsmodus beendet.")
        except BlockingIOError:
            flash("Es läuft noch ein Anruf oder ein Vorgang. Bitte versuche es danach erneut.")
        return redirect(url_for("status"), code=303)

    @app.get("/settings")
    def settings_page():
        active = current_settings()
        pending = read_sip_request(settings.state)
        sip = dict(pending["config"]) if pending else {}
        has_sip_password = bool(sip.pop("password", ""))
        sip_state = ""
        if pending:
            result = read_sip_result()
            if not result or result["revision"] != pending["revision"]:
                sip_state = "Gespeichert. Asterisk wartet auf die Übernahme."
            elif result["state"] == "applied":
                sip_state = "SIP-Konfiguration übernommen. Die Registrierung steht unter Status."
            else:
                sip_state = "SIP-Konfiguration konnte nicht übernommen werden. Den Dienststatus prüfen."
        return render_template(
            "settings.html", settings=replace(active, secret="", password="", smtp_password=""),
            repairing_connections=error_maintenance.exists() and not connection_maintenance(),
            sip=sip, sip_state=sip_state, saved_secrets={
                "sip": has_sip_password, "calendar": bool(active.password), "smtp": bool(active.smtp_password),
            },
        )

    @app.post("/settings")
    def save_settings():
        section = request.form.get("section")
        connection_settings = section == "connections"
        with admission(settings, "admin", allow_manual=connection_settings):
            if connection_settings and connection_maintenance():
                raise Maintenance
            try:
                if section == "sip":
                    publish_pending_sip(settings)
                    with lock(settings.state, "sip-request"):
                        pending = read_sip_request(settings.state)
                        values = {key.removeprefix("sip_"): value for key, value in request.form.items()
                                  if key.startswith("sip_")}
                        if not values.get("password") and pending:
                            values["password"] = pending["config"]["password"]
                        save_sip_request(settings.state, values)
                    flash("SIP-Einstellungen gespeichert. Den Stand der Übernahme siehst du hier nach dem Neuladen.")
                else:
                    store_preferences(settings.db, parse_preferences(section, request.form))
                    session.pop("status_check", None)
                    flash("Einstellungen gespeichert.")
            except ValueError as error:
                flash(str(error))
            except (OSError, sqlite3.Error):
                flash("Die Einstellungen konnten nicht gespeichert werden.")
        return redirect(url_for("settings_page"), code=303)

    @app.post("/settings/password")
    def change_password():
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        if not 12 <= len(new) <= 1024 or new != request.form.get("confirm_password"):
            flash("Das neue Passwort muss mindestens 12 Zeichen haben und mit der Wiederholung übereinstimmen.")
            return redirect(url_for("settings_page"), code=303)
        with admission(settings, "admin"), db(settings.db) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT password FROM admin WHERE id=1").fetchone()
            if not row or not check_password_hash(row[0], current):
                flash("Das bisherige Passwort ist falsch.")
                return redirect(url_for("settings_page"), code=303)
            connection.execute("UPDATE admin SET password=? WHERE id=1", (generate_password_hash(new),))
            connection.execute("DELETE FROM attempts")
        session.clear()
        flash("Passwort geändert. Bitte erneut anmelden.")
        return redirect(url_for("login"), code=303)

    def operator_password_is_valid(password):
        if not password or len(password) > 1024:
            return False
        with db(settings.db) as connection:
            admin = connection.execute("SELECT password FROM admin WHERE id=1").fetchone()
        return bool(admin and check_password_hash(admin[0], password))

    register(app, current_settings, operator_password_is_valid)
    register_dashboard(app, current_settings, operator_password_is_valid)

    @app.post("/settings/export")
    def download_config():
        try:
            with admission(settings, "admin", allow_manual=True):
                if not operator_password_is_valid(request.form.get("export_password", "")):
                    flash("Betreiberpasswort für den Export ist falsch.")
                    return redirect(url_for("settings_page", _anchor="config-export"), code=303)
                snapshot = export_config(settings)
                data = crypt_archive(snapshot.getvalue(), request.form.get("archive_key",""))
        except (OSError, sqlite3.Error, ValueError):
            flash("Die Konfiguration konnte nicht exportiert werden.")
            return redirect(url_for("settings_page", _anchor="config-export"), code=303)
        filename = datetime.now(current_settings().tz).strftime("sondercall-konfiguration-%Y-%m-%d.zip.enc")
        return send_file(io.BytesIO(data), mimetype="application/octet-stream", as_attachment=True, download_name=filename)

    @app.post("/settings/import")
    def upload_config():
        back = url_for("settings_page", _anchor="config-import")
        archive = request.files.get("archive")
        if not archive or not archive.filename or request.form.get("confirmed") != "1":
            flash("Konfigurations-ZIP auswählen und die Übernahme bestätigen.")
            return redirect(back, code=303)
        try:
            if not operator_password_is_valid(request.form.get("import_password", "")):
                flash("Betreiberpasswort für den Import ist falsch.")
                return redirect(back, code=303)
            stream = archive.stream
            if archive.filename.endswith(".enc"):
                try:
                    stream = io.BytesIO(crypt_archive(stream.read(),request.form.get("archive_key",""),decrypt=True))
                except ValueError as exc:
                    flash(str(exc))
                    return redirect(back,code=303)
            snapshot = import_config(settings, stream)
        except ConfigImportError as error:
            flash(str(error))
        except (OSError, sqlite3.Error):
            flash("Die Konfiguration konnte nicht importiert werden.")
        else:
            session.pop("status_check", None)
            flash(f"Konfiguration importiert. Sicherung vor dem Import: {snapshot.name}")
        return redirect(back, code=303)

    @app.errorhandler(413)
    def upload_too_large(_):
        return render_template("message.html", message="Die Datei oder Anfrage ist zu groß."), 413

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
                    number = normalize(request.form.get("number", ""), current_settings().country)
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
        live = request.headers.get("X-Sondercall-Live") == "1"
        with admission(settings, "admin"), db(settings.db) as connection:
            try:
                connection.execute("INSERT INTO jobs(action) VALUES(?)", (action,))
            except sqlite3.IntegrityError:
                if live:
                    return "", 409
                flash("Es gibt bereits einen offenen Update-Auftrag.")
            else:
                if not live:
                    flash("Update-Auftrag gespeichert.")
        if live:
            return "", 204
        return redirect(url_for("index"), code=303)

    return app
