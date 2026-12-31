import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .operations import report
from .sip_status import read_status
from .system_status import connections


def monitor(s):
    file = s.state / "monitor.json"
    previous = {}
    if file.exists():
        if time.time() - file.stat().st_mtime < 300:
            return
        try:
            previous = json.loads(file.read_text())
        except ValueError:
            pass
    alerts = []
    disk = shutil.disk_usage(s.state).free // 2**20
    memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    ram = int(memory["MemAvailable"].split()[0]) // 1024
    cgroup = Path("/sys/fs/cgroup")
    if (cgroup / "memory.max").exists() and (limit := (cgroup / "memory.max").read_text().strip()).isdigit():
        ram = min(ram, (int(limit) - int((cgroup / "memory.current").read_text())) // 2**20)
    clock = subprocess.run(
        ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
        timeout=5,
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if disk < 512:
        alerts.append("Datenträger unter 512 MiB")
    if ram < 96:
        alerts.append("Arbeitsspeicher unter 96 MiB")
    if clock != "yes":
        alerts.append("Zeitsynchronisation prüfen")
    if read_status()[0] != "Registriert":
        alerts.append("SIP prüfen")
    for key, (status, _) in connections(s).items():
        if status != "Erreichbar":
            alerts.append(key + " · " + status)
    log = Path("/var/backups/sondercall-status")
    backups = "Externe Sicherung noch nicht bestätigt"
    if log.is_file():
        backups = log.read_text()[:1000]
        if time.time() - log.stat().st_mtime > 36 * 3600:
            alerts.append("Externe Sicherung überfällig")
    elif Path("/mnt/sondercall-backup").is_mount():
        alerts.append("Externe Sicherung fehlt")
    status = ", ".join(alerts) or "Alle Prüfungen erfolgreich"
    if alerts and previous.get("status") != status:
        report(s.state, "monitor")
    tmp = file.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            dict(
                at=datetime.now(s.tz).strftime("%d.%m. %H:%M"),
                status=status,
                resources=f"{disk} MiB Speicherplatz und {ram} MiB RAM frei",
                backups=backups,
            )
        )
    )
    tmp.replace(file)
