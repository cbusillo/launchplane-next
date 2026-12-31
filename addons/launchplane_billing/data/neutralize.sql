-- A copy has no key and no worker. What still had to go out goes out from the live site.
UPDATE launchplane_billing_email SET stands = 'copy' WHERE stands IN ('waiting', 'sending');
