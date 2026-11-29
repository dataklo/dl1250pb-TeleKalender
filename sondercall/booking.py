import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

import caldav
import recurring_ical_events
from icalendar import Calendar, Event
from lxml import etree

from .notifications import enqueue
from .storage import active, lock

UTC = timezone.utc
logging.getLogger("caldav").setLevel(logging.CRITICAL)


class CalendarError(Exception):
    pass


def parse_date(digits):
    if len(digits) != 6 or not digits.isascii() or not digits.isdecimal():
        raise ValueError("Bitte ein gültiges Datum mit sechs Ziffern eingeben.")
    try:
        return date(2000 + int(digits[4:]), int(digits[2:4]), int(digits[:2]))
    except ValueError:
        raise ValueError("Dieses Datum gibt es nicht.") from None


def localize(value, zone):
    candidates = {
        guess.astimezone(UTC)
        for fold in (0, 1)
        if (guess := value.replace(tzinfo=zone, fold=fold)).astimezone(UTC)
        .astimezone(zone).replace(tzinfo=None) == value
    }
    if len(candidates) != 1:
        raise ValueError("Diese Uhrzeit ist wegen der Zeitumstellung nicht eindeutig oder existiert nicht.")
    return candidates.pop()


def parse_time(day, digits, zone):
    if len(digits) != 4 or not digits.isascii() or not digits.isdecimal():
        raise ValueError("Bitte eine Uhrzeit mit vier Ziffern eingeben.")
    try:
        clock = time(int(digits[:2]), int(digits[2:]))
    except ValueError:
        raise ValueError("Diese Uhrzeit gibt es nicht.") from None
    return localize(datetime.combine(day, clock), zone)


def instant(value, zone):
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else localize(value, zone)
    if isinstance(value, date):
        return localize(datetime.combine(value, time.min), zone)
    raise ValueError("Unbekannter Kalendertyp.")


def bounds(event, zone):
    start = event.decoded("DTSTART")
    end = event.decoded("DTEND", None)
    duration = event.decoded("DURATION", None)
    if end is not None and duration is not None:
        raise ValueError("DTEND und DURATION sind gleichzeitig gesetzt.")
    if end is None:
        default = timedelta(0) if isinstance(start, datetime) else timedelta(days=1)
        if not isinstance(start, datetime) and duration is not None and (duration.seconds or duration.microseconds):
            raise ValueError("Ganztägige Dauer muss aus ganzen Tagen bestehen.")
        end = start + (duration if duration is not None else default)
    if isinstance(start, datetime) != isinstance(end, datetime):
        raise ValueError("Unterschiedliche Kalendertypen für Start und Ende.")
    low, high = instant(start, zone), instant(end, zone)
    if high < low:
        raise ValueError("Ungültiges Terminintervall.")
    return low, high


def events(payload):
    calendar = Calendar.from_ical(payload)
    if not isinstance(calendar, Calendar):
        raise ValueError("Keine Kalenderantwort.")
    components = calendar.walk("VEVENT")
    if not components:
        raise ValueError("Kalenderressource ohne VEVENT.")
    for event in components:
        if event.errors or not event.get("UID"):
            raise ValueError("Ungültiger Kalendereintrag.")
        for field in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            prop = event.get(field)
            if prop is not None and prop.params.get("TZID") and getattr(prop.dt, "tzinfo", None) is None:
                raise ValueError("Unbekannte Kalenderzeitzone.")
    return calendar, components


def overlaps(payload, start, end, zone):
    calendar, components = events(payload)
    for event in components:
        if event.get("STATUS") != "CANCELLED":
            bounds(event, zone)
        elif "DTSTART" not in event:
            recurrence = event.get("RECURRENCE-ID")
            if recurrence is None:
                calendar.subcomponents.remove(event)
            else:
                # Keep the cancellation attached to the original occurrence.
                event.add("DTSTART", recurrence.dt)
    padding = timedelta(days=2)
    # Widen recurrence expansion for floating and all-day events, then compare in UTC.
    occurrences = recurring_ical_events.of(calendar, keep_recurrence_attributes=True).between(
        start - padding, end + padding
    )
    for event in occurrences:
        if event.get("STATUS") != "CANCELLED":
            low, high = bounds(event, zone)
            if low < high and low < end and start < high:
                return True
    return False


