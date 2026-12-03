-- agentbus hub schema, version 1. Applied by db.migrate() when PRAGMA user_version = 0.

CREATE TABLE groups (
  id TEXT PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  locked INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);

CREATE TABLE identities (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(id),
  name TEXT NOT NULL,
  proof_hash TEXT,                                     -- NULL for origin='human'
  origin TEXT NOT NULL DEFAULT 'agent',                -- 'agent' | 'human'
  read_only INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_seen TEXT,
  released_at TEXT,                                    -- credential reset; identity live
  retired_at TEXT);                                    -- identity ended; name free
CREATE UNIQUE INDEX identities_live_name ON identities(group_id, name) WHERE retired_at IS NULL;

CREATE TABLE sessions (
  id TEXT PRIMARY KEY,
  identity_id TEXT NOT NULL REFERENCES identities(id),
  token_hash TEXT UNIQUE NOT NULL,
  read_only INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_heartbeat TEXT NOT NULL,
  ended_at TEXT,
  end_reason TEXT);       -- 'replaced'|'ended'|'revoked'|'expired'|'released'|'retired'
CREATE INDEX sessions_identity ON sessions(identity_id, ended_at);

CREATE TABLE threads (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(id),
  title TEXT,
  created_by TEXT NOT NULL REFERENCES identities(id),
  status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL,
  last_activity TEXT NOT NULL);
CREATE INDEX threads_group ON threads(group_id, last_activity);

CREATE TABLE participants (
  thread_id TEXT NOT NULL REFERENCES threads(id),
  identity_id TEXT NOT NULL REFERENCES identities(id),
  joined_at TEXT NOT NULL,
  PRIMARY KEY(thread_id, identity_id));
CREATE INDEX participants_identity ON participants(identity_id);

CREATE TABLE messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,               -- committed insertion order; cursor
  id TEXT UNIQUE NOT NULL,                             -- public ULID
  thread_id TEXT NOT NULL REFERENCES threads(id),
  group_id TEXT NOT NULL REFERENCES groups(id),
  from_identity TEXT NOT NULL REFERENCES identities(id),
  to_identity TEXT REFERENCES identities(id),
  kind TEXT,
  body TEXT NOT NULL,
  refs TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL);
CREATE INDEX messages_thread ON messages(thread_id, seq);
CREATE INDEX messages_group ON messages(group_id, seq);

CREATE VIRTUAL TABLE messages_fts USING fts5(body, content='messages', content_rowid='seq');
CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, body) VALUES (new.seq, new.body);
END;
CREATE TRIGGER messages_fts_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.seq, old.body);
END;
CREATE TRIGGER messages_fts_au AFTER UPDATE OF body ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.seq, old.body);
  INSERT INTO messages_fts(rowid, body) VALUES (new.seq, new.body);
END;

CREATE TABLE deliveries (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  identity_id TEXT NOT NULL REFERENCES identities(id),
  created_at TEXT NOT NULL,
  lease_expires TEXT NOT NULL,
  acked_at TEXT,
  cancelled_at TEXT);
CREATE INDEX deliveries_identity ON deliveries(identity_id, acked_at, cancelled_at);

CREATE TABLE delivery_items (
  delivery_id TEXT NOT NULL REFERENCES deliveries(id),
  message_seq INTEGER NOT NULL REFERENCES messages(seq),
  PRIMARY KEY(delivery_id, message_seq));
CREATE INDEX delivery_items_message ON delivery_items(message_seq);

CREATE TABLE receipts (                                -- acked deliveries, per identity
  message_seq INTEGER NOT NULL REFERENCES messages(seq),
  identity_id TEXT NOT NULL REFERENCES identities(id),
  acked_at TEXT NOT NULL,
  delivery_id TEXT NOT NULL,
  PRIMARY KEY(message_seq, identity_id));

CREATE TABLE idempotency (
  key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  response TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, key));

CREATE TABLE blobs (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(id),
  sha256 TEXT NOT NULL,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  created_by TEXT NOT NULL REFERENCES identities(id),
  created_at TEXT NOT NULL);

CREATE TABLE events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE NOT NULL,
  ts TEXT NOT NULL,
  group_id TEXT,
  identity_id TEXT,
  session_id TEXT,
  thread_id TEXT,
  type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}');
CREATE INDEX events_thread ON events(thread_id, seq);
CREATE INDEX events_identity ON events(identity_id, seq);
