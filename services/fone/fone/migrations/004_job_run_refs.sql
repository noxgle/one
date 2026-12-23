-- Faza 6 (T019): jawne referencje job -> run/graph ONE.
-- FONE nie przechowuje DAG: wyłącznie nullable referencje na identyfikatory ONE.
ALTER TABLE jobs ADD COLUMN one_run_id TEXT;
ALTER TABLE jobs ADD COLUMN graph_id TEXT;
