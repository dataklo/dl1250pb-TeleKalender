import io
import json
import tarfile
import tempfile
from dataclasses import asdict
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .operator_settings import CONNECTION_FIELDS, OPERATION_FIELDS
from .sip_configuration import read_request, read_result
from .storage import db, lock, migrate

CONFIG_TABLES = {
    "admin": "id,password",
    "operator_settings": "name,value",
    "numbers": "number,call,active,note,modified,email",
}
SYSTEM_PATHS = (Path("/etc/sondercall"), Path("/etc/asterisk"))


def write_json(archive, name, value):
    archive.writestr(name, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def toml_value(value):
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def export_config(settings, *, system_paths=()):
    with lock(settings.state, "sip-request"), db(settings.db) as connection:
        connection.execute("BEGIN")
        tables = {table: connection.execute(f"SELECT {columns} FROM {table}").fetchall()
                  for table, columns in CONFIG_TABLES.items()}
        admin_data = {table: [list(row) for row in connection.execute(f"SELECT * FROM {table}")]
                      for table in ("groups_policy", "profiles", "mail_text")}
        admin_data["retention"] = connection.execute("SELECT retention FROM security").fetchone()[0]
        sip = read_request(settings.state)
        result = read_result() if sip else None

    base = {key: str(value) if isinstance(value, Path) else value for key, value in asdict(settings).items()}
    allowed = CONNECTION_FIELDS + OPERATION_FIELDS
    preferences = {row["name"]: json.loads(row["value"]) for row in tables["operator_settings"]
                   if row["name"] in allowed}
    output = io.BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("config.toml", "".join(f"{key} = {toml_value(value)}\n" for key, value in base.items()))
        write_json(archive, "einstellungen.json", {**base, **preferences})
        write_json(archive, "verwaltung.json", admin_data)
        write_json(archive, "rufnummern.json", [dict(row) for row in tables["numbers"]])
        if sip:
            write_json(archive, "sip-request.json", sip)
        with tempfile.TemporaryDirectory(prefix="sondercall-config-") as folder:
            database = Path(folder) / "configuration.sqlite3"
            migrate(database)
            with db(database) as connection:
                for table, rows in tables.items():
                    if rows:
                        marks = ",".join("?" for _ in rows[0])
                        connection.executemany(f"INSERT INTO {table}({CONFIG_TABLES[table]}) VALUES({marks})", rows)
            archive.write(database, database.name)
        if system_paths:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as system:
                for path in system_paths:
                    system.add(path, arcname=str(path).lstrip("/"))
            archive.writestr("system-config.tar.gz", data.getvalue())
        sip_state = "manual"
        if sip:
            sip_state = result["state"] if result and result["revision"] == sip["revision"] else "pending"
        write_json(archive, "export.json", {
            "format": "sondercall-config", "version": 1,
            "sip": sip_state,
            "system_files_included": bool(system_paths),
        })
    output.seek(0)
    return output
