-- 006 turned row-level security on for every table that existed then.
-- notification_recipients arrived in 007 without it, which on Supabase leaves
-- the digest's mailing list readable and writable through PostgREST by anyone
-- holding the publishable key. Same reasoning as 006: no policies means no
-- access for anon and authenticated, and the application role is unaffected.

ALTER TABLE public.notification_recipients ENABLE ROW LEVEL SECURITY;
