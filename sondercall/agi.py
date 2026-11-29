import hashlib
import re
import signal
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .booking import UTC, book, parse_date, parse_time
from .settings import Settings
from .storage import Maintenance, active, admission, normalize

DENIED = "Diese Rufnummer ist für die Reservierung nicht freigegeben."
MAINTENANCE = "Die Reservierung ist gerade wegen Wartungsarbeiten nicht verfügbar. Bitte rufe später erneut an."
MONTHS = "Januar Februar März April Mai Juni Juli August September Oktober November Dezember".split()
ALPHABET = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (
    "Alfa Bravo Charlie Delta Echo Foxtrott Golf Hotel India Juliett Kilo Lima Mike November "
    "Oscar Papa Quebec Romeo Sierra Tango Uniform Viktor Whisky X-Ray Yankee Zulu"
).split(), strict=True))
ALPHABET["/"] = "Schrägstrich"
BANDS = {"07": "70cm", "02": "2m",
         **{str(n): f"{n}m" for n in (10, 12, 15, 17, 20, 30, 40, 60, 80)}, "99": "QO100"}
MODES = {"01": "ssb", "02": "cw", "03": "fm", "04": "ft8", "05": "ft4",
         "06": "digi", "07": "SAT"}


def spoken_option(value):
    if value == "QO100":
        return "Q O hundert"
    if value.endswith("cm"):
        return value[:-2] + " Zentimeter"
    if value.endswith("m") and value[:-1].isdigit():
        return value[:-1] + " Meter"
    if value == "digi":
        return "Digital"
    return " ".join(value.upper())


def selection(digits, codes):
    if digits == "#":
        return None
    if digits not in codes:
        raise ValueError("Dieser Code ist nicht belegt. Bitte wähle einen vorgelesenen Code oder drücke Raute.")
    return codes[digits]


def menu(label, codes):
    options = ". ".join(f"{' '.join(code)} für {spoken_option(value)}" for code, value in codes.items())
    return f"Möchtest du {label} eintragen? Gib zwei Ziffern ein. Raute zum Überspringen. {options}."


class Hangup(Exception):
    pass


class AGI:
    def __init__(self, settings, source=sys.stdin, sink=sys.stdout):
        self.settings = settings
        self.source = source
        self.sink = sink
        self.hung_up = False
        self.env = {}
        while line := source.readline().strip():
            key, sep, value = line.partition(": ")
            if sep:
                self.env[key] = value

    def hangup(self, *_):
        self.hung_up = True

    def command(self, line):
        if self.hung_up:
            raise Hangup
        print(line, file=self.sink, flush=True)
        response = self.source.readline().strip()
        match = re.fullmatch(r"200 result=([0-9*#]*)(?: (.*))?", response)
        if not match or self.hung_up:
            raise Hangup
        if match[2] == "(timeout)":
            return ""
        return match[1] or "#"

    def audio(self, message, command):
        recording = self.settings.sounds / "recorded" / hashlib.sha256(message.encode()).hexdigest()
        if recording.with_suffix(".wav").is_file():
            return self.command(command.format(path=recording))
        with tempfile.TemporaryDirectory(dir=self.settings.sounds) as folder:
            path = Path(folder) / "prompt"
            wav = subprocess.run(
                ["espeak-ng", "-v", "de", "-s", "145", "--stdin", "--stdout"],
                input=message.encode(), capture_output=True, timeout=10, check=True,
            )
            subprocess.run(
                ["sox", "-t", "wav", "-", "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer",
                 "-t", "wav", str(path) + ".wav"],
                input=wav.stdout, capture_output=True, timeout=10, check=True,
            )
            return self.command(command.format(path=path))

    def say(self, message):
        self.audio(message, 'STREAM FILE "{path}" ""')

    def digits(self, prompt, size):
        return self.audio(prompt, f'GET DATA "{{path}}" {self.settings.seconds * 1000} {size}')


def spell(call):
    return ", ".join(ALPHABET.get(char, char) for char in call)


def spoken_date(day):
    return f"{day.day}. {MONTHS[day.month-1]} {day.year}"


def spoken_time(value, zone):
    local = value.astimezone(zone)
    return f"{spoken_date(local.date())}, {local.hour} Uhr {local.minute:02d}"


def spoken_email(value):
    if value == "qso@dl1250pb.de":
        return "Q S O ät D L eins zwei fünf null P B Punkt D E"
    return value.replace("@", " ät ").replace(".", " Punkt ")


def contact_help(settings):
    details = ""
    if settings.calendar_web:
        details += " Der Kalender ist unter " + settings.calendar_web.replace("://", " Doppelpunkt Schrägstrich Schrägstrich ").replace(".", " Punkt ").replace("/", " Schrägstrich ") + " erreichbar."
    if settings.contact:
        details += " E-Mail: " + spoken_email(settings.contact) + "."
    return details or " Bitte prüfe den Kalender oder frage beim Betreiber nach."


