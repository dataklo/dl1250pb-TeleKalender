CREATE TABLE call_log (
 id INTEGER PRIMARY KEY, at INTEGER NOT NULL DEFAULT (unixepoch()),
 number TEXT NOT NULL, call TEXT NOT NULL,
 access TEXT NOT NULL CHECK(access IN ('allowed','blocked','unknown','withheld'))
);
CREATE TRIGGER call_log_retention AFTER INSERT ON call_log BEGIN
 DELETE FROM call_log WHERE id <= NEW.id - 50;
END;
