CREATE TABLE groups_policy(name TEXT PRIMARY KEY, allow_booking INTEGER NOT NULL, allow_cancel INTEGER NOT NULL);
INSERT INTO groups_policy VALUES ('Standard',1,1);
CREATE TABLE profiles(call TEXT PRIMARY KEY, group_name TEXT NOT NULL, valid_from INTEGER, valid_until INTEGER, max_minutes INTEGER NOT NULL, max_open INTEGER NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE journal(id INTEGER PRIMARY KEY, at INTEGER DEFAULT (unixepoch()), action TEXT NOT NULL);
CREATE TABLE mail_text(kind TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE security(id INTEGER PRIMARY KEY CHECK(id=1), otp TEXT DEFAULT '', last_step INTEGER DEFAULT -1, retention INTEGER DEFAULT 30);
INSERT INTO security(id) VALUES(1);
CREATE TABLE reservations(uid TEXT PRIMARY KEY, call TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL, details TEXT NOT NULL, cancelled INTEGER DEFAULT 0);
CREATE INDEX reservation_start ON reservations(starts);
CREATE TABLE outcomes(at INTEGER DEFAULT (unixepoch()), result TEXT NOT NULL);
CREATE TRIGGER mark_cancel AFTER UPDATE OF cancelled ON telephone_bookings WHEN NEW.cancelled=1 BEGIN
 UPDATE reservations SET cancelled=1 WHERE uid=NEW.uid;
END;
CREATE TRIGGER audit_number AFTER UPDATE ON numbers BEGIN
 INSERT INTO journal(action) VALUES('Zuordnung geändert · ' || OLD.call || ' → ' || NEW.call || ' · ' || CASE NEW.active WHEN 1 THEN 'aktiv' ELSE 'gesperrt' END);
END;
CREATE TRIGGER audit_add AFTER INSERT ON numbers BEGIN
 INSERT INTO journal(action) VALUES('Zuordnung angelegt · ' || NEW.call);
END;
CREATE TRIGGER audit_remove AFTER DELETE ON numbers BEGIN
 INSERT INTO journal(action) VALUES('Zuordnung entfernt · ' || OLD.call);
END;
