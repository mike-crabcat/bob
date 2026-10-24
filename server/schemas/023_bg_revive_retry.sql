-- Delayed keep-alive retries (2026-10-25). After the 23 Oct power cut,
-- frigate-watchd was revived at boot while Frigate itself was still coming
-- up; it died, the immediate restart failed too, and the watcher gave up
-- for good (one alert, no running row left to revisit). Now a failed
-- restart — or a crash loop past the hourly start cap — parks the dead row
-- with revive_at; the watcher retries at growing delays and alerts the
-- owner only when those run out. revive_attempts counts delayed retries
-- and carries forward to the row a retry starts (reset once a run proves
-- stable).
ALTER TABLE bg_jobs ADD COLUMN revive_at TEXT;
ALTER TABLE bg_jobs ADD COLUMN revive_attempts INTEGER NOT NULL DEFAULT 0;
CREATE INDEX idx_bg_jobs_revive_at ON bg_jobs(revive_at) WHERE revive_at IS NOT NULL;
