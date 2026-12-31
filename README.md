# DL1250PB · Telefonkalender

Berechtigte Funkamateure reservieren DL1250PB per Telefon. Asterisk führt auf Deutsch durch die DTMF-Eingabe. Nextcloud speichert die verbindlichen Buchungen. Die interne Webverwaltung pflegt Rufnummern, Rufzeichen, E-Mail-Adressen und Software-Updates.

**Für Anrufende:** Von einer freigegebenen Rufnummer anrufen, mit `9` eine Aktivierung beginnen und den Zeitraum am Ende mit `1` bestätigen. DL1250PB erst nach Eingang der Bestätigung per E-Mail und nur innerhalb des in den Kalendern eingetragenen Zeitraums nutzen. Wer vor Beginn absagen möchte, drückt von der Buchungsnummer aus `8` und gibt den Absagecode aus der Bestätigung oder Erinnerung ein. Für Freigaben, Änderungen und Absagen per E-Mail ist [qso@dl1250pb.de](mailto:qso@dl1250pb.de) zuständig. [Öffentlicher Kalender](https://dl1250pb.de/#kalender)

**Für die Einrichtung:** [Installation per PuTTY](#installation-per-putty) · [Einstellungen im Web](#einstellungen-im-web) · [sipgate und Testanruf](#sip-und-testanruf) · [Software aktualisieren](#aktualisieren)

## Installation im Proxmox-LXC

Einen dedizierten **unprivilegierten LXC mit Debian 13 (Trixie) oder Ubuntu 26.04 LTS** und systemd, stabiler LAN-Adresse, DNS und synchronisierter Hostzeit verwenden. Für den Betrieb mit 1 vCPU und 1 GB RAM beginnen. Für den einmaligen Asterisk-Build etwa 2 GB RAM, 1 GB Swap und 8 GB Speicher einplanen. Der Build läuft seriell, lässt das nicht benötigte IAX2-Modul weg und verwendet speichersparende Compiler-Optionen. Je nach CPU dauert er einige Minuten. Kein Nesting und kein Audiogerät sind erforderlich. Proxmox-HA darf nur eine aktive Instanz starten. Der Wiederanlauf muss dieselben persistenten Daten erreichen.

### Installation per PuTTY

1. In PuTTY den **Container** öffnen und als root anmelden.
2. Die bereitgestellte Datei `dl1250pb-putty-install.sh` als Text öffnen, den gesamten Inhalt kopieren und in PuTTY einfügen. Das Skript enthält einen festen Projektstand aus `main` einschließlich Git-Historie. Internetzugang braucht es für Systempakete, Python-Abhängigkeiten, den Asterisk-Build und das Piper-Stimmarchiv.
3. Wenn die lokale Prüfung den installierten Commit meldet, bei der Passwortabfrage ein neues Betreiberpasswort mit mindestens 12 Zeichen setzen und wiederholen. Ein bereits eingerichtetes Passwort wird beibehalten.
4. Auf `https://CONTAINER-IP/` anmelden und unter **Einstellungen** [SIP](#sip-und-testanruf), [Nextcloud und SMTP](#nextcloud-und-smtp) einrichten. Anschließend die erste Rufnummer freigeben und den [Testanruf](#erster-testanruf) durchführen.

Auf einem Rechner mit dem Git-Checkout lässt sich die Einfügedatei für den aktuellen, eingecheckten Stand von `main` erzeugen.

~~~sh
bash tools/build-putty-installer.sh > dl1250pb-putty-install.sh
~~~

### Direkte Installation aus GitHub

Sobald der gewünschte Commit auf [GitHub](https://github.com/dataklo/dl1250pb-TeleKalender) unter `main` verfügbar ist, kann er im Container als root direkt installiert werden.

~~~sh
apt-get update
apt-get install -y git ca-certificates
git clone --branch main https://github.com/dataklo/dl1250pb-TeleKalender.git /root/sondercall-src
cd /root/sondercall-src
bash deploy/install.sh
~~~

Beide Installationswege verwenden denselben Projektinstaller. Die Distribution liefert unter anderem Python, Nginx, eSpeak NG und SoX. Der Installer baut Asterisk 22 LTS (22.12.0) aus dem offiziellen Upstream-Commit und PJPROJECT 2.17. Beide Archive haben fest hinterlegte SHA-256-Prüfsummen. Die Build-Pakete stehen in [deploy/install-asterisk.sh](deploy/install-asterisk.sh). Bestehende Asterisk-Konfigurationsdateien bleiben beim Installieren erhalten. Das Skript startet Nginx, Webverwaltung, Update-Worker sowie Mail- und SIP-Timer. Beim ersten Speichern einer SIP-Konfiguration startet der SIP-Dienst Asterisk.

Wenn eine **Erstinstallation** beim Asterisk-Build abgebrochen ist, im vorhandenen Checkout den neuesten Stand holen und den Installer erneut starten.

~~~sh
cd /root/sondercall-src
git pull --ff-only origin main && bash deploy/install.sh
~~~

Endet GCC mit `Killed signal terminated program cc1`, prüfen, ob in `/sys/fs/cgroup/memory.events` der Zähler `oom_kill` beim Build gestiegen ist. In diesem Fall im Proxmox-Container vorübergehend mehr RAM oder Swap für die Erstinstallation zuweisen.

Endet die Python-Paketinstallation mit `Killed`, ebenfalls `cat /sys/fs/cgroup/memory.events` im Container ausführen. Steigt `oom_kill`, unter **Proxmox → Container → Ressourcen** vorübergehend etwa 2 GB RAM und 1 GB Swap zuweisen und den Upgrade-Befehl erneut ausführen. Der Installer verarbeitet die gepinnten Pakete einzeln und verwendet bereits installierte Pakete desselben Releases beim Wiederholen weiter.

### Anmeldung, Tunnel und HTTPS

Das erste Betreiberpasswort beim PuTTY-Setup oder wie unten lokal setzen. Nach der Anmeldung kann es im Web geändert werden. Der folgende Befehl dient auch zum Zurücksetzen ohne Anmeldung. Zuordnungen bleiben erhalten, bestehende Sitzungen werden beendet.

~~~sh
cd /opt/sondercall/current
runuser --pty -u sondercall-web -- sh -c 'umask 0007; exec .venv/bin/python -m sondercall.manage password'
~~~

Bei neuen Installationen ist die Verwaltung über `https://CONTAINER-IP/` auf Port 443 erreichbar. Nur das eigene Verwaltungsnetz in der Firewall freigeben. Port 80 leitet auf HTTPS um und lässt die lokale Dienstprüfung zu. Der Installer verwendet ein vorhandenes Zertifikatspaar unter `/etc/nginx/ssl/sondercall-fullchain.pem` und `/etc/nginx/ssl/sondercall.key`. Fehlt beides, erzeugt er ein selbstsigniertes Zertifikat für ein Jahr. Den angezeigten SHA-256-Fingerabdruck vor der ersten Anmeldung über die Containerkonsole vergleichen und das Zertifikat rechtzeitig erneuern. Für dauerhaften Betrieb empfiehlt sich eine vertrauenswürdige interne CA.

Für den SSH-Tunnel `ssh -N -L 8765:127.0.0.1:443 betreiber@container` und `https://127.0.0.1:8765/` verwenden.

Bei bestehenden Installationen bleiben Nginx-Dateien und Cookie-Einstellungen erhalten. Vor Aktivierung von 2FA die vorhandene Site auf TLS umstellen. Dazu das Zertifikatspaar bereitstellen, die bisherige Site sichern, [Nginx-Vorlage](deploy/nginx-http.conf) mit den eigenen Netzfreigaben übernehmen, `nginx -t && systemctl reload nginx` ausführen und HTTPS prüfen. Dann in `/etc/sondercall/config.toml` den Wert `secure_cookie = true` setzen und `systemctl restart sondercall-web` ausführen.

Anmelden und eine Zuordnung aus Rufnummer, persönlichem Rufzeichen und Teilnehmer-E-Mail speichern. „Freigegeben“ markieren. Eine Nummer ist eindeutig. Mehrere Nummern können das gleiche Rufzeichen haben. Eine Zuordnung ohne E-Mail führt zu keiner persönlichen Bestätigung. Damit kann der Teilnehmer die am Telefon genannte Voraussetzung für die Nutzung nicht erfüllen.

### Übersicht und Verwaltung ab Version 1.1

Die **Übersicht** bietet einen Einrichtungsassistenten, SIP- und Systemstatus, laufende Gespräche, eine Suche nach Rufzeichen und Buchungsnummer sowie die nächsten 100 Treffer. Die Anzeige folgt dem hellen oder dunklen Systemdesign. Das Diagnose-ZIP enthält ausschließlich Versionsangaben, Dienstzustände und aggregierte Versandzahlen.

Die Statistik beginnt mit dem Upgrade. Sie zählt bestätigte Telefonreservierungen nach Beginn in Ortszeit und zeigt die gesamte Dauer im Startmonat. Abgesagte Termine entfallen. Die Diagramme zu Wochentag und Uhrzeit verteilen die belegten Stunden auf den gewählten Zeitraum. Band und Betriebsart zählen pro angegebener Kombination. Buchungsversuche zählen ab Eingabebeginn. PDF, CSV und XLSX verwenden die gewählte Jahres- oder Monatsansicht. Externe Kalenderänderungen werden nicht synchronisiert. Die verbindliche Belegung steht in Nextcloud. Tatsächliche Funkzeiten werden nicht erfasst.

Vor Beginn lassen sich Buchungen mit persönlicher Bestätigungsmail nach erneuter Passwortprüfung verschieben oder absagen. Eine Verschiebung behält die Buchungsnummer, prüft Überschneidungen und den ETag, liest den Eintrag zurück und stellt eine neue Bestätigung mit neuem Absagecode bereit. Bei unklarer Rückmeldung vor weiteren Änderungen Kalender und lokalen Stand vergleichen.

Unter **Verwaltung** gelten Gruppenrechte, Sperren, Gültigkeitsdaten, maximale Dauer und Anzahl offener Termine pro Rufzeichen über alle Nummern hinweg. Die Gültigkeit betrifft den Zeitpunkt der telefonischen Aktion. CSV-Dateien benötigen UTF-8 und die Kopfzeile `Rufzeichen;Telefon;E-Mail`. Neue Nummern werden nach der Vorschau aktiv. Bereits bekannte oder wiederholte Rufnummern bleiben unverändert. Die Verwaltung zeigt die letzten 100 Journalereignisse. Anrufdaten werden nach der gewählten Frist gelöscht, höchstens 50 Einträge bleiben gespeichert.

Für die Zwei-Faktor-Anmeldung mit dem Betreiberpasswort die Einrichtung starten, den Schlüssel geschützt in einer Authenticator-App als TOTP speichern und den aktuellen Code bestätigen. Nach Aktivierung mit dem nächsten Code neu anmelden. Der Schlüssel gehört in eine geschützte Sicherung. Die telefonische Buchung benötigt keine PIN.

### HTML-Mails und S/MIME

Für jede Buchungsmail lässt sich die Einleitung mit Platzhaltern anpassen. Mit `{buchungsdaten}` zwischen eigenem Begrüßungs- und Abschlusstext lässt sich die komplette Vorlage gestalten. HTML-Sonderzeichen werden maskiert. Buchungsnummer, Termine und Pflichtangaben bleiben erhalten. Nur die persönliche Mail enthält den Absagecode. Die Buchungsnummer entspricht der stabilen Kalender-UID.

Für sichtbare digitale Signaturen ein gültiges S/MIME-Zertifikat mit der Adresse aus `smtp_from` und den passenden privaten PEM-Schlüssel im Container bereitstellen. Der Schlüssel muss für den Hintergrunddienst ohne interaktive Abfrage lesbar sein. Dateien außerhalb des Repositories halten. Als root bei der Ersteinrichtung aus einem geschützten Verzeichnis ausführen.

~~~sh
install -d -o sondercall-web -g sondercall -m 0500 /etc/sondercall/smime-neu
install -o sondercall-web -g sondercall -m 0400 sender.pem sender.key /etc/sondercall/smime-neu/
mv -T /etc/sondercall/smime-neu /etc/sondercall/smime
~~~

Ohne dieses Verzeichnis erfolgt der Versand unsigniert. Sobald es existiert, muss die Signatur gelingen. Bei einem Fehler bleiben die Mails in der Warteschlange. Nach der Korrektur den Status prüfen und gegebenenfalls den Wartungsmodus beenden. Signaturen bestätigen den Absender und die Integrität der Nachricht. Für die Vertrauensanzeige muss der Empfänger die Zertifikatskette anerkennen.

### Einstellungen im Web

Im Menü **Einstellungen** lassen sich SIP, CalDAV, SMTP, Sonderrufzeichen, Zeitzone, Kontakt- und Kalenderadresse, Zeiten, Update-Branch und Betreiberpasswort pflegen. Kalender-, Mail- und Betriebswerte gelten nach dem Speichern. SIP wird im Hintergrund übernommen, sobald laufende Gespräche beendet sind. Danach zeigt **Status** die Registrierung. Leere Passwortfelder behalten gespeicherte Werte bei. Für CalDAV und SMTP gibt es eine eigene Löschoption.

Meldet die Webverwaltung geänderte Systemdateien, den aktualisierten Installer einmal im vorhandenen Checkout ausführen. Er erhält die Datenbank und die bisherige SIP-Konfiguration. Nach dem geprüften Versionswechsel zeigt die Webverwaltung **Manuell installiert**.

~~~sh
cd /root/sondercall-src &&
git pull --ff-only origin main &&
bash -o pipefail -c 'bash tools/build-putty-installer.sh | bash'
~~~

Zum Eingeben von Zugangsdaten den SSH-Tunnel oder internes HTTPS verwenden. Das Erstpasswort wird beim PuTTY-Setup gesetzt. Die Update-Quelle, Dateipfade und der Sitzungsschlüssel gehören zur lokalen Systeminstallation.

### Betriebsstatus im Web

Nach der Anmeldung **Status** öffnen. Die Übersicht zeigt Webzugang, Datenbank, Asterisk und SIP-Registrierung, Update-Dienst, Mail-Zeitgeber sowie die Anzahl fälliger, geplanter, versandter und verworfener Mails. Der SIP-Status wird ungefähr alle 30 Sekunden aktualisiert.

**Verbindungen prüfen** fragt den CalDAV-Kalender nach gemeldeten Rechten ab und führt eine lesende Kalenderabfrage wie bei einer Buchung aus. Außerdem baut der Test eine SMTP-Verbindung mit TLS und gegebenenfalls Anmeldung auf. Der Test legt keinen Termin an und sendet keine Mail. Die Seite zeigt den letzten technischen Kalenderfehler mit Uhrzeit und dem betroffenen Schritt an, etwa bei der Buchung oder bei der Terminprüfung vor dem Mailversand. Ob der Anbieter einen echten Anruf zustellt und ob eine Nachricht am Postfach ankommt, zeigt der [erste Testanruf](#erster-testanruf).

Bei SMTP-Fehlern unterscheidet die Verbindungsprüfung unter anderem DNS, Verbindungsaufbau, TLS-Zertifikat und Anmeldung. Nach einer Korrektur verarbeitet der Mail-Zeitgeber ausstehende Nachrichten zum nächsten geplanten Versuch.

Das **Live-Protokoll** im Status zeigt die letzten 50 Ereignisse für Telefonbuchungen, Absagen, Mailversand, Wartung und Software-Updates. Die Seite aktualisiert das Protokoll und den Software-Update-Status automatisch. Das Protokoll speichert keine Rufnummern, E-Mail-Adressen, Absagecodes oder Zugangsdaten. Fehlt der direkte Nextcloud-Freigabelink in der Konfiguration, zeigt der Status den Weg zum passenden Einstellungsfeld.

Die **Anrufliste** im Verwaltungsmenü zeigt die letzten 50 Anrufe mit Uhrzeit, übermittelter Rufnummer und der zum Anrufzeitpunkt geltenden Zuordnung. Sie aktualisiert sich bei geöffneter Seite automatisch. Auch Anrufe ohne Freigabe werden erfasst. Unterdrückte Rufnummern erscheinen als **Keine Rufnummer**. Die Anrufliste liegt in der lokalen SQLite-Datenbank und ist dort Teil der vollständigen Sicherung.

Unter **Status → Wartungsmodus aktivieren** pausieren Telefonbuchungen, Mailversand, Änderungen und Webupdates. Anrufende hören eine Wartungsansage. Beim Einschalten müssen laufende Anrufe und Vorgänge beendet sein. Anmeldung und Status bleiben erreichbar. Mit **Wartungsmodus beenden** setzt der Betrieb wieder ein.

Der Worker prüft zunächst, ob das Update im Web eingespielt werden kann. Bei geänderten Systemdateien zeigt er **Systemupdate erkannt** und verweist auf PuTTY. Die Anlage bleibt dabei erreichbar. Ein anschließender Installationslauf schaltet automatisch in Wartung. Nach erfolgreicher Aktivierung und Prüfung des Dienstes endet sie. Bei einer Fehlerwartung kannst du Nextcloud- und SMTP-Einstellungen korrigieren, die Verbindung prüfen und den Betrieb unter **Status → Wartungsmodus beenden** wieder freigeben. Belegte Zeiten und abgelehnte Rufnummern lösen keine Fehlerwartung aus.

Bei Update-Beginn, Update-Abschluss und technischen Störungen geht eine Betriebsmeldung an die unter **Einstellungen → Nextcloud und SMTP** hinterlegte Kalenderadresse (voreingestellt `kalender-eintrag@dl1250pb.de`). Der Mail-Zeitgeber verarbeitet diese Meldungen auch während der Wartung. Ist SMTP vorübergehend nicht erreichbar, bleiben die Meldungen in der Warteschlange. Die Zahl ausstehender Betriebsmeldungen steht unter **Status**.

## Nextcloud und SMTP

Die Angaben unter **Einstellungen** in den Abschnitten **Nextcloud**, **SMTP** und **Betrieb** ergänzen. Vorhandene Werte aus `/etc/sondercall/config.toml` dienen als Ausgangspunkt. Im Web gespeicherte Werte haben Vorrang.

| Einstellungen | Einzutragen |
| --- | --- |
| `calendar` | Endgültige HTTPS-CalDAV-Adresse des schreibbaren Kalenders. Der private CalDAV-Link findet sich im Menü zum betreffenden Nextcloud-Kalender. Typischer Pfad ist `/remote.php/dav/calendars/BENUTZER/KALENDERKENNUNG/`. |
| `username` und `password` | Nextcloud-Automationsbenutzer und separat widerrufbares App-Passwort. Das Konto braucht Schreibrechte für Buchungen und Löschrechte für telefonische Absagen. Der Rechteumfang des App-Passworts folgt dem Benutzerkonto. |
| `zone`, `special`, `country` | Europe/Berlin, DL1250PB und +49 sind vorbelegt. Die Ansagen verwenden „Ortszeit“ in der konfigurierten Zeitzone. |
| `calendar_web` und `contact` | https://dl1250pb.de/#kalender und qso@dl1250pb.de. Die Website gleicht bereits alle 15 Minuten ab. Der Buchungsdienst prüft Nextcloud direkt. |
| `calendar_public` | Öffentlichen HTTPS-Freigabelink aus Nextcloud unter **Nextcloud-Freigabelink für E-Mails** eintragen. Bestätigungen und Erinnerungen weisen bei den jeweiligen Links auf die nahezu sofortige Anzeige in Nextcloud und die Aktualisierung der Projektwebsite alle 15 Minuten hin. |
| `smtp_host`, `smtp_port`, `smtp_from` | Vorhandenen SMTP-Server und zugelassenen Absender setzen. Solange Server oder Absender fehlt, pausiert der Versand. Port 465 nutzt direkt TLS. Port 587 und andere Ports verlangen STARTTLS. |
| `smtp_user` und `smtp_password` | Lokale SMTP-Zugangsdaten. Für ein vorhandenes berechtigtes Relay ohne Anmeldung leer lassen. |
| `calendar_mail` | Zusätzlicher Bestätigungsempfänger, vorbelegt mit kalender-eintrag@dl1250pb.de. |

Für Nextcloud und SMTP gilt TLS-Zertifikatsprüfung. Bei einer internen CA diese unter /usr/local/share/ca-certificates/ hinterlegen und `update-ca-certificates` ausführen. Ein öffentlicher ICS-Link eignet sich für Lesezugriff. Telefon, E-Mail-Adressen und Notizen bleiben aus dem Kalender heraus.

Bestätigungen für Buchungen und telefonische Absagen gehen einzeln an die Kalenderadresse und an die hinterlegte Teilnehmeradresse. Buchungsbestätigung und Erinnerungen an den Teilnehmer enthalten denselben sechsstelligen Absagecode in zwei Dreierblöcken. Hat die Buchung mehr als sieben Tage Vorlauf, erhält der Teilnehmer sieben Tage vor Beginn eine Erinnerung. Bei mehr als 24 Stunden Vorlauf erhält er außerdem eine Erinnerung 24 Stunden vor Beginn. Antworten auf Bestätigungen und Erinnerungen gehen an qso@dl1250pb.de. Das Update ergänzt Absagecodes für bestehende zukünftige Buchungen, wenn die frühere Teilnehmeradresse genau einer freigegebenen Rufnummer mit diesem Rufzeichen zugeordnet ist. Für bereits bestätigte Buchungen geht der sechsstellige Code einmalig an den Teilnehmer.

Die persistente Warteschlange wird etwa jede Minute verarbeitet. Vor dem Versand wird der bestätigte Termin anhand seiner UID in Nextcloud geprüft. Bei Netzwerkfehlern und Zeitüberschreitungen während dieser Leseprüfung bleibt der Telefonkalender verfügbar. Der Maildienst prüft den Termin nach fünf Minuten erneut und versendet die Nachricht nur nach erfolgreicher Prüfung. Auch bei vorübergehenden SMTP-Fehlern ist ein neuer Versuch nach fünf Minuten vorgesehen. Eine ausstehende Sieben-Tage-Erinnerung verfällt zum Zeitpunkt der 24-Stunden-Erinnerung. Die 24-Stunden-Erinnerung verfällt zum Beginn, die Bestätigung zum Ende des Termins. Verlegte oder abgesagte Termine können die Zustellung einer geplanten Erinnerung verhindern. SMTP-Annahme bestätigt keine Zustellung ins Postfach. Bei einem Absturz zwischen SMTP-Annahme und lokalem Statuswechsel kann eine Nachricht erneut eintreffen.

~~~sh
systemctl start sondercall-mail.service
cd /opt/sondercall/current
runuser -u sondercall-web -- .venv/bin/python -m sondercall.manage mail-status
~~~

## SIP und Testanruf

Unter **Einstellungen → SIP** Registrar, Transport, Zugangsdaten und die offiziellen Signalisierungsadressen für eingehende Anrufe eintragen. Wenn der Anbieter die Konto-DID statt `sondercall-in` adressiert, unter **Erweiterte SIP-Einstellungen** die exakte Zielrufnummer eintragen. Der eingehende Kontext erlaubt keine ausgehenden Gespräche. Die Anwendung verwendet ausschließlich `agi_callerid` aus dem Provider-Kanal. Rufnummern-Whitelists schützen nicht vor Caller-ID-Spoofing. PIN und SMS sind nicht Teil des Ablaufs.

**sipgate-SIP-Gerät:** Die SIP-ID und das SIP-Passwort aus dem Portal übernehmen und dem Gerät die gewünschte Rufnummer zuordnen. Für den ersten Test mit einem normalen SIP-Gerät den Registrar `sipgate.de`, Transport **UDP** und `sipgate.de` als eingehende Signalisierungsadresse eintragen. Falls eingehende Gespräche über andere sipgate-Server kommen, deren veröffentlichte Adressen ergänzen. Für sipgate-Trunks gelten die Angaben zum Trunk im Portal. [sipgate-Hilfe](https://help.sipgate.de/)

Eine bereits manuell konfigurierte Anlage läuft bis zum Speichern im Web mit ihren bisherigen Dateien weiter. Bei der ersten Web-Übernahme die SIP-Werte einschließlich des Passworts einmalig im Formular eintragen. Der Dienst sichert und erzeugt die lokale PJSIP- und Dialplan-Konfiguration.

Standardnetzwege sind UDP 5060 für SIP zu/von den Provider-Netzen und UDP 12000–12099 für RTP zu/von den Provider-Mediennetzen. Transport, Ports und Proxmox-Firewall bei SIP/TLS oder anderer Providerkonfiguration anpassen. Hinter NAT die tatsächlich verwendeten öffentlichen Signalisierungs-/Medienadressen und LAN-Netze konfigurieren. Eingehende Portweiterleitungen nur soweit der Anschluss sie benötigt und auf die erforderlichen Provider-Netze beschränken. Standard ist RFC 4733 für DTMF. SIP INFO oder Inband nur passend zum Provider wählen. Der Container benötigt außerdem DNS, Nextcloud-HTTPS, SMTP-Submission und für Installation und Updates Zugang zu Debian, PyPI und GitHub.

**Telekom Einzelrufnummer/IP-Anschluss:** `tel.t-online.de` ist der zu prüfende SIP-Dienst. Anmelde-ID, Passwort und Rufnummernformat folgen dem konkreten Produkt und zugelassenen Anschlussnetz. Beim Anbieter den passenden Transport nachlesen und im LXC etwa `dig SRV _sip._udp.tel.t-online.de` ausführen. `dig` liegt in `dnsutils`. DNS allein bestätigt keine Registrierung. **Geschäftskunden-SIP-Trunk:** Registrar, Proxy, Konto-ID, DID-Format, Transport und erlaubtes Anschlussnetz aus dem Trunk-Datenblatt bzw. dem Portal entnehmen. Ein Trunk braucht seine eigene Provider-Konfiguration. Die Telekom-Hilfeseite war in der Entwicklungsumgebung durch den Netzwerkproxy gesperrt. Die DNS-Abfragen im Test hatten einen Timeout. Die Tarifdaten und Registrierung müssen am konkreten Anschluss geprüft werden. [Telekom Hilfe](https://www.telekom.de/hilfe/) · [Telekom für Geschäftskunden](https://geschaeftskunden.telekom.de/)

~~~sh
asterisk -rx 'pjsip show registrations'
asterisk -rx 'pjsip show endpoint sondercall-provider'
asterisk -rx 'dialplan show sondercall-incoming'
journalctl -u sondercall-asterisk -n 40 --no-pager
~~~

Registrierung, eingehenden Kontext, Caller-ID, Sprache und DTMF einzeln testen. Temporäre SIP-/AGI-Diagnose kann Rufnummern oder SIP-Daten zeigen. Mitschnitte lokal behandeln und die Diagnose danach abschalten.

### Telefonablauf

1. Von der hinterlegten Nummer anrufen. Die Begrüßung nennt das erkannte persönliche Rufzeichen. `9` startet eine neue Aktivierung, `8` führt zur Absage, `0` beendet den Anruf. Mit `1` für heute oder `2` für morgen entfallen beide Datumsangaben. Für Buchungen über Mitternacht die `9` wählen. `*` erklärt die Bedienung und wiederholt die Frage. Ab Beginn der Buchung kann immer nur ein Anrufer einen Termin eingeben. Weitere Buchungsanrufe hören eine Besetztansage. Änderungen und Absagen vor Beginn per E-Mail gehen an qso@dl1250pb.de. DL1250PB erst nach der Bestätigung per E-Mail und nur im eingetragenen Zeitraum nutzen.
2. Startdatum `TTMMJJ`, Startzeit `HHMM`, Enddatum `TTMMJJ`, Endzeit `HHMM` wählen. `JJ` bedeutet `20JJ`. Bei vollständiger Ziffernzahl ist keine Raute nötig. Vergangene Zeitpunkte und doppelte oder fehlende Stunden beim Zeitwechsel werden abgelehnt. Mehrtägige Buchungen und Jahreswechsel sind möglich.
3. Optional das Band zweistellig und die Betriebsart einstellig wählen. `#` überspringt die jeweilige Angabe. Nach einer Kombination fügt `1` eine weitere hinzu, `#` führt zur Zusammenfassung.

   | Band | Code | Band | Code |
   | --- | --- | --- | --- |
   | 70 cm | 07 | 2 m | 02 |
   | 10 m | 10 | 12 m | 12 |
   | 15 m | 15 | 17 m | 17 |
   | 20 m | 20 | 30 m | 30 |
   | 40 m | 40 | 60 m | 60 |
   | 80 m | 80 | QO100 | 99 |

   Betriebsarten `1` SSB, `2` CW, `3` FM, `4` FT8, `5` FT4, `6` sonstige digitale Betriebsarten (`DIGI` im Kalender), `7` SAT.
4. `1` bestätigt verbindlich, `2` wiederholt die Eingabe, `0` bricht ab. Für Korrekturen wähle `3` (Startdatum), `4` (Startzeit), `5` (Enddatum), `6` (Endzeit) oder `7` (Band und Betriebsart neu eingeben). Weiterhin gültige Zeitangaben bleiben erhalten.
5. Bei einer Überschneidung sucht das System den nächstmöglichen gleich langen Zeitraum mit Beginn innerhalb von 24 Stunden nach dem gewünschten Start. Bestätige den Vorschlag erneut mit `1`. Erst dann prüft das System die Verfügbarkeit erneut und trägt den Termin bei freiem Zeitraum ein.

Die Kollisionsprüfung und das Schreiben erfolgen unter einer prozesssicheren Sperre, erst nach `1`. Vor dem Schreiben werden Freigabe und Uhrzeit erneut geprüft. Nicht lesbare Kalendereinträge verhindern eine neue Buchung. Absagen und leere Intervalle blockieren nicht. Eine lokale Sperre auf einer einzelnen aktiven Instanz kann manuelle CalDAV-Schreibzugriffe anderer Nutzer nicht koordinieren. Weitere Nutzer deshalb auf Leserechte beschränken. Manuelles Bearbeiten erfordert eine abgestimmte Wartungssperre und abgelaufene Gespräche.

### Telefonische Absage

Von der Rufnummer anrufen, mit der der Termin gebucht wurde. `8` wählen und die ersten drei Ziffern des Absagecodes eingeben. Nach der Ansage die letzten drei Ziffern eingeben. `#` bricht die Codeeingabe ab. Nach der Terminansage sagt `1` verbindlich ab. `0` lässt den Termin bestehen. Nach fünf falschen Codes innerhalb von 15 Minuten muss die Rufnummer bis zum Ablauf der Frist warten. Für Änderungen und Absagen ohne zuordenbaren Code ist vor Beginn qso@dl1250pb.de zuständig. Ab dem Startzeitpunkt bleiben Buchungen im Telefonkalender bestehen.

Bei einer bestätigten Absage prüft der Dienst die Termineigenschaften und löscht den unveränderten Termin mit einer CalDAV-Vorbedingung. Erst wenn der Kalender das Löschen bestätigt, wird der Zeitraum am Telefon als frei gemeldet. Ausstehende Mails zum Termin werden verworfen. Das Nextcloud-Dienstkonto benötigt dafür Löschrechte auf dem Kalender.

### Erster Testanruf

1. Von einer Nummer aus anrufen, die in der Webverwaltung als „Freigegeben“ markiert ist und deren Rufnummer am Asterisk-Kanal ankommt. Für den Test eine Teilnehmer-E-Mail hinterlegen, die sich von der Kalenderadresse unterscheidet.
2. Einen freien Zeitraum in der Zukunft buchen. Für den Test beider Erinnerungen einen Termin mit mehr als sieben Tagen Vorlauf wählen.
3. Direkt in Nextcloud das OP-Rufzeichen als Titel und die Band-/Betriebsartangaben in der Beschreibung prüfen. Jede Kombination steht auf einer eigenen Zeile.

   ```text
   10m SSB
   10m FT8
   70cm SSB
   ```

   Beide Bestätigungspostfächer und bei Bedarf die [Mailwarteschlange](#nextcloud-und-smtp) prüfen. Der öffentliche Kalender übernimmt den Termin beim nächsten Abgleich.
4. Eine identische Buchung darf keinen zweiten Termin anlegen. Eine andere, kollidierende Buchung muss scheitern. Eine direkt anschließende Buchung ist erlaubt.
5. Den eigenen Testtermin vor Beginn mit Taste `8` und dem Code aus der Teilnehmermail absagen. Prüfen, ob der Termin aus Nextcloud verschwindet und ob Teilnehmer und Kalenderadresse die Absagebestätigung erhalten.

Eine Konfigurationssicherung zuerst in einem Testcontainer importieren. Dort SIP-Registrierung, Nextcloud, SMTP und einen vollständigen Anruf mit den vorgesehenen Konten prüfen, bevor der Stand in Betrieb geht.

### Ansagen

Piper erzeugt die deutschen Ansagen mit dem Thorsten-Medium-Modell lokal auf dem Server. Der Installer richtet die Stimme nach dem Anwendungsupdate in einer eigenen Umgebung ein. Fehlt die Stimme oder schlägt Piper fehl, übernimmt eSpeak NG. Falls die Stimme getrennt nachinstalliert werden soll, als root im Checkout `bash deploy/install-voice.sh` ausführen. Unter **Status → Telefonstimme** steht, ob das Modell und die Laufzeit eingerichtet sind. SoX konvertiert die Ansagen in Mono-WAV mit 8000 Hz und 16 Bit. Eigene Aufnahmen haben Vorrang. Sie liegen im geschützten Verzeichnis /var/lib/sondercall-audio/recorded/. Dateiname ist SHA-256 des exakten UTF-8-Texts ohne abschließenden Zeilenumbruch. [Piper](https://github.com/OHF-Voice/piper1-gpl) · [Thorsten-Voice](https://github.com/thorstenMueller/Thorsten-Voice) · [Modellarchiv](https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models)

~~~sh
phrase='Die Reservierung ist gerade wegen Wartungsarbeiten nicht verfügbar. Bitte rufe später erneut an.'
id=$(printf '%s' "$phrase" | sha256sum | cut -d ' ' -f 1)
sox aufnahme.wav -r 8000 -c 1 -b 16 -e signed-integer /tmp/sondercall-prompt.wav
install -o root -g asterisk -m 0640 /tmp/sondercall-prompt.wav "/var/lib/sondercall-audio/recorded/$id.wav"
~~~

## Überwachung und externe Sicherung

Der Mail-Timer prüft etwa alle fünf Minuten SIP, Nextcloud, SMTP, freien Speicher, RAM und Zeitsynchronisation. Warnungen erscheinen in der Übersicht und werden bei Statusänderung an die Kalenderadresse gestellt. Bei SMTP-Ausfall wartet die E-Mail auf die Wiederherstellung. Im LXC auch die Uhr des Proxmox-Hosts prüfen.

Für die tägliche verschlüsselte Sicherung einen eigenen externen Datenträger oder eine Netzwerkfreigabe unter `/mnt/sondercall-backup` einhängen. Als root einmalig initialisieren und einen Probelauf ausführen.

~~~sh
/usr/local/lib/sondercall/backup init
systemctl start sondercall-backup.service
/usr/local/lib/sondercall/backup list
~~~

Den Schlüssel `/root/.sondercall-backup-key` zusätzlich separat sichern. Ohne ihn sind die Restic-Snapshots unlesbar. Der Timer startet um 03:15 Uhr. Er sichert SQLite, Commit-ID, Serverkonfiguration einschließlich S/MIME-Schlüssel und eigene Ansagen. Er prüft das Repository, liest die SQLite-Datei zurück und vergleicht Inhalt und Integrität. Die Übersicht zeigt die letzten sieben Snapshots. Die Aufbewahrung auf dem externen Ziel selbst verwalten. Nextcloud benötigt eine eigene Sicherung.

`/usr/local/lib/sondercall/backup restore` fragt die Snapshot-ID ab und stellt die geprüfte Kopie in einem neuen Verzeichnis unter `/var/backups` bereit. Vor dem Einspielen die Dienste anhalten und den Kalender abgleichen. Für eine frühere kompatible Softwareversion im geprüften Git-Checkout `bash deploy/restore-release.sh` verwenden. Der Assistent verlangt einen früheren Commit mit gleichem Schema und gleichen Systemdateien und verwendet den regulären Installer. Für abweichende Schemata die manuelle Rückkehr weiter unten beachten.

## Aktualisieren

`repository` und `branch` in /etc/sondercall/config.toml sind auf das Projekt-Repository und `main` voreingestellt. Auch bei Installation per PuTTY bezieht der Update-Worker neue Stände von dort. Für öffentliche Repositories HTTPS verwenden. Bei privatem Repository `git@github.com:OWNER/REPO.git` und einen nur lesenden Deploy Key für genau dieses Repository setzen. Keine Schreibrechte für Dienstbenutzer vergeben. SSH-Hostschlüssel gegen offizielle Fingerabdrücke prüfen. [GitHub SSH-Fingerabdrücke](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

~~~sh
install -d -o root -g sondercall -m 0750 /etc/sondercall/ssh
install -o sondercall-update -g sondercall -m 0600 /PFAD/ZUM/DEPLOY_KEY /etc/sondercall/ssh/github_deploy_key
install -o root -g sondercall -m 0640 /PFAD/ZU/GEPRUEFTEN_HOST_KEYS /etc/sondercall/ssh/github_known_hosts
systemctl restart sondercall-web sondercall-update
~~~

1. Im Webinterface **Auf Updates prüfen** wählen, Versionsnummer, Ziel-Commit und die letzten Änderungsmeldungen prüfen und **Update installieren** klicken. Die Fortschrittsanzeige aktualisiert sich im offenen Tab.
2. Der getrennte Worker prüft zuerst die Systemdateien. Für ein Webupdate installiert er die Abhängigkeiten in einer eigenen virtuellen Umgebung und testet den Stand im Wartungsmodus. Vor der Aktivierung wartet er standardmäßig bis zu 180 Sekunden auf bereits laufende Gespräche und Schreibvorgänge.
3. Nach SQLite-Backup und Migration schaltet er den aktiven Verweis atomar um, startet die Webverwaltung neu und vergleicht den laufenden Commit direkt über die lokale HTTP-Verbindung. Asterisk bleibt aktiv. Neue Aufrufe des AGI und Mailers verwenden danach den aktiven Stand.
4. Bei „Bereits aktuell“ gibt es keinen Neustart. Bei einer fehlgeschlagenen Aktivierung wird der vorherige Stand samt SQLite-Backup wiederhergestellt und geprüft. Wenn der Rückfall selbst scheitert, bleiben Buchungen und Änderungen gesperrt und der Worker versucht es erneut. Nach einem Erfolg werden der aktive und der vorherige Release-Stand sowie die fünf jüngsten automatischen SQLite-Sicherungen behalten.

Änderungen unter `deploy/`, am Update-Worker, am SIP-Statussammler oder am SIP-Helfer sind Systemänderungen. Der Worker bricht die automatische Aktivierung ab. Dafür den [Installer im bestehenden LXC erneut ausführen](#einstellungen-im-web). Er aktiviert den neuen Stand erst nach Sicherung und Migration. Wenn Gespräche oder Änderungen laufen, endet der Versuch mit einem Hinweis zum erneuten Start.

### Dienste und Pfade

| Pfad oder Dienst | Betrieb |
| --- | --- |
| /opt/sondercall/releases/ und /opt/sondercall/current | Der Update-Benutzer verwaltet Releases und Symlink. Web und AGI haben Lesezugriff. |
| /etc/sondercall/ und /etc/asterisk/ | Root-gepflegte Geheimnisse und lokale Konfiguration. Anwendungsdatei für Gruppe sondercall, SIP-Passwort nur für die Asterisk-Gruppe. |
| /usr/local/lib/sondercall/ | Root-geschützte Launcher und stabiler Update-Bootstrap. Der Worker darf über sudo ausschließlich die Web-Unit neu starten. |
| /var/lib/sondercall/ | SQLite mit Rufnummern, E-Mails, Zugriffsdaten für Nextcloud und SMTP, Passwort-Hash, Mailwarteschlange und Update-Status. Die private SIP-Anfrage liegt in `sip-request.json`. |
| /var/backups/sondercall/ | Automatische konsistente SQLite-Sicherungen, vom Update-Worker verwaltet. |
| /var/lib/sondercall-audio/ | Temporäre Dateien gehören Asterisk. Eigene Aufnahmen pflegt root. |
| /var/lib/sondercall-sip/ | Status und Prüfzeitpunkt der SIP-Registrierung, ohne Kontodaten. |
| /var/lib/sondercall-sip-config/ | Geschützte SIP-Sicherungen und Ergebnis der letzten Web-Übernahme. |
| nginx und sondercall-sip-status.timer | Bei Neuinstallationen stellt Nginx die Verwaltung auf Port 443 bereit. Der SIP-Timer liest den Registrierungsstatus als Asterisk-Benutzer. |
| sondercall-web und sondercall-mail | Web und Mail laufen als sondercall-web. |
| sondercall-update und sondercall-asterisk | Getrennte Dienste als sondercall-update bzw. asterisk. |

~~~sh
systemctl status nginx sondercall-web sondercall-update sondercall-mail.timer sondercall-asterisk sondercall-sip-status.timer
curl --fail http://127.0.0.1/health
journalctl -u nginx -u sondercall-web -u sondercall-update -u sondercall-mail -n 60 --no-pager
~~~

### Sicherung, Wartung und manueller Rückfall

Unter **Einstellungen → Konfiguration exportieren** ein unabhängiges Sicherungskennwort ab zwölf Zeichen vergeben, das Betreiberpasswort bestätigen und die verschlüsselte ZIP-Datei (.enc) herunterladen. Sie enthält die lokale `config.toml`, die wirksamen Einstellungen als JSON, Rufnummernzuordnungen, gespeicherte Web-SIP-Daten und eine Konfigurationsdatenbank mit Web-Einstellungen und Betreiberkonto. Im Export liegen Zugangsdaten. Für den Download den SSH-Tunnel oder internes HTTPS verwenden und die Datei geschützt aufbewahren.

Unter **Einstellungen → Konfiguration importieren** die .enc-Datei mit Sicherungskennwort oder ein früheres ZIP wählen, Betreiberpasswort eingeben und die Übernahme bestätigen. Der Import ersetzt die Web-Einstellungen und Rufnummernzuordnungen. Enthaltene Web-SIP-Einstellungen werden zur Übernahme durch Asterisk vorgemerkt. Vor dem Import legt der Dienst eine geschützte ZIP-Sicherung im Verzeichnis `/var/lib/sondercall/config-import-backups/` ab. Beim Wechsel in einen neuen Container dort zuerst das Betreiberpasswort und den lokalen Dienstzugriff einrichten. Für ein vollständiges Rückspielen von Laufzeitdaten und manuell gepflegten Dateien siehe die folgenden Schritte.

Für einen Export mit den tatsächlichen Asterisk-Dateien und der lokalen Projektkonfiguration als root im Container ausführen.

~~~sh
cd /opt/sondercall/current &&
.venv/bin/python -m sondercall.manage export-config --destination /root/sondercall-konfiguration.zip
~~~

Dieses ZIP enthält zusätzlich `system-config.tar.gz` mit `/etc/asterisk/` und `/etc/sondercall/`. Für Mailwarteschlange, Laufzeitdaten und eigene Ansagen die folgenden Sicherungsschritte verwenden.

Online-Backup mit der SQLite-Backup-API erstellen. Konfiguration, Ansagen und Commit separat sichern. Die Dateien enthalten personenbezogene Angaben und Geheimnisse. Rechte begrenzen und extern verschlüsselt aufbewahren.

~~~sh
umask 077
install -d -m 0700 /root/sondercall-backup
backup_dir=$(mktemp -d /root/sondercall-backup/stand-XXXXXXXX) &&
    cd /opt/sondercall/current &&
    .venv/bin/python -m sondercall.manage backup --destination "$backup_dir/state.sqlite3" &&
    .venv/bin/python -m sondercall.manage export-config --destination "$backup_dir/configuration.zip" &&
    cat COMMIT > "$backup_dir/release" &&
    tar -C / -czf "$backup_dir/recorded.tar.gz" var/lib/sondercall-audio/recorded
~~~

Für die vollständige Wiederherstellung dient `state.sqlite3` aus dem Sicherungsverzeichnis. `configuration.zip` enthält die Web-SIP-Einstellungen und im eingebetteten `system-config.tar.gz` die Systemdateien. `recorded.tar.gz` enthält die eigenen Ansagen.

Für den Regelbetrieb empfiehlt sich eine tägliche Sicherung der konsistenten SQLite-Datenbank, der lokalen Konfiguration und der eigenen Ansagen. Zusätzlich vor größeren Änderungen sichern. Als zweite Kopie eignet sich ein verschlüsseltes Backup auf einem anderen Host oder in einem getrennten Cloud-Konto. Die Dateien vor der Übertragung verschlüsseln und den Wiederherstellungsschlüssel separat sichern. Den Kalender auf dem Nextcloud-Server ebenfalls sichern und das Rückspielen zunächst in einem separaten Container üben.

Für eine manuelle Kalenderänderung laufendes Update beenden, Update-Worker stoppen und `touch /var/lib/sondercall/maintenance` ausführen. Dann anhand `asterisk -rx 'core show channels count'` auslaufende Anrufe prüfen. Erst danach den Kalender bearbeiten. Zum Beenden der Wartung die eigene Sperrdatei entfernen und den Worker wieder starten.

Für manuellen Rückfall ein vorhandenes Zielrelease und dessen passende SQLite-Sicherung wählen. Nach automatischem fehlgeschlagenem Update findet sich die Sicherung unter /var/backups/sondercall/job-*.sqlite3. Beim Rückspielen können seit der Sicherung erfolgte lokale Änderungen sowie Zustellstatus verloren gehen. Nextcloud-Einträge werden durch die Wiederherstellung der SQLite-Datei nicht geändert. Für eine Wiederherstellung in einen frisch installierten Container die passende Konfiguration und Audioaufnahmen aus dem gesicherten Archiv gezielt nach /etc/sondercall, /etc/asterisk und /var/lib/sondercall-audio/recorded übernehmen, Eigentümer und Rechte gegen die Tabelle prüfen, dann SQLite offline zurückspielen.

~~~sh
touch /var/lib/sondercall/maintenance
# Warten, bis laufende Gespräche fertig sind.
systemctl stop sondercall-update sondercall-mail.timer sondercall-mail.service sondercall-web
before='<vollständiger-commit>'
snapshot='/var/backups/sondercall/job-<auftrags-id>.sqlite3'
test -f "/opt/sondercall/releases/$before/COMMIT" || exit 1
cd "/opt/sondercall/releases/$before"
.venv/bin/python -m sondercall.manage restore-offline \
    --database "$snapshot" --destination /var/lib/sondercall/state.sqlite3
ln -s "releases/$before" /opt/sondercall/.manual-current
mv -Tf /opt/sondercall/.manual-current /opt/sondercall/current
systemctl start sondercall-web
curl --fail http://127.0.0.1:8765/health
~~~

Erst wenn /health tatsächlich den vorgesehenen Commit meldet, ein gegebenenfalls vorhandenes /var/lib/sondercall/recovery.json geschützt für die weitere Diagnose archivieren. Eine Update-Sicherung kann einen offenen Auftrag enthalten. Diesen vor dem Neustart des Workers als beendet markieren:

~~~sh
.venv/bin/python - <<'PY'
from sondercall.settings import Settings
from sondercall.storage import db
with db(Settings.load().db) as connection:
    connection.execute("UPDATE jobs SET phase='Manuell zurückgefallen', finished=CURRENT_TIMESTAMP WHERE finished IS NULL")
PY
rm -f /var/lib/sondercall/maintenance
systemctl start sondercall-update sondercall-mail.timer
~~~

## Entwicklung

~~~sh
python3 -m venv .venv
.venv/bin/pip install --only-binary=:all: -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m sondercall.manage verify
bash -n deploy/install.sh && bash -n deploy/install-asterisk.sh && bash -n deploy/install-voice.sh && bash -n tools/build-putty-installer.sh
~~~

Tests verwenden synthetische Rufnummern, lokale Git-Repositories sowie Kalender- und SMTP-Dienste auf Loopback mit Testzertifikat. Der Update-Test schaltet echte Release-Verzeichnisse um. Der Dienstadapter ersetzt systemd. Für die Inbetriebnahme sind Anruf, echte Nextcloud-Testbuchung, SMTP-Zustellung und das erste echte Remote-Update wie oben beschrieben zu prüfen.

Technische Referenzen: [Asterisk AGI](https://github.com/asterisk/asterisk/blob/22/res/res_agi.c) · [PJSIP-Konfigurationsmuster](https://github.com/asterisk/asterisk/blob/22/configs/samples/pjsip.conf.sample) · [Python-CalDAV](https://caldav.readthedocs.io/) · [RFC 4791](https://www.rfc-editor.org/rfc/rfc4791) · [RFC 5545](https://www.rfc-editor.org/rfc/rfc5545) · [Nextcloud Kalender](https://docs.nextcloud.com/server/latest/user_manual/en/groupware/calendar.html) · [Flask-Sicherheit](https://flask.palletsprojects.com/en/stable/web-security/).
