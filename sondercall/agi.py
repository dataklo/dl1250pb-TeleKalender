import hashlib
import re
import signal
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .activity import write as log_activity
from .booking import UTC, book, parse_date, parse_time
from .call_log import write as log_call
from .cancellation import CODE_BLOCK, cancel, find_booking
from .operations import report
from .settings import Settings
from .storage import Maintenance, active, admission, lock, normalize
from .voice import PromptVoice

SPOKEN_QSO = "Q S O ät D L eins zwei fünf null P B Punkt D E"
DENIED = ("Diese Rufnummer ist für die Reservierung nicht freigegeben. "
          f"Bitte wende dich per E-Mail an {SPOKEN_QSO}.")
MAINTENANCE = "Die Reservierung ist gerade wegen Wartungsarbeiten nicht verfügbar. Bitte rufe später erneut an."
BOOKING_BUSY = "Gerade gibt jemand eine Reservierung ein. Bitte rufe in ein paar Minuten erneut an."
MONTHS = "Januar Februar März April Mai Juni Juli August September Oktober November Dezember".split()
ALPHABET = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (
    "Alfa Bravo Charlie Delta Echo Foxtrott Golf Hotel India Juliett Kilo Lima Mike November "
    "Oscar Papa Quebec Romeo Sierra Tango Uniform Viktor Whisky X-Ray Yankee Zulu"
).split(), strict=True))
ALPHABET["/"] = "Schrägstrich"
BANDS = {"07": "70cm", "02": "2m",
         **{str(n): f"{n}m" for n in (10, 12, 15, 17, 20, 30, 40, 60, 80)}, "99": "QO100"}
MODES = {"1": "ssb", "2": "cw", "3": "fm", "4": "ft8", "5": "ft4",
         "6": "digi", "7": "SAT"}


def spoken_option(value):
    if value == "QO100":
        return "Q O hundert"
    if value.endswith("cm"):
        return value[:-2] + " Zentimeter"
    if value.endswith("m") and value[:-1].isdigit():
        return value[:-1] + " Meter"
    if value == "digi":
        return "Sonstige digitale Betriebsarten"
    return " ".join(value.upper())


def selection(digits, codes):
    if digits == "#":
        return None
    if digits not in codes:
        raise ValueError("Dieser Code ist nicht belegt. Bitte wähle einen vorgelesenen Code oder drücke Raute.")
    return codes[digits]


def menu(label, codes, digits):
    options = ". ".join(f"{' '.join(code)} für {spoken_option(value)}" for code, value in codes.items())
    instruction = "Gib eine Ziffer ein." if digits == 1 else "Gib zwei Ziffern ein."
    return f"Möchtest du {label} eintragen? {instruction} Raute zum Überspringen. {options}."


class Hangup(Exception):
    pass


class AGI:
    def __init__(self, settings, source=sys.stdin, sink=sys.stdout):
        self.settings = settings
        self.source = source
        self.sink = sink
        self.hung_up = False
        self.voice = PromptVoice()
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
        if self.hung_up:
            raise Hangup
        recording = self.settings.sounds / "recorded" / hashlib.sha256(message.encode()).hexdigest()
        if recording.with_suffix(".wav").is_file():
            return self.command(command.format(path=recording))
        with tempfile.TemporaryDirectory(dir=self.settings.sounds) as folder:
            path = Path(folder) / "prompt"
            self.voice.render(message, path.with_suffix(".wav"))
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
        return SPOKEN_QSO
    return value.replace("@", " ät ").replace(".", " Punkt ")


def contact_help(settings):
    details = ""
    if settings.calendar_web:
        details += " Der Kalender ist unter " + settings.calendar_web.replace("://", " Doppelpunkt Schrägstrich Schrägstrich ").replace(".", " Punkt ").replace("/", " Schrägstrich ") + " erreichbar."
    if settings.contact:
        details += " E-Mail: " + spoken_email(settings.contact) + "."
    return details or " Bitte prüfe den Kalender oder frage beim Betreiber nach."


