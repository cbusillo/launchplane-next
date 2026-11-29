\set password `cat /run/secrets/odoo_password`
CREATE ROLE odoo LOGIN PASSWORD :'password';
CREATE DATABASE launchplane_odoo OWNER odoo;
