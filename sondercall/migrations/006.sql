ALTER TABLE notifications RENAME TO notifications_previous;
CREATE TABLE notifications (
 uid TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('confirmation','reminder','reminder_week','cancellation','code_update')),
 recipient TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL,
 title TEXT NOT NULL, due INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sent','discarded')),
 PRIMARY KEY(uid,kind,recipient)
);
INSERT INTO notifications SELECT * FROM notifications_previous;
DROP TABLE notifications_previous;
CREATE INDEX notifications_due ON notifications(state,due);

-- Backfill only when the earlier participant address identifies one active number.
WITH owners AS (
 SELECT m.uid, n.number, m.title, m.recipient, m.starts, m.ends
 FROM notifications m JOIN numbers n ON n.call=m.title AND n.email=m.recipient AND n.active=1
 WHERE m.kind='confirmation' AND m.state IN ('pending','sent') AND m.starts>unixepoch()
 GROUP BY m.uid HAVING count(*)=1
)
INSERT OR IGNORE INTO telephone_bookings(uid,number,call,recipient,starts,ends,nonce)
 SELECT uid,number,title,recipient,starts,ends,lower(hex(randomblob(16)))
 FROM owners;

INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due)
 SELECT b.uid,'code_update',b.recipient,b.starts,b.ends,b.call,unixepoch()
 FROM telephone_bookings b
 WHERE b.cancelled=0 AND b.starts>unixepoch() AND NOT EXISTS (
   SELECT 1 FROM notifications n
   WHERE n.uid=b.uid AND n.recipient=b.recipient AND n.kind='confirmation' AND n.state='pending'
 );
