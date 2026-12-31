import csv
import io
import json
import os
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

from flask import abort, flash, redirect, render_template, request, send_file, url_for

from .activity import recent
from .cancellation import cancel
from .sip_status import read_status
from .storage import admission, db


def export(rows, fmt):
    stream = io.BytesIO()
    if fmt == "csv":
        buf = io.StringIO()
        csv.writer(buf, delimiter=";").writerows(rows)
        stream.write(buf.getvalue().encode("utf-8-sig"))
    elif fmt == "xlsx":
        from openpyxl import Workbook

        wb = Workbook()
        for row in rows:
            wb.active.append(row)
        for col in "ABC":
            wb.active.column_dimensions[col].width = 32
        wb.save(stream)
    elif fmt == "pdf":
        from fpdf import FPDF

        doc = FPDF()
        doc.add_page()
        doc.set_font("Helvetica", size=11)
        for row in rows:
            doc.multi_cell(0, 7, "    |    ".join(map(str, row)), new_x="LMARGIN")
        stream.write(doc.output())
    else:
        abort(400)
    stream.seek(0)
    return send_file(stream, as_attachment=True, download_name="Reservierungen." + fmt)


def active_calls(s):
    try:
        info = (s.state / "calls.lock").stat()
        device = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        count = 0
        for line in Path("/proc/locks").read_text().splitlines():
            fields = line.split()
            if fields[1:4] == ["FLOCK", "ADVISORY", "READ"]:
                major, minor, inode = fields[5].split(":")
                count += (int(major, 16), int(minor, 16), int(inode)) == device
        return count
    except (OSError, ValueError, IndexError):
        return None


