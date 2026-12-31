import csv
import hashlib
import io
import time
from datetime import datetime, timedelta

import pyotp
from flask import abort, flash, redirect, render_template, request, session, url_for

from .notifications import SUBJECTS, email_address
from .settings import callsign
from .storage import admission, db, lock, normalize


def verify_factor(con, code, now, enrolling=None):
    row = con.execute("SELECT otp,last_step FROM security").fetchone()
    secret = enrolling or row["otp"]
    if not secret:
        return enrolling is None
    step = int(now // 30)
    if not code.isascii() or not code.isdigit() or not pyotp.TOTP(secret).verify(code, for_time=int(now)):
        return False
    return bool(
        con.execute("UPDATE security SET otp=?,last_step=? WHERE last_step<?", (secret, step, step)).rowcount
    )


def import_rows(con, data, country):
    rows = []
    known = {r[0] for r in con.execute("SELECT number FROM numbers")}
    reader = csv.reader(io.StringIO(data), delimiter=";" if ";" in data.splitlines()[0] else ",")
    if next(reader, []) != ["Rufzeichen", "Telefon", "E-Mail"]:
        raise ValueError("Kopfzeile muss Rufzeichen;Telefon;E-Mail sein.")
    for entry in reader:
        if not entry:
            continue
        if len(entry) != 3:
            raise ValueError("Drei Spalten pro Zeile erforderlich.")
        call, number, email = entry
        number = normalize(number, country)
        rows.append((callsign(call), number, email_address(email), number in known))
        known.add(number)
    return rows


def update(con, s, form, password_valid):
    op = form["op"]
    if op == "group":
        name = form["group"].strip()
        if not 1 <= len(name) <= 48 or name == "Standard":
            raise ValueError("Bitte einen eigenen Gruppennamen wählen.")
        con.execute(
            "INSERT OR REPLACE INTO groups_policy VALUES(?,?,?)", (name, "booking" in form, "cancel" in form)
        )
        return "Gruppenrechte geändert · " + name
    if op == "profile":
        call = callsign(form["call"])
        if not con.execute("SELECT 1 FROM groups_policy WHERE name=?", (form["group"],)).fetchone():
            abort(400)

        def boundary(key):
            if form[key]:
                day = datetime.strptime(form[key], "%Y-%m-%d")
                if not 1900 <= day.year <= 9998:
                    raise ValueError("Freigabejahr außerhalb des gültigen Bereichs.")
                day += timedelta(days=int(key == "until"))
                return int(day.replace(tzinfo=s.tz).timestamp())

        start, end = boundary("from"), boundary("until")
        minutes, count = int(form["minutes"]), int(form["count"])
        if (start is not None and end is not None and end <= start) or not (0 <= minutes <= 525600 and 0 <= count <= 10000):
            raise ValueError("Zeitraum oder Grenzen ungültig.")
        con.execute(
            "INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?,?,?)",
            (call, form["group"], start, end, minutes, count, "enabled" in form),
        )
        return "Freigabe geändert · " + call + " · " + form["group"]
    if op == "mail" and form["kind"] in SUBJECTS:
        if form["body"].count("{buchungsdaten}") > 1:
            raise ValueError("Buchungsdaten nur einmal einfügen.")
        if len(form["body"]) > 3000:
            abort(400)
        con.execute("INSERT OR REPLACE INTO mail_text VALUES(?,?)", (form["kind"], form["body"].strip()))
        return "Mailvorlage geändert · " + SUBJECTS[form["kind"]]
    if op == "retention" and 1 <= int(form["days"]) <= 365:
        con.execute("UPDATE security SET retention=?", (int(form["days"]),))
        return "Löschfrist geändert"
    if op in ("enable", "disable", "prepare"):
        if not password_valid(form["password"]):
            raise ValueError("Passwort ungültig.")
        active = con.execute("SELECT otp FROM security").fetchone()[0]
        if op == "prepare" and not active:
            session["setup_key"] = pyotp.random_base32()
            return "Einrichtung des zweiten Faktors begonnen"
        seed = session.get("setup_key") if op == "enable" else None
        if (op == "enable" and (active or not seed)) or (op == "disable" and not active):
            abort(400)
        if not verify_factor(con, form["otp"], time.time(), seed):
            raise ValueError("Ungültiger oder bereits verwendeter Code.")
        if op == "disable":
            con.execute("UPDATE security SET otp='', last_step=-1")
        session.clear()
        return "Zweiter Faktor geändert"
    abort(400)


def register(app, settings, password_valid):
    @app.route("/verwaltung", methods=["GET", "POST"])
    def management():
        s = settings()
        preview = []
        data = ""
        if request.method == "POST":
            form = request.form
            try:
                with admission(s, "admin"), lock(s.state, "booking"), db(s.db) as con:
                    if form["op"] in ("preview", "import"):
                        if form["op"] == "preview":
                            data = request.files["csv"].read().decode("utf-8-sig")
                        else:
                            data = form["data"].replace("\r\n", "\n")
                        data = data.replace("\r\n", "\n").strip()
                        if not data:
                            raise ValueError("Leere Datei.")
                        preview = import_rows(con, data, s.country)
                        digest = hashlib.sha256(repr(preview).encode()).hexdigest()
                        if form["op"] == "preview":
                            session["preview"] = digest
                        else:
                            if session.pop("preview", None) != digest:
                                raise ValueError("Daten verändert. Bitte erneut prüfen.")
                            added = con.executemany(
                                "INSERT INTO numbers(call,number,email,active,note) VALUES(?,?,?,1,'')",
                                [r[:3] for r in preview if not r[3]],
                            ).rowcount
                            flash(f"{added} neue Rufnummern übernommen.")
                            return redirect(url_for("management"))
                    else:
                        action = update(con, s, form, password_valid)
                        con.execute("INSERT INTO journal(action) VALUES(?)", (action,))
                        flash(action)
                        return redirect(url_for("management" if session.get("auth") else "login"))
            except (ValueError, csv.Error) as exc:
                flash(str(exc))
        with db(s.db) as con:
            groups = con.execute("SELECT * FROM groups_policy ORDER BY name").fetchall()
            profiles = con.execute("""SELECT n.call,group_concat(n.number, ' · ') AS phones,p.*
                FROM numbers n LEFT JOIN profiles p ON p.call=n.call GROUP BY n.call ORDER BY n.call""").fetchall()
            audit = con.execute(
                "SELECT datetime(at,'unixepoch'),action FROM journal ORDER BY id DESC LIMIT 100"
            ).fetchall()
            templates = dict(con.execute("SELECT * FROM mail_text"))
            factor, days = con.execute("SELECT otp!='',retention FROM security").fetchone()

        def day(value, offset=0):
            return datetime.fromtimestamp(value + offset, s.tz).date() if value is not None else ""

        return render_template(
            "management.html",
            **dict(
                groups=groups,
                profiles=profiles,
                audit=audit,
                templates=templates,
                subjects=SUBJECTS,
                factor=factor,
                days=days,
                day=day,
                preview=preview,
                data=data,
            ),
        )
