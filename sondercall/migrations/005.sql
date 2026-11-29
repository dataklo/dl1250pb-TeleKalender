CREATE TABLE telephone_bookings (
 uid TEXT PRIMARY KEY, number TEXT NOT NULL, call TEXT NOT NULL, recipient TEXT NOT NULL,
 starts INTEGER NOT NULL, ends INTEGER NOT NULL, nonce TEXT NOT NULL,
 cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
 delete_calendar TEXT NOT NULL DEFAULT '', delete_url TEXT NOT NULL DEFAULT ''
);
CREATE INDEX telephone_bookings_owner ON telephone_bookings(number, call, starts);
CREATE TABLE cancellation_attempts (number TEXT NOT NULL, time INTEGER NOT NULL);
CREATE INDEX cancellation_attempts_number ON cancellation_attempts(number, time);
