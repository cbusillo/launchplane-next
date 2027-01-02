-- A copy has no key and no worker. What still had to go out goes out from the live site.
UPDATE launchplane_billing_email SET stands = 'copy' WHERE stands IN ('waiting', 'sending');
-- What people wrote to the live site is not a copy's to keep
DELETE FROM ir_attachment WHERE res_model = 'mail.resend.inbound';
-- noinspection SqlWithoutWhere
DELETE FROM mail_resend_inbound;
