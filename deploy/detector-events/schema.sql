CREATE TABLE IF NOT EXISTS ticks (
  source TEXT NOT NULL CHECK(source IN ('jin10','gdelt')),
  slot INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('shadow','claimed','accepted','rejected','unknown')),
  PRIMARY KEY(source, slot)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ticks_expiry ON ticks(slot);
