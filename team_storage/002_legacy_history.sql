-- Applied conditionally when these compatibility tables exist, also after later facade initialization.
ALTER TABLE messages ADD COLUMN deleted_at TEXT;
ALTER TABLE deleted_messages ADD COLUMN deleted_at TEXT;
ALTER TABLE text_meetings ADD COLUMN deleted_at TEXT;
ALTER TABLE text_meetings ADD COLUMN invalidated_at TEXT;
