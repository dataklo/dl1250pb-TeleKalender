"""Validated SIP settings shared by the web process and the fixed root helper."""

import base64
import fcntl
import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


STATE_DIR = Path("/var/lib/sondercall")
RESULT_DIR = Path("/var/lib/sondercall-sip-config")
CONFIG_DIR = Path("/etc/asterisk")
REQUEST = "sip-request.json"
RESULT = "status.json"
JOURNAL = "recovery.json"
ORIGINAL = "original.json"
FILES = ("pjsip.conf", "extensions.conf")
FIELDS = (
    "transport", "registrar", "username", "password", "identity", "proxy",
    "networks", "did", "local_net", "external_address",
)
REQUEST_LIMIT = 16_384
CONFIG_LIMIT = 131_072
JOURNAL_LIMIT = 400_000
REVISION = re.compile(r"[a-f0-9]{32}")
USER = re.compile(r"[A-Za-z0-9_.+~-]{1,128}")
LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
UNIT = "sondercall-asterisk.service"


def _host(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        labels = value.removesuffix(".").split(".")
        if (
            not value or len(value) > 253 or not all(LABEL.fullmatch(label) for label in labels)
            or all(label.isdecimal() for label in labels)
        ):
            raise ValueError from None
        return ".".join(labels).lower()
    if address.is_unspecified or address.is_multicast or "%" in value:
        raise ValueError
    return str(address)


def _server(value, error):
    try:
        if value.startswith("["):
            match = re.fullmatch(r"\[([A-Fa-f0-9:.]+)\](?::([0-9]{1,5}))?", value)
            if match is None:
                raise ValueError
            address = ipaddress.IPv6Address(match[1])
            host = f"[{_host(str(address))}]"
            port = match[2]
        else:
            parts = value.split(":")
            if len(parts) > 2:
                raise ValueError
            host = _host(parts[0])
            port = parts[1] if len(parts) == 2 else None
        if port is None:
            return host
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError
        return f"{host}:{int(port)}"
    except ValueError:
        raise ValueError(error) from None


def _networks(value, *, hostnames, required, error):
    items = []
    for item in re.split(r"[,\r\n]", value):
        item = item.strip()
        if not item:
            continue
        try:
            if "%" in item:
                raise ValueError
            if "/" in item or not hostnames:
                network = ipaddress.ip_network(item, strict=False)
                if not network.prefixlen or network.network_address.is_multicast:
                    raise ValueError
                item = str(network)
            else:
                item = _host(item)
        except ValueError:
            raise ValueError(error) from None
        if item not in items:
            items.append(item)
    if len(items) > 24 or (required and not items):
        raise ValueError(error)
    return "\n".join(items)


def _address_version(config):
    remote = config["proxy"] or config["registrar"]
    # SIP uses the proxy as the transport peer when it is configured. The
    # registrar's URI can then use a different address family in SIP headers.
    peer = remote[1:].split("]", 1)[0] if remote.startswith("[") else remote.split(":", 1)[0]
    versions = set()
    for host in (peer, config["external_address"]):
        try:
            versions.add(ipaddress.ip_address(host).version)
        except ValueError:
            continue
    if len(versions) > 1:
        raise ValueError("Die IP-Adresse des SIP-Gegenübers und die externe NAT-Adresse müssen dieselbe IP-Version verwenden.")
    return next(iter(versions), 4)


def validate(config):
    if (
        not isinstance(config, dict) or set(config) - set(FIELDS)
        or any(not isinstance(item, str) or len(item) > 6144 for item in config.values())
    ):
        raise ValueError("Ungültige SIP-Konfiguration.")
    result = {field: config.get(field, "").strip() for field in FIELDS}
    result["transport"] = result["transport"].lower()
    if result["transport"] not in ("udp", "tcp", "tls"):
        raise ValueError("Als SIP-Transport UDP, TCP oder TLS auswählen.")
    result["registrar"] = _server(
        result["registrar"], "SIP-Registrar als Hostname oder Hostname:Port eingeben.",
    )
    if not USER.fullmatch(result["username"]):
        raise ValueError("SIP-Anmeldename fehlt oder enthält unzulässige Zeichen.")
    password = config.get("password", "")
    if (
        not re.fullmatch(r"[\x21-\x7e]{1,255}", password)
        or any(char in password for char in (';', '\\', '"'))
        or password.startswith(">")
    ):
        raise ValueError("SIP-Passwort fehlt oder enthält unzulässige Zeichen.")
    result["password"] = password
    result["identity"] = result["identity"] or result["username"]
    if not USER.fullmatch(result["identity"]):
        raise ValueError("SIP-ID ohne Domain und ohne unzulässige Zeichen eingeben.")
    if result["proxy"]:
        result["proxy"] = _server(
            result["proxy"], "Outbound-Proxy als Hostname oder Hostname:Port eingeben.",
        )
    result["networks"] = _networks(
        result["networks"], hostnames=True, required=True,
        error="Mindestens ein gültiges Eingangsnetz oder einen Hostnamen des SIP-Anbieters eingeben.",
    )
    if result["did"] and not re.fullmatch(r"\+?[0-9]{1,32}", result["did"]):
        raise ValueError("Die eingehende Zielrufnummer nur mit Ziffern und optional führendem Plus eingeben.")
    result["local_net"] = _networks(
        result["local_net"], hostnames=False, required=False,
        error="Lokales NAT-Netz als IP-Adresse oder CIDR-Netz eingeben.",
    )
    if result["external_address"]:
        try:
            result["external_address"] = _host(result["external_address"])
        except ValueError:
            raise ValueError("Externe NAT-Adresse als Hostname oder IP-Adresse eingeben.") from None
    _address_version(result)
    return result


def _render(config):
    protocol = config["transport"]
    port = 5061 if protocol == "tls" else 5060
    bind_address = "[::]" if _address_version(config) == 6 else "0.0.0.0"
    parameters = rf"\;transport={protocol}" if protocol != "udp" else ""
    transport = [
        "[sondercall-transport]", "type=transport", f"protocol={protocol}",
        f"bind={bind_address}:{port}",
    ]
    if protocol == "tls":
        transport += ["verify_server=yes", "ca_list_file=/etc/ssl/certs/ca-certificates.crt"]
    transport.extend(f"local_net={net}" for net in config["local_net"].split())
    if config["external_address"]:
        transport += [
            f"external_signaling_address={config['external_address']}",
            f"external_media_address={config['external_address']}",
        ]
    registration = [
        "[sondercall-registration]", "type=registration", "transport=sondercall-transport",
        "outbound_auth=sondercall-auth", f"server_uri=sip:{config['registrar']}{parameters}",
        f"client_uri=sip:{config['identity']}@{config['registrar']}",
        "contact_user=sondercall-in", "retry_interval=60", "forbidden_retry_interval=300",
    ]
    if config["proxy"]:
        registration.append(f"outbound_proxy=sip:{config['proxy']}{parameters}\\;lr")
    pjsip = "\n".join([
        "; Vom Sondercall-Webhelfer erstellte Konfiguration.",
        *transport, "", "[sondercall-auth]", "type=auth", "auth_type=userpass",
        f"username={config['username']}", f"password={config['password']}", "",
        *registration, "", "[sondercall-provider]", "type=endpoint",
        "transport=sondercall-transport", "context=sondercall-incoming", "disallow=all",
        "allow=alaw,ulaw", "direct_media=no", "dtmf_mode=rfc4733", "identify_by=ip",
        "trust_id_inbound=no", "rtp_symmetric=yes", "force_rport=yes", "",
        "[sondercall-identify]", "type=identify", "endpoint=sondercall-provider",
        *(f"match={net}" for net in config["networks"].split()), "",
    ])
    extensions = [
        "; Vom Sondercall-Webhelfer erstellte Konfiguration.", "[general]", "static=yes",
        "writeprotect=yes", "", "[sondercall-incoming]", "exten => sondercall-in,1,Goto(s,1)",
    ]
    if config["did"]:
        extensions.append(f"exten => {config['did']},1,Goto(s,1)")
    extensions += [
        "exten => s,1,Answer()", " same => n,Set(AGISIGHUP=yes)",
        " same => n,Set(AGIEXITONHANGUP=no)", " same => n,AGI(sondercall-agi)",
        " same => n,Hangup()", "",
    ]
    return pjsip.encode(), "\n".join(extensions).encode()


def _read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("Datei hat ein unzulässiges Format.")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Datei überschreitet das Größenlimit.")
    return data, info


def _read_json(path, limit):
    raw, _ = _read_regular(path, limit)
    return json.loads(raw)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path, content, mode, *, owner=None):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if owner is not None:
                os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_dir(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _write_json(path, data, *, mode=0o600, owner=None):
    content = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode()
    _write_atomic(path, content, mode, owner=owner)


def _valid_revision(value):
    return isinstance(value, str) and REVISION.fullmatch(value) is not None


def read_request(state):
    try:
        request = _read_json(Path(state) / REQUEST, REQUEST_LIMIT)
        if set(request) != {"revision", "config"} or not _valid_revision(request["revision"]):
            return None
        return {"revision": request["revision"], "config": validate(request["config"])}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def save_request(state, config):
    request = {"revision": uuid.uuid4().hex, "config": validate(config)}
    _write_json(Path(state) / REQUEST, request)
    return request["revision"]


def read_result(path=RESULT_DIR / RESULT):
    try:
        result = _read_json(Path(path), 512)
        if (
            set(result) != {"revision", "state"} or not _valid_revision(result["revision"])
            or result["state"] not in ("applied", "failed")
        ):
            return None
        return result
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _write_result(result_dir, revision, state):
    _write_json(
        result_dir / RESULT, {"revision": revision, "state": state},
        mode=0o640, owner=(-1, result_dir.stat().st_gid),
    )


@contextmanager
def _lock(state, name):
    fd = os.open(
        state / (name + ".lock"),
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o660,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Ungültige Sperrdatei.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class _Service:
    def _systemctl(self, action, *, check=True):
        return subprocess.run(
            ["/bin/systemctl", action, UNIT], timeout=25 if check else 4, check=check,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0

    def active(self):
        return self._systemctl("is-active", check=False)

    def enabled(self):
        return self._systemctl("is-enabled", check=False)

    def restart(self):
        self._systemctl("restart")

    def stop(self):
        self._systemctl("stop")

    def enable(self):
        self._systemctl("enable")

    def disable(self):
        self._systemctl("disable")

    def _cli(self, command):
        return subprocess.run(
            ["/usr/sbin/asterisk", "-rx", command], timeout=3, check=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout

    def ready(self, *, project=True):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                if self.active():
                    if not project:
                        if b"Asterisk " in self._cli("core show version"):
                            return True
                    elif (
                        re.search(
                            rb"(?m)^\s*Transport:\s+sondercall-transport\s+(?:udp|tcp|tls)\b",
                            self._cli("pjsip show transport sondercall-transport"),
                        )
                        and re.search(
                            rb"(?m)^\s*sondercall-registration/", self._cli("pjsip show registrations"),
                        )
                        and b"AGI(sondercall-agi)" in self._cli("dialplan show sondercall-incoming")
                    ):
                        return True
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(0.5)
        return False


def _snapshot(config_dir, revision, service):
    files = {}
    for filename in FILES:
        try:
            content, info = _read_regular(config_dir / filename, CONFIG_LIMIT)
        except FileNotFoundError:
            files[filename] = None
        else:
            files[filename] = {
                "data": base64.b64encode(content).decode(), "mode": stat.S_IMODE(info.st_mode),
                "uid": info.st_uid, "gid": info.st_gid,
            }
    return {"revision": revision, "active": service.active(), "enabled": service.enabled(), "files": files}


def _restore(config_dir, snapshot, service):
    for filename in FILES:
        saved = snapshot["files"][filename]
        path = config_dir / filename
        if saved is None:
            path.unlink(missing_ok=True)
            _sync_dir(path.parent)
        else:
            _write_atomic(
                path, base64.b64decode(saved["data"], validate=True), saved["mode"],
                owner=(saved["uid"], saved["gid"]),
            )
    if snapshot["active"]:
        service.restart()
        if not service.ready(project=False):
            raise RuntimeError("Vorheriger SIP-Dienst startete nicht.")
    else:
        service.stop()
    if service.enabled() and not snapshot["enabled"]:
        service.disable()


def _clear_journal(result_dir):
    (result_dir / JOURNAL).unlink()
    _sync_dir(result_dir)


def _process(state, result_dir, config_dir, service):
    journal = result_dir / JOURNAL
    result = read_result(result_dir / RESULT)
    if journal.exists():
        snapshot = _read_json(journal, JOURNAL_LIMIT)
        revision = snapshot["revision"]
        if result != {"revision": revision, "state": "applied"}:
            _restore(config_dir, snapshot, service)
            _write_result(result_dir, revision, "failed")
        _clear_journal(result_dir)
        return

    request = read_request(state)
    if request is None or (result and result["revision"] == request["revision"]):
        return
    revision = request["revision"]
    try:
        contents = _render(request["config"])
        snapshot = _snapshot(config_dir, revision, service)
        if not (result_dir / ORIGINAL).exists():
            _write_json(result_dir / ORIGINAL, snapshot)
        _write_json(journal, snapshot)
        group = config_dir.stat().st_gid
        for filename, content in zip(FILES, contents, strict=True):
            _write_atomic(config_dir / filename, content, 0o640, owner=(-1, group))
        service.restart()
        if not service.ready():
            raise RuntimeError("Asterisk meldet keine funktionsfähige Projektkonfiguration.")
        if not snapshot["enabled"]:
            service.enable()
        _write_result(result_dir, revision, "applied")
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        if journal.exists():
            try:
                _restore(config_dir, snapshot, service)
            finally:
                _write_result(result_dir, revision, "failed")
            _clear_journal(result_dir)
        else:
            _write_result(result_dir, revision, "failed")
    else:
        _clear_journal(result_dir)


def apply_pending(state=STATE_DIR, result_dir=RESULT_DIR, config_dir=CONFIG_DIR, *, service=None):
    state, result_dir, config_dir = map(Path, (state, result_dir, config_dir))
    request = read_request(state)
    result = read_result(result_dir / RESULT)
    if not (result_dir / JOURNAL).exists() and (
        request is None or (result and result["revision"] == request["revision"])
    ):
        return
    try:
        with _lock(state, "gate"), _lock(state, "calls"):
            if not any((state / name).exists() for name in (
                "maintenance", "recovery.json", "maintenance-manual", "maintenance-update", "maintenance-error",
            )):
                _process(state, result_dir, config_dir, service or _Service())
    except BlockingIOError:
        return


if __name__ == "__main__":
    try:
        apply_pending()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, RuntimeError):
        raise SystemExit("SIP-Konfiguration konnte nicht verarbeitet oder wiederhergestellt werden.") from None
