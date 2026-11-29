ALTER TABLE numbers ADD COLUMN email TEXT NOT NULL DEFAULT '';
CREATE TABLE notifications (
 uid TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('confirmation','reminder')),
 recipient TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL,
 title TEXT NOT NULL, due INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sent','discarded')),
 PRIMARY KEY(uid,kind,recipient)
);
CREATE INDEX notifications_due ON notifications(state,due);
