-- Faza 4, wersja 3: metadane transkryptu joba.
-- events_count liczy wszystkie eventy (także po obcięciu), a
-- transcript_truncated oznacza, że pełny zapis przekroczył limit bajtów.

ALTER TABLE jobs ADD COLUMN events_count INTEGER NOT NULL DEFAULT 0;

ALTER TABLE jobs ADD COLUMN transcript_truncated INTEGER NOT NULL DEFAULT 0;
