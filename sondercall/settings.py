import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from zoneinfo import ZoneInfo


def callsign(value):
    value = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+(?:/[A-Z0-9]+)*", value) or len(value) > 24:
        raise ValueError("Ungültiges Rufzeichen.")
    return value


@dataclass
class Settings:
    state: Path = Path("/var/lib/sondercall")
    root: Path = Path("/opt/sondercall")
    backups: Path = Path("/var/backups/sondercall")
    secret: str = ""
    secure_cookie: bool = False
    zone: str = "Europe/Berlin"
    country: str = "+49"
    special: str = "DL1250PB"
    calendar: str = ""
    username: str = ""
    password: str = ""
    calendar_web: str = ""
    calendar_public: str = ""
    contact: str = "qso@dl1250pb.de"
    calendar_mail: str = "kalender-eintrag@dl1250pb.de"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    seconds: int = 12
    attempts: int = 3
    repository: str = ""
    branch: str = "main"
    drain_seconds: int = 180
    sounds: Path = Path("/var/lib/sondercall-audio")
    health_url: str = "http://127.0.0.1:8765/health"

    @property
    def tz(self):
        return ZoneInfo(self.zone)

    @property
    def db(self):
        return self.state / "state.sqlite3"

    def effective(self):
        from .operator_settings import load_preferences
        return replace(self, **load_preferences(self.db))

    @classmethod
    def load(cls, path="/etc/sondercall/config.toml", *, effective=True):
        with open(path, "rb") as stream:
            settings = cls(**tomllib.load(stream))
        for key in ("state", "root", "backups", "sounds"):
            setattr(settings, key, Path(getattr(settings, key)))
        from .notifications import email_address
        for key in ("contact", "calendar_mail", "smtp_from"):
            setattr(settings, key, email_address(getattr(settings, key)))
        if not 1 <= settings.smtp_port <= 65535:
            raise ValueError("Ungültiger SMTP-Port.")
        settings.special = callsign(settings.special)
        ZoneInfo(settings.zone)
        if settings.seconds < 1 or settings.attempts < 1 or settings.drain_seconds < 1:
            raise ValueError("Zeitlimits und Versuche müssen positiv sein.")
        return settings.effective() if effective else settings
