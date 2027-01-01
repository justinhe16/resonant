-- 043 (PER-387): a run's prompt-cache tokens, beside ``tokens_in`` and ``tokens_out``, so its
-- whole token count (the four kinds Claude reports: input, output, cache reads and cache
-- writes) can be added up again from the row. Counted while the session works, per assistant
-- message, and settled to each ``result`` (runners/metering.py); summed over a run's sessions.
-- NULL for a run that has reported none and every run before this.
ALTER TABLE runs ADD COLUMN tokens_cache_read INTEGER;
ALTER TABLE runs ADD COLUMN tokens_cache_write INTEGER;
