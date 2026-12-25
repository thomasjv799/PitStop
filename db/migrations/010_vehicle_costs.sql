-- What each renewal cost.
--
-- This has to be run by hand on the hosted database, like every migration
-- here. Until it is, the costs page says so and renewals still save; only the
-- amount is lost.
--
--     psql "$DATABASE_URI" -f db/migrations/010_vehicle_costs.sql
--
-- Safe to run again. A cost belongs to its vehicle, so deleting the vehicle
-- deletes its costs; archiving it keeps them.

CREATE TABLE IF NOT EXISTS public.vehicle_costs (
    id           BIGSERIAL PRIMARY KEY,
    vehicle_id   INTEGER NOT NULL REFERENCES public.vehicles(id) ON DELETE CASCADE,
    expiry_field TEXT NOT NULL CHECK (expiry_field IN (
                     'insurance_valid_until', 'pucc_valid_until', 'fitness_valid_until',
                     'mv_tax_valid_until', 'permit_valid_until')),
    -- Postgres sorts NaN above every number, so ">= 0" alone lets it in.
    amount       NUMERIC(12, 2) NOT NULL CHECK (amount >= 0 AND amount <> 'NaN'),
    paid_on      DATE NOT NULL,
    note         TEXT,
    created_by   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS vehicle_costs_vehicle ON public.vehicle_costs (vehicle_id);
CREATE INDEX IF NOT EXISTS vehicle_costs_paid_on ON public.vehicle_costs (paid_on DESC);

-- No policies: see 006. In this file rather than a later one, so the table is
-- never readable with the publishable key, not even briefly.
ALTER TABLE public.vehicle_costs ENABLE ROW LEVEL SECURITY;

-- What 008 does for the older tables. 008 runs before this table exists, so
-- after restoring costs with explicit ids, re-run this file.
SELECT setval(pg_get_serial_sequence('public.vehicle_costs', 'id'),
              GREATEST(COALESCE(max(id), 0), 1), max(id) IS NOT NULL)
FROM public.vehicle_costs;
