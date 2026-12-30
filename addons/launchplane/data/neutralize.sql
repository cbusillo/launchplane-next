-- Work the live site still had to do is not this copy's to finish
UPDATE launchplane_attempt
   SET saved_ended = 'interrupted', ended_at = now() AT TIME ZONE 'UTC'
 WHERE ended_at IS NULL;
UPDATE launchplane_request
   SET stands = 'cancelled', ended_at = now() AT TIME ZONE 'UTC', needs_operator = false, waiting_for = NULL,
       release_pause_observed_at = NULL
 WHERE stands IN ('waiting', 'working');
UPDATE launchplane_request SET retry_at = NULL WHERE retry_at IS NOT NULL;
UPDATE launchplane_client_ask SET stopped = true WHERE stopped IS NOT TRUE;
-- noinspection SqlWithoutWhere
DELETE FROM launchplane_source_wake;
-- noinspection SqlWithoutWhere
DELETE FROM launchplane_release_start;

-- Someone who wrote to a House Assistant is waiting for the live site's answer
-- noinspection SqlWithoutWhere
DELETE FROM launchplane_assistant_ring;

-- Links would open the live site
DELETE FROM ir_config_parameter WHERE key IN ('web.base.url', 'web.base.url.freeze');
