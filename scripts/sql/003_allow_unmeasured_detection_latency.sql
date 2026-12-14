BEGIN;

SET LOCAL lock_timeout = '3s';
ALTER TABLE public.prediction_logs ALTER COLUMN latency_seconds DROP NOT NULL;

COMMIT;
