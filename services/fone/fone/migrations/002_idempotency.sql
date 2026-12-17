-- Faza 4, wersja 2: idempotencja promptów.
-- Częściowy indeks UNIQUE pozwala na wiele jobów bez klucza (NULL).

ALTER TABLE jobs ADD COLUMN idempotency_key TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency_key
    ON jobs(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