def register_dashboard(app, settings, password_valid):
    @app.get("/diagnose.zip")
    def diagnostics():
        from .system_status import services

        s = settings()
        stream = io.BytesIO()
        with db(s.db) as con:
            lines = [
                "Schema " + str(con.execute("PRAGMA user_version").fetchone()[0]),
                "SIP " + read_status()[0],
                "Version " + (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip(),
            ]
            lines.extend(label + " · " + state for label, state in services())
            lines.extend(
                state + " · " + str(n)
                for state, n in con.execute("SELECT state,count(*) FROM notifications GROUP BY state")
            )
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("system.txt", "\n".join(lines))
        stream.seek(0)
        return send_file(stream, as_attachment=True, download_name="diagnose.zip")

    @app.get("/einrichtung")
    def setup():
        steps = [
            ("SIP-Zugang einrichten und Registrierung prüfen.", "settings_page"),
            ("Nextcloud und SMTP eintragen.", "settings_page"),
            ("Verbindungen prüfen und Fehlermeldungen beheben.", "status"),
            ("Erste Telefonnummer mit Rufzeichen und Mailadresse freischalten.", "index"),
            ("Zweiten Faktor einrichten und Testanruf durchführen.", "management"),
        ]
        return render_template(
            "setup.html", steps=steps, step=max(1, min(len(steps), request.args.get("step", 1, type=int)))
        )

    @app.get("/dashboard")
    def dashboard():
        s = settings()
        now = datetime.now(s.tz)
        year = request.args.get("year", now.year, type=int)
        month = request.args.get("month", 0, type=int)
        if not (2000 <= year <= 2100 and 0 <= month <= 12):
            abort(400)
        begin = datetime(year, month or 1, 1, tzinfo=s.tz)
        until = datetime(year + 1, 1, 1, tzinfo=s.tz) if month in (0, 12) else begin.replace(month=month + 1)
        window = (begin.timestamp(), until.timestamp())
        q = request.args.get("q", "").strip().upper()
        with db(s.db) as con:
            upcoming = con.execute(
                """SELECT r.*, b.nonce FROM reservations r LEFT JOIN telephone_bookings b
              ON r.uid=b.uid AND b.cancelled=0 WHERE r.cancelled=0 AND r.ends>?
              AND (instr(r.call,?) OR instr(upper(r.uid),?)) ORDER BY starts LIMIT 100""",
                (now.timestamp(), q, q),
            ).fetchall()
            items = con.execute(
                "SELECT * FROM reservations WHERE cancelled=0 AND starts>=? AND starts<? ORDER BY starts",
                window,
            ).fetchall()
            occupancy = con.execute(
                "SELECT starts,ends FROM reservations WHERE cancelled=0 AND starts<? AND ends>?",
                window[::-1],
            ).fetchall()
            outcomes = dict(
                con.execute(
                    "SELECT result,count(*) FROM outcomes WHERE at>=? AND at<? GROUP BY result", window
                )
            )
            users = con.execute("SELECT count(DISTINCT call) FROM numbers WHERE active=1").fetchone()[0]
        charts = {
            "Monat": Counter({f"{m:02}": 0 for m in range(1, 13)}),
            "Stunden pro Wochentag": Counter(dict.fromkeys("Mo Di Mi Do Fr Sa So".split(), 0)),
            "Stunden nach Uhrzeit": Counter({f"{h:02} Uhr":0 for h in range(24)}),
            "Band": Counter(),
            "Betriebsart": Counter(),
        }

        def local(ts):
            return datetime.fromtimestamp(ts, s.tz)

        hours = 0
        for item in items:
            start = local(item["starts"])
            hours += (item["ends"] - item["starts"]) / 3600
            charts["Monat"][start.strftime("%m")] += 1
            for line in item["details"].splitlines():
                for word in line.split():
                    charts["Band" if word[0].isdigit() or word == "QO100" else "Betriebsart"][word] += 1
        weekdays = charts["Stunden pro Wochentag"]
        hours_of_day = charts["Stunden nach Uhrzeit"]
        labels = list(weekdays)
        for low,high in occupancy:
            cursor = max(low,window[0])
            limit = min(high,window[1])
            while cursor < limit:
                stamp = local(cursor)
                stop = min(limit, cursor + 3600 - stamp.minute*60 - stamp.second)
                weekdays[labels[stamp.weekday()]] += stop-cursor
                hours_of_day[stamp.strftime("%H Uhr")] += stop-cursor
                cursor = stop
        for counts in (weekdays,hours_of_day):
            for key in counts:
                counts[key] = round(counts[key]/3600,2)
        metrics = {
            "Reservierungen": len(items),
            "Reservierte Stunden": round(hours, 2),
            "Rufzeichen": len({r["call"] for r in items}),
            "Erfolgreiche Anrufe": outcomes.get("success", 0),
            "Ohne Buchung": sum(outcomes.values()) - outcomes.get("success", 0),
        }
        if fmt := request.args.get("format"):
            rows = [(s.special, year, month or "Gesamtjahr"), *metrics.items()]
            rows.extend(
                (name, key, value) for name, series in charts.items() for key, value in series.items()
            )
            rows.extend(
                (r["call"], local(r["starts"]).isoformat(), local(r["ends"]).isoformat()) for r in items
            )
            return export(rows, fmt)
        try:
            monitor_file = s.state / "monitor.json"
            health = json.loads(monitor_file.read_text())
            if now.timestamp() - monitor_file.stat().st_mtime > 900:
                health["status"] = "Prüfung überfällig. Mail-Timer unter Status prüfen."
        except (OSError, ValueError):
            health = {}
        return render_template(
            "dashboard.html",
            metrics=metrics,
            charts=charts,
            year=year,
            month=month,
            upcoming=upcoming,
            q=q,
            local=local,
            users=users,
            active_count=active_calls(s),
            activity=recent(s),
            sip=read_status(),
            health=health,
        )

    @app.post("/termin")
    def appointment():
        s = settings()
        f = request.form
        if not password_valid(f["password"]):
            abort(403)
        with admission(s, "admin"):
            with db(s.db) as con:
                row = con.execute(
                    "SELECT * FROM telephone_bookings WHERE uid=? AND nonce=? AND cancelled=0",
                    (f["uid"], f["nonce"]),
                ).fetchone()
            if not row:
                abort(409)
            if f["action"] == "cancel" and f.get("confirmed"):
                ok = cancel(s, row["number"], row["call"], row, operator=True) == "cancelled"
            elif f["action"] == "edit":
                from .revision import revise

                ok = revise(s, row, f["start"], f["end"])
            else:
                abort(400)
            with db(s.db) as con:
                con.execute(
                    "INSERT INTO journal(action) VALUES(?)",
                    (f["action"] + " · " + row["call"] + (" · OK" if ok else " · unbestätigt"),),
                )
            flash(
                "Termin aktualisiert."
                if ok
                else "Änderung nicht bestätigt. Bitte Nextcloud und Freigabe prüfen."
            )
        return redirect(url_for("dashboard"))
