-- Work the live site still had to do is not this copy's to finish
UPDATE launchplane_attempt
   SET saved_ended = 'interrupted', ended_at = now() AT TIME ZONE 'UTC'
 WHERE ended_at IS NULL;
UPDATE launchplane_request
   SET stands = 'cancelled', ended_at = now() AT TIME ZONE 'UTC', needs_operator = false, retry_at = NULL, waiting_for = NULL
 WHERE stands IN ('waiting', 'working');
UPDATE launchplane_client_ask SET stopped = true;
DELETE FROM launchplane_source_wake;

-- Someone who wrote to a House Assistant is waiting for the live site's answer
DELETE FROM launchplane_assistant_ring;

-- Links would open the live site
DELETE FROM ir_config_parameter WHERE key IN ('web.base.url', 'web.base.url.freeze');