def conversation(phone, settings, caller, reserve=book, now=lambda: datetime.now(UTC), *, release=None):
    def field(prompt, size, validate, *, skip=False):
        for _ in range(settings.attempts):
            digits = phone.digits(prompt, size)
            if len(digits) != size and not (skip and digits == "#"):
                phone.say("Die Eingabe war unvollständig oder die Eingabezeit ist abgelaufen.")
                continue
            try:
                return validate(digits)
            except ValueError as error:
                phone.say(str(error))
        raise Hangup

    def clock(day, digits, minimum, message, inclusive=False):
        value = parse_time(day, digits, settings.tz)
        if value < minimum or (value == minimum and not inclusive):
            raise ValueError(message)
        return value

    try:
        with admission(settings, "calls"):
            if release is not None and release != (settings.root / "current/COMMIT").read_text().strip():
                raise Maintenance
            try:
                number = normalize(caller, settings.country)
            except ValueError:
                number = None
            call = active(settings.db, number) if number else None
            if not call:
                phone.say(DENIED)
                return
            address = spoken_email(settings.contact or "qso@dl1250pb.de")
            intro = (f"Hallo {spell(call)}. Zum Eintragen neuer Aktivierungen unter deinem Rufzeichen "
                     f"drücke bitte die neun. Wenn du eine Aktivierung ändern oder löschen willst, "
                     f"schick bitte eine E-Mail an {address}. "
                     f"Du darfst {spell(settings.special)} erst nutzen, wenn deine Bestätigung per E-Mail eingetroffen ist.")
            if field(intro, 1, entry_choice) == "0":
                return
            phone.say(f"Wann möchtest du {spell(settings.special)} nutzen?")
            while True:
                first = field("Bitte gib das Startdatum sechsstellig ein: Tag, Monat, Jahr.", 6,
                              lambda digits: valid_day(digits, now().astimezone(settings.tz).date()))
                phone.say(spoken_date(first))
                start = field("Bitte gib die Startzeit vierstellig in Küchenzeit ein.", 4,
                              lambda digits: clock(first, digits, now(), "Der Beginn liegt in der Vergangenheit.", True))
                last = field("Bitte gib das Enddatum sechsstellig ein: Tag, Monat, Jahr.", 6,
                             lambda digits: valid_day(digits, first))
                phone.say(spoken_date(last))
                end = field("Bitte gib die Endzeit vierstellig in Küchenzeit ein.", 4,
                            lambda digits: clock(last, digits, start, "Das Ende muss nach dem Beginn liegen."))
                details = []
                while True:
                    band = field(menu("das Band", BANDS), 2, lambda digits: selection(digits, BANDS), skip=True)
                    mode = field(menu("die Betriebsart", MODES), 2, lambda digits: selection(digits, MODES), skip=True)
                    if not band and not mode:
                        break
                    pair = ", ".join(value for value in (band, mode) if value)
                    if pair not in details:
                        details.append(pair)
                    if field("Weitere Band- und Betriebsart-Angabe mit eins. Weiter mit Raute.", 1,
                             additional, skip=True) == "#":
                        break
                phone.say(f"{spell(call)}. Von {spoken_time(start, settings.tz)} bis {spoken_time(end, settings.tz)}.")
                if details:
                    phone.say(". ".join(", ".join(spoken_option(value) for value in pair.split(", "))
                                        for pair in details))
                choice = field("Zum verbindlichen Reservieren drücke 1. Zur erneuten Eingabe drücke 2. Zum Abbrechen drücke 0.", 1, confirmation)
                if choice == "2":
                    continue
                if choice == "0" or phone.hung_up:
                    return
                result = reserve(settings, number, call, start, end, details=tuple(details))
                phone.say({
                    "success": ("Deine Reservierung wurde erfolgreich eingetragen. "
                                f"Du darfst {spell(settings.special)} erst nutzen, wenn deine Bestätigung per E-Mail eingetroffen ist."),
                    "collision": "Dieser Zeitraum überschneidet sich mit einer vorhandenen Reservierung." + contact_help(settings),
                    "technical": "Die Reservierung konnte nicht bestätigt werden." + contact_help(settings),
                    "invalid": "Der Beginn liegt inzwischen in der Vergangenheit. Bitte rufe für eine neue Eingabe erneut an.",
                    "denied": DENIED,
                }[result])
                return
    except Maintenance:
        phone.say(MAINTENANCE)


def valid_day(digits, minimum):
    day = parse_date(digits)
    if day < minimum:
        raise ValueError("Das Datum ist zu früh. Bitte wähle ein anderes Datum.")
    return day


def entry_choice(digit):
    if digit not in ("9", "0"):
        raise ValueError("Bitte drücke neun für eine neue Aktivierung oder null zum Auflegen.")
    return digit


def additional(digit):
    if digit not in ("1", "#"):
        raise ValueError("Bitte drücke 1 für eine weitere Angabe oder Raute zum Fortfahren.")
    return digit


def confirmation(digit):
    if digit not in ("0", "1", "2"):
        raise ValueError("Bitte drücke 0, 1 oder 2.")
    return digit


def main():
    settings = Settings.load()
    phone = AGI(settings)
    signal.signal(signal.SIGHUP, phone.hangup)
    try:
        commit = Path(__file__).resolve().parents[1] / "COMMIT"
        release = commit.read_text().strip() if commit.is_file() else None
        conversation(phone, settings, phone.env.get("agi_callerid", ""), release=release)
    except (Hangup, BrokenPipeError):
        pass
    except Exception:
        print("Telefonablauf technisch fehlgeschlagen.", file=sys.stderr)
        if not phone.hung_up:
            try:
                phone.say("Die Reservierung konnte nicht bestätigt werden." + contact_help(settings))
            except Exception:
                pass


if __name__ == "__main__":
    main()
