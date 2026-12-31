import logging
import re
import ssl
import uuid
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

import caldav
import recurring_ical_events
from caldav.lib import error as dav_error
from icalendar import Calendar, Event
from icalendar.parser.ical.calendar import CalendarIcalParser
from lxml import etree
from niquests import exceptions as http_error

from .calendar_diagnostics import REASONS, remember_failure
from .notifications import enqueue
from .storage import ERROR_MAINTENANCE, Maintenance, active, lock, db, permitted

UTC = timezone.utc
log = logging.getLogger(__name__)
logging.getLogger("caldav").setLevel(logging.CRITICAL)
BOOKING_PROPERTY = "X-DL1250PB-BOOKING"
LEGACY_BOOKING_MARKER = "Telefonische Reservierung"
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
DURATION = re.compile(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
EXPANSION_DURATION = "X-DL1250PB-EXPANSION-DURATION"


class _CalendarParser(CalendarIcalParser):
    def handle_property(self, name, params, value, line):
        super().handle_property(name, params, value, line)
        if name == "DURATION" and isinstance(self.component, Event):
            # icalendar normalizes PT24H and P1D to the same timedelta.
            self.component.original_duration = value


class _ParsedCalendar(Calendar):
    @classmethod
    def _get_ical_parser(cls, data):
        return _CalendarParser(data, cls._get_component_factory(), cls.types_factory)


class CalendarError(Exception):
    def __init__(self, reason="response"):
        self.reason = reason if isinstance(reason, str) and reason in REASONS else "unknown"
        super().__init__(self.reason)


def calendar_http_reason(status, fallback="response"):
    if status == 401:
        return "authentication"
    if status == 403:
        return "permissions"
    if status in (404, 410):
        return "not_found"
    if status in (301, 302, 303, 307, 308):
        return "redirect"
    if status in (408, 504):
        return "timeout"
    if status in (502, 503):
        return "network"
    return fallback if fallback in REASONS else "unknown"


def calendar_reason(error):
    if isinstance(error, CalendarError):
        return error.reason
    if isinstance(error, (ssl.SSLError, http_error.SSLError)):
        return "tls"
    if isinstance(error, (TimeoutError, http_error.Timeout)):
        return "timeout"
    if isinstance(error, (http_error.InvalidURL, http_error.InvalidSchema, http_error.MissingSchema)):
        return "config"
    if isinstance(error, (OSError, http_error.ConnectionError)):
        return "network"
    if isinstance(error, dav_error.AuthorizationError):
        return calendar_http_reason(error.status, "authentication")
    if isinstance(error, dav_error.DAVError):
        return calendar_http_reason(error.status)
    if isinstance(error, (ValueError, KeyError, etree.XMLSyntaxError)):
        return "response"
    return "unknown"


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


def duration_end(start, raw, zone):
    match = DURATION.fullmatch(raw)
    if not match or not any(match.groups()):
        raise ValueError("Ungültige Kalenderdauer.")
    weeks, days, hours, minutes, seconds = (int(value or 0) for value in match.groups())
    elapsed = timedelta(hours=hours, minutes=minutes, seconds=seconds)
    if not isinstance(start, datetime) and (hours or minutes or seconds):
        raise ValueError("Ganztägige Dauer muss aus ganzen Tagen bestehen.")
    # Apply nominal calendar days before advancing by the exact elapsed time.
    nominal_end = start + timedelta(weeks=weeks, days=days) if weeks or days else start
    return instant(nominal_end, zone) + elapsed


def bounds(event, zone, *, expanded=False):
    start = event.decoded("DTSTART")
    end = event.decoded("DTEND", None)
    duration = event.decoded("DURATION", None)
    if end is not None and duration is not None:
        raise ValueError("DTEND und DURATION sind gleichzeitig gesetzt.")
    raw_duration = getattr(event, "original_duration", None)
    if expanded:
        raw_duration = event.get(EXPANSION_DURATION)
    if expanded and raw_duration:
        # RDATE periods carry their own end and take precedence over DURATION.
        if any(period_end is not None and instant(period_start, zone) == instant(start, zone)
               for period_start, period_end in event.rdates):
            raw_duration = None
    if raw_duration:
        return instant(start, zone), duration_end(start, raw_duration, zone)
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
    calendar = _ParsedCalendar.from_ical(payload)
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


def busy_intervals(payload, start, end, zone):
    calendar, components = events(payload)
    for event in components:
        event.pop(EXPANSION_DURATION, None)
        if raw_duration := getattr(event, "original_duration", None):
            event.add(EXPANSION_DURATION, raw_duration)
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
            low, high = bounds(event, zone, expanded=True)
            if low < high and low < end and start < high:
                yield low, high


def overlaps(payload, start, end, zone):
    return any(busy_intervals(payload, start, end, zone))


def alternative(settings, start, end, now, store_factory=None):
    """Find a same-duration gap within the following day. Only book commits it."""
    minute = timedelta(minutes=1)
    duration = end - start
    limit = start + timedelta(days=1)
    candidate = max(start + minute, now)
    if candidate.second or candidate.microsecond:
        candidate = candidate.replace(second=0, microsecond=0) + minute
    if candidate > limit:
        return None
    store = (store_factory or CalDAVStore)(settings)
    until = limit + duration
    busy = sorted(interval for payload in store.query(candidate, until)
                  for interval in busy_intervals(payload, candidate, until, settings.tz))
    index = 0
    while candidate <= limit:
        while index < len(busy) and busy[index][1] <= candidate:
            index += 1
        if index < len(busy) and busy[index][0] < candidate + duration:
            candidate = busy[index][1]
            if candidate.second or candidate.microsecond:
                candidate = candidate.replace(second=0, microsecond=0) + minute
            continue
        try:
            for point in (candidate, candidate + duration):
                localize(point.astimezone(settings.tz).replace(tzinfo=None), settings.tz)
        except ValueError:
            candidate += minute
            continue
        return candidate, candidate + duration
    return None


class _CalendarClient(caldav.DAVClient):
    @staticmethod
    def _follows_redirects(method):
        # Apply caldav's same-origin checks also to GET, which niquests would redirect itself.
        return False

    def _redirect_target(self, method, url, status, headers):
        if method not in ("GET", "REPORT", "PROPFIND"):
            return None
        if method == "GET" and status == 303:
            status = 302
        target = super()._redirect_target(method, url, status, headers)
        if target is not None:
            parsed = urlsplit(str(target))
            if parsed.scheme != "https" or parsed.username is not None or parsed.query or parsed.fragment:
                return None
        return target


class CalDAVStore:
    def __init__(self, settings, *, timeout=15):
        configured_url = settings.calendar.strip()
        try:
            url = urlsplit(configured_url)
            port = url.port
        except ValueError:
            raise CalendarError("config") from None
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or not url.path.strip("/") or port == 0
            or any(char.isspace() or ord(char) < 32 for char in configured_url)
            or bool(settings.username) != bool(settings.password)
        ):
            raise CalendarError("config")
        self.configured_url = self.url = url._replace(path=url.path.rstrip("/") + "/").geturl()
        # Nextcloud app passwords use Basic auth, including behind proxies that redirect
        # requests missing credentials instead of returning an authentication challenge.
        self.client = _CalendarClient(
            url=self.url, username=settings.username or None, password=settings.password or None,
            auth_type="basic" if settings.username else None,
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
        if response.status != 207:
            raise CalendarError(calendar_http_reason(response.status))
        if response.tree is None or response.tree.tag != dav + "multistatus":
            raise CalendarError
        items = []
        for entry in response.tree:
            if entry.tag == dav + "responsedescription":
                continue
            if entry.tag != dav + "response" or not entry.findtext(dav + "href", "").strip():
                raise CalendarError
            if entry.find(dav + "status") is not None:
                raise CalendarError(_dav_status_reason(entry.findtext(dav + "status", "")))
            data = []
            for propstat in entry.findall(dav + "propstat"):
                values = propstat.findall(f"{dav}prop/{cal}calendar-data")
                if values:
                    status = propstat.findtext(dav + "status", "")
                    if status.split()[1:2] != ["200"]:
                        raise CalendarError(_dav_status_reason(status))
                    data.extend(values)
            if len(data) != 1 or not data[0].text:
                raise CalendarError
            items.append(data[0].text)
        if target := getattr(response, "redirected_to", None):
            self.url = str(target).rstrip("/") + "/"
        return items

    def read(self, uid, *, window=None):
        payload = self._read_event(uid)
        if payload is None and window is not None:
            # The mail worker can start independently of a redirected booking.
            original = self.url
            self.query(*window)
            if self.url != original:
                return self._read_event(uid)
        return payload

    def _read_event(self, uid):
        response = self.client.request(self.url + uid + ".ics", "GET")
        if response.status == 404:
            return None
        if response.status != 200:
            raise CalendarError(calendar_http_reason(response.status))
        return response.raw

    def create(self, uid, payload):
        response = self.client.put(self.url + uid + ".ics", payload.decode(), {"If-None-Match": "*", "Content-Type": "text/calendar; charset=utf-8"})
        if response.status not in (201, 204):
            raise CalendarError(calendar_http_reason(response.status, "write"))

    def read_for_cancellation(self, uid, start, end):
        suffix = uid + ".ics"
        url = self.url + suffix
        response = self.client.request(url, "GET")
        if response.status == 404:
            original = self.url
            self.query(start, end)
            if self.url != original:
                url = self.url + suffix
                response = self.client.request(url, "GET")
        if response.status == 404:
            return None
        if response.status != 200:
            raise CalendarError(calendar_http_reason(response.status))
        etag = response.headers.get("ETag", "")
        if not STRONG_ETAG.fullmatch(etag):
            return None
        return response.raw, str(response.redirected_to or url), etag

    def delete_verified(self, url, etag):
        self.require_same_origin(url)
        if not STRONG_ETAG.fullmatch(etag):
            return False
        try:
            response = self.client.request(url, "DELETE", headers={"If-Match": etag})
        except Exception as failure:
            if calendar_reason(failure) in ("network", "timeout") and self.absent(url):
                return True
            raise
        if response.status in (404, 412):
            return False
        if response.status not in (200, 204):
            raise CalendarError(calendar_http_reason(response.status, "write"))
        if self.absent(url):
            return True
        raise CalendarError("readback")

    def absent(self, url):
        self.require_same_origin(url)
        return self.client.request(url, "GET").status == 404

    def require_same_origin(self, url):
        target, origin = urlsplit(url), urlsplit(self.configured_url)
        if (target.scheme != origin.scheme or target.hostname != origin.hostname
                or (target.port or 443) != (origin.port or 443)
                or target.username is not None or target.query or target.fragment):
            raise CalendarError("redirect")


def _dav_status_reason(status):
    code = status.split()[1:2]
    if code and len(code[0]) == 3 and code[0].isascii() and code[0].isdigit():
        return calendar_http_reason(int(code[0]))
    return "response"


def format_details(details):
    lines = []
    for detail in details:
        parts = detail.split(", ")
        lines.append(" ".join(part if part[:1].isdigit() else part.upper() for part in parts))
    return "\n".join(lines)


def telephone_entry(event):
    return (event.get(BOOKING_PROPERTY) == "1" or
            str(event.get("DESCRIPTION", "")).splitlines()[-1:] == [LEGACY_BOOKING_MARKER])


def matches_telephone_event(event, uid, call, start, end, zone):
    return (str(event.get("UID")) == uid and str(event.get("SUMMARY")) == call
            and telephone_entry(event) and event.get("STATUS") == "CONFIRMED"
            and not any(key in event for key in ("RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID"))
            and bounds(event, zone) == (start, end))


def require_no_fault(settings):
    if (settings.state / ERROR_MAINTENANCE).exists():
        raise Maintenance


def book(settings, number, call, start, end, store_factory=CalDAVStore, now=None, *, details=()):
    now = now or (lambda: datetime.now(UTC))
    title = call
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sondercall:{settings.special}:{call}:{start.isoformat()}:{end.isoformat()}"))

    def identical(payload):
        if payload is None:
            return False
        _, components = events(payload)
        if len(components) != 1:
            raise CalendarError("readback")
        event = components[0]
        if matches_telephone_event(event, uid, title, start, end, settings.tz):
            return True
        raise CalendarError("readback")

    stage = "setup"
    try:
        with lock(settings.state, "booking"):
            require_no_fault(settings)
            if active(settings.db, number) != call:
                return "denied"
            if end <= start:
                return "invalid"
            # A rescheduled event keeps its UID. Reuse its original slot safely.
            with db(settings.db) as con:
                if con.execute("PRAGMA user_version").fetchone()[0] >= 9:
                    while con.execute("SELECT 1 FROM reservations WHERE uid=? AND cancelled=0 AND (starts<>? OR ends<>?)",
                                      (uid, int(start.timestamp()), int(end.timestamp()))).fetchone():
                        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, "sondercall:released:"+uid))
            store = store_factory(settings)
            stage = "read"
            if identical(store.read(uid)):
                return "success"
            if start < now():
                return "invalid"
            stage = "query"
            collection_url = getattr(store, "url", None)
            candidates = store.query(start, end)
            if getattr(store, "url", None) != collection_url:
                # A redirect can canonicalize the collection without redirecting individual GETs.
                stage = "read"
                if identical(store.read(uid)):
                    return "success"
            stage = "query"
            conflict = False
            for payload in candidates:
                conflict |= overlaps(payload, start, end, settings.tz)
            if conflict:
                return "collision"
            item = Event()
            for key, value in {
                "uid": uid, "summary": title, BOOKING_PROPERTY: "1", "status": "CONFIRMED",
                "dtstart": start, "dtend": end, "dtstamp": now(), "created": now(),
            }.items():
                item.add(key, value)
            if details:
                item.add("description", format_details(details))
            calendar = Calendar()
            calendar.add("prodid", "-//DL1250PB//Sondercall//DE")
            calendar.add("version", "2.0")
            calendar.add_component(item)
            if active(settings.db, number) != call:
                return "denied"
            checked = now()
            if start < checked:
                return "invalid"
            if not permitted(settings.db, call, "booking", checked.timestamp(), (end-start).total_seconds()):
                return "denied"
            require_no_fault(settings)
            enqueue(settings, uid, number, title, int(start.timestamp()), int(end.timestamp()), int(now().timestamp()))
            if start < now():
                return "invalid"
            stage = "write"
            require_no_fault(settings)
            write_failure = None
            try:
                store.create(uid, calendar.to_ical())
            except Exception as error:
                # A timeout may occur after persistence. Never retry the write here.
                write_failure = calendar_reason(error)
            stage = "verify"
            if identical(store.read(uid)):
                with db(settings.db) as con:
                    if con.execute("PRAGMA user_version").fetchone()[0] < 9:
                        return "success"
                    con.execute("INSERT OR REPLACE INTO reservations(uid,call,starts,ends,details) VALUES(?,?,?,?,?)",
                                (uid, call, int(start.timestamp()), int(end.timestamp()), format_details(details)))
                return "success"
            if write_failure is not None:
                stage = "write"
                raise CalendarError(write_failure)
            raise CalendarError("readback")
    except Maintenance:
        raise
    except Exception as error:
        reason = calendar_reason(error)
        log.warning("Kalenderbuchung nicht bestätigt. Schritt=%s Grund=%s", stage, reason)
        remember_failure(settings.state, reason, stage)
        return "technical"
