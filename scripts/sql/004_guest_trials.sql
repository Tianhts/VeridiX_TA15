BEGIN;

CREATE TABLE IF NOT EXISTS public.guest_trial_sessions (
    id uuid PRIMARY KEY,
    credential_hash varchar(64) UNIQUE NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS public.guest_trial_attempts (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES public.guest_trial_sessions(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    status varchar(10) NOT NULL,
    created_at timestamptz NOT NULL,
    completed_at timestamptz,
    CONSTRAINT uq_guest_trial_request UNIQUE (session_id, request_id),
    CONSTRAINT ck_guest_trial_status CHECK (status IN ('pending', 'completed', 'failed')),
    CONSTRAINT ck_guest_trial_completed_at CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS ix_guest_trial_attempts_completed_at ON public.guest_trial_attempts (completed_at);

ALTER TABLE public.guest_trial_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.guest_trial_attempts ENABLE ROW LEVEL SECURITY;

COMMIT;
