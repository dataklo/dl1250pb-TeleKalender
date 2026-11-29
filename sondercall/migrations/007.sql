CREATE TABLE activity (
 id INTEGER PRIMARY KEY, at INTEGER NOT NULL DEFAULT (unixepoch()), event TEXT NOT NULL
);
CREATE TRIGGER activity_retention AFTER INSERT ON activity BEGIN
 DELETE FROM activity WHERE id <= NEW.id - 250;
END;
CREATE TRIGGER activity_new_job AFTER INSERT ON jobs BEGIN
 INSERT INTO activity(event) VALUES('Software-Update · ' || NEW.phase);
END;
CREATE TRIGGER activity_job_phase AFTER UPDATE OF phase ON jobs WHEN OLD.phase != NEW.phase BEGIN
 INSERT INTO activity(event) VALUES('Software-Update · ' || NEW.phase);
END;