def conversation(phone, settings, caller, reserve=book, now=lambda: datetime.now(UTC), *, release=None, presentation=None):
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

    def option(label, codes):
        digits = len(next(iter(codes)))
        return field(menu(label, codes, digits), digits, lambda value: selection(value, codes), skip=True)

    def clock(day, digits, minimum, message, inclusive=False):
        value = parse_time(day, digits, settings.tz)
        if value < minimum or (value == minimum and not inclusive):
            raise ValueError(message)
        return value

    # Asterisk reports 0 through 3 for presentation-allowed caller IDs.
    if presentation not in (None, "0", "1", "2", "3"):
        caller = ""
    try:
        number = normalize(caller, settings.country)
    except ValueError:
        number = None
    log_call(settings, number or "")

    try:
        with admission(settings, "calls"), ExitStack() as call_locks:
            if release is not None and release != (settings.root / "current/COMMIT").read_text().strip():
                raise Maintenance
            call = active(settings.db, number) if number else None
            if not call:
                phone.say(DENIED)
                return
            address = spoken_email(settings.contact or "qso@dl1250pb.de")
            intro = (f"Hallo {spell(call)}. Zum Eintragen neuer Aktivierungen unter deinem Rufzeichen "
                     f"drücke bitte die neun. Zum Absagen mit deinem Absagecode drücke die acht. "
                     f"Für Änderungen oder Absagen vor Beginn schreibe per E-Mail an {address}. "
                     f"Du darfst {spell(settings.special)} erst nutzen, wenn deine Bestätigung per E-Mail eingetroffen ist, "
                     "und nur während des in den Kalendern eingetragenen Zeitraums.")
            choice = field(intro, 1, entry_choice)
            if choice == "0":
                return
            if choice == "8":
                for _ in range(settings.attempts):
                    first = field("Gib die ersten drei Ziffern deines Absagecodes ein. Raute bricht ab.",
                                  CODE_BLOCK, code_block, skip=True)
                    if first == "#":
                        return
                    last = field("Gib jetzt die letzten drei Ziffern ein. Raute bricht ab.",
                                 CODE_BLOCK, code_block, skip=True)
                    if last == "#":
                        return
                    booking = find_booking(settings, number, call, first + last, now())
                    if booking is not None:
                        break
                    phone.say(f"Mit diesem Code ist keine Absage möglich. Bei Bedarf sende eine E-Mail an {address}.")
                else:
                    return
                start = datetime.fromtimestamp(booking["starts"], UTC)
                end = datetime.fromtimestamp(booking["ends"], UTC)
                confirmation_prompt = (f"Dein Termin von {spoken_time(start, settings.tz)} bis {spoken_time(end, settings.tz)}. "
                                       "Zum verbindlichen Absagen drücke eins. Zum Abbrechen drücke null.")
                if field(confirmation_prompt, 1, cancellation_confirmation) == "0":
                    phone.say("Der Termin bleibt bestehen.")
                elif not phone.hung_up:
                    result = cancel(settings, number, call, booking, now=now)
                    if result == "technical":
                        report(settings.state, "calendar_error")
                        log_activity(settings, "Telefonische Absage fehlgeschlagen")
                    if result == "cancelled":
                        log_activity(settings, "Reservierung telefonisch abgesagt")
                        phone.say("Dein Termin wurde abgesagt. Der Zeitraum ist wieder frei.")
                    else:
                        phone.say(f"Die Absage konnte nicht bestätigt werden. Bitte sende eine E-Mail an {address}.")
                return
            try:
                call_locks.enter_context(lock(settings.state, "booking-session", blocking=False))
            except BlockingIOError:
                log_activity(settings, "Weitere Buchung abgewiesen · Buchungstelefon belegt")
                phone.say(BOOKING_BUSY)
                return
            log_activity(settings, "Telefonische Reservierung begonnen")
            call_locks.callback(log_activity, settings, "Telefonische Eingabe beendet")
            phone.say(f"Wann möchtest du {spell(settings.special)} nutzen?")
            while True:
                first = field("Bitte gib das Startdatum sechsstellig ein: Tag, Monat, Jahr.", 6,
                              lambda digits: valid_day(digits, now().astimezone(settings.tz).date()))
                phone.say(spoken_date(first))
                start = field("Bitte gib die Startzeit vierstellig in Ortszeit ein.", 4,
                              lambda digits: clock(first, digits, now(), "Der Beginn liegt in der Vergangenheit.", True))
                last = field("Bitte gib das Enddatum sechsstellig ein: Tag, Monat, Jahr.", 6,
                             lambda digits: valid_day(digits, first))
                phone.say(spoken_date(last))
                end = field("Bitte gib die Endzeit vierstellig in Ortszeit ein.", 4,
                            lambda digits: clock(last, digits, start, "Das Ende muss nach dem Beginn liegen."))
                details = []
                while True:
                    band = option("das Band", BANDS)
                    mode = option("die Betriebsart", MODES)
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
                if result == "technical":
                    report(settings.state, "calendar_error")
                log_activity(settings, {
                    "success": "Reservierung bestätigt",
                    "collision": "Reservierung abgewiesen · Zeitraum belegt",
                    "technical": "Reservierung fehlgeschlagen",
                    "invalid": "Reservierung abgewiesen · Zeitraum ungültig",
                    "denied": "Reservierung abgewiesen · Freigabe fehlt",
                }[result])
                phone.say({
                    "success": ("Deine Reservierung wurde erfolgreich eingetragen. "
                                f"Du darfst {spell(settings.special)} erst nach Eingang der Bestätigung per E-Mail "
                                "und nur während des in den Kalendern eingetragenen Zeitraums nutzen."),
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
    if digit not in ("9", "8", "0"):
        raise ValueError("Bitte drücke neun für eine neue Aktivierung, acht zum Absagen oder null zum Auflegen.")
    return digit


def cancellation_confirmation(digit):
    if digit not in ("0", "1"):
        raise ValueError("Bitte drücke eins zum Absagen oder null zum Abbrechen.")
    return digit


def code_block(digits):
    if digits != "#" and (not digits.isascii() or not digits.isdecimal()):
        raise ValueError("Bitte gib drei Ziffern ein oder drücke Raute.")
    return digits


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
        conversation(phone, settings, phone.env.get("agi_callerid", ""), release=release,
                     presentation=phone.env.get("agi_callingpres"))
    except (Hangup, BrokenPipeError):
        pass
    except Exception:
        print("Telefonablauf technisch fehlgeschlagen.", file=sys.stderr)
        if not phone.hung_up:
            try:
                phone.say("Die Reservierung konnte nicht bestätigt werden." + contact_help(settings))
            except Exception:
                pass
    finally:
        phone.voice.close()


if __name__ == "__main__":
    main()
