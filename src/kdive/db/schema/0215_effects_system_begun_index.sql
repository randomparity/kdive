-- 0215_effects_system_begun_index.sql — find the last change of a System by index (#3941).
--
-- Placement looks it up under its locks, for each System that may still exist on the host.
CREATE INDEX effects_system_begun ON public.effects (system_id, begun_at);
