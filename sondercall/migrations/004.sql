ALTER TABLE notifications RENAME TO notifications_previous;
CREATE TABLE notifications (
 uid TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('confirmation','reminder','reminder_week')),
 recipient TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL,
 title TEXT NOT NULL, due INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sent','discarded')),
 PRIMARY KEY(uid,kind,recipient)
);
INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due,state)
 SELECT uid,kind,recipient,starts,ends,title,due,state FROM notifications_previous;
INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due)
 SELECT uid,'reminder_week',recipient,starts,ends,title,starts-604800
 FROM notifications_previous
 WHERE kind='reminder' AND state='pending' AND starts-604800 > unixepoch();
DROP TABLE notifications_previous;
CREATE INDEX notifications_due ON notifications(state,due);