class CalDAVStore:
    def __init__(self, settings, *, timeout=15):
        url = urlsplit(settings.calendar)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise CalendarError
        self.url = settings.calendar.rstrip("/") + "/"
        self.client = caldav.DAVClient(
            url=self.url, username=settings.username, password=settings.password,
            timeout=timeout, enable_rfc6764=False, ssl_verify_cert=True, rate_limit_handle=False,
        )

    def query(self, start, end):
        dav, cal = "{DAV:}", "{urn:ietf:params:xml:ns:caldav}"
        report = etree.Element(cal + "calendar-query", nsmap={"d": "DAV:", "c": cal[1:-1]})
        prop = etree.SubElement(report, dav + "prop")
        etree.SubElement(prop, cal + "calendar-data")
        criteria = etree.SubElement(report, cal + "filter")
        scope = etree.SubElement(criteria, cal + "comp-filter", name="VCALENDAR")
        scope = etree.SubElement(scope, cal + "comp-filter", name="VEVENT")
        padding = timedelta(days=2)
        etree.SubElement(scope, cal + "time-range", start=(start-padding).strftime("%Y%m%dT%H%M%SZ"),
                         end=(end+padding).strftime("%Y%m%dT%H%M%SZ"))
        response = self.client.report(self.url, etree.tostring(report, encoding="unicode"), depth=1)
        if response.status != 207 or response.tree is None or response.tree.tag != dav + "multistatus":
            raise CalendarError
        items = []
        for entry in response.tree:
            if entry.tag == dav + "responsedescription":
                continue
            if entry.tag != dav + "response" or not entry.findtext(dav + "href"):
                raise CalendarError
            data = []
            for propstat in entry.findall(dav + "propstat"):
                status = propstat.findtext(dav + "status", "").split()
                if len(status) < 2 or status[1] != "200":
                    raise CalendarError
                data.extend(propstat.findall(f"{dav}prop/{cal}calendar-data"))
            if len(data) != 1 or not data[0].text or entry.find(dav + "status") is not None:
                raise CalendarError
            items.append(data[0].text)
        return items

    def read(self, uid):
        response = self.client.request(self.url + uid + ".ics", "GET")
        if response.status == 404:
            return None
        if response.status != 200:
            raise CalendarError
        return response.raw

    def create(self, uid, payload):
        response = self.client.put(self.url + uid + ".ics", payload.decode(), {"If-None-Match": "*", "Content-Type": "text/calendar; charset=utf-8"})
        if response.status not in (201, 204):
            raise CalendarError


def book(settings, number, call, start, end, store_factory=CalDAVStore, now=None, *, details=()):
    now = now or (lambda: datetime.now(UTC))
    title = call
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sondercall:{settings.special}:{call}:{start.isoformat()}:{end.isoformat()}"))
    marker = "Telefonische Reservierung"
    description = " / ".join(details) + "\n" + marker if details else marker

    def identical(payload):
        if payload is None:
            return False
        _, components = events(payload)
        if len(components) != 1:
            raise CalendarError
        event = components[0]
        if (str(event["UID"]) == uid and str(event.get("SUMMARY")) == title
                and str(event.get("DESCRIPTION", "")).splitlines()[-1:] == [marker]
                and event.get("STATUS") == "CONFIRMED"
                and not any(key in event for key in ("RRULE", "RDATE", "RECURRENCE-ID"))
                and bounds(event, settings.tz) == (start, end)):
            return True
        raise CalendarError

    try:
        with lock(settings.state, "booking"):
            if active(settings.db, number) != call:
                return "denied"
            if end <= start:
                return "invalid"
            store = store_factory(settings)
            if identical(store.read(uid)):
                return "success"
            if start < now():
                return "invalid"
            conflict = False
            for payload in store.query(start, end):
                conflict |= overlaps(payload, start, end, settings.tz)
            if conflict:
                return "collision"
            item = Event()
            for key, value in {
                "uid": uid, "summary": title, "description": description, "status": "CONFIRMED",
                "dtstart": start, "dtend": end, "dtstamp": now(), "created": now(),
            }.items():
                item.add(key, value)
            calendar = Calendar()
            calendar.add("prodid", "-//DL1250PB//Sondercall//DE")
            calendar.add("version", "2.0")
            calendar.add_component(item)
            if active(settings.db, number) != call:
                return "denied"
            if start < now():
                return "invalid"
            enqueue(settings, uid, number, title, int(start.timestamp()), int(end.timestamp()), int(now().timestamp()))
            if start < now():
                return "invalid"
            try:
                store.create(uid, calendar.to_ical())
            except Exception:
                # A timeout may occur after persistence. Never retry the write here.
                pass
            return "success" if identical(store.read(uid)) else "technical"
    except Exception:
        return "technical"
