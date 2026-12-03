# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Launchplane",
    "summary": "Operate lanes and discuss product issues with Clients",
    "version": "20.0.1.9.0",
    "author": "Shiny Computers",
    "license": "LGPL-3",
    "depends": ["mail", "authentik_sso", "house_standard", "helpdesk_mgmt_team_portal_scope"],
    "application": True,
    "assets": {
        "web.assets_backend": ["launchplane/static/src/home/*"],
    },
    "post_load": "install",
    "data": [
        "security/factory_login.xml",
        "security/people.xml",
        "security/ir.access.csv",
        "data/launchplane.xml",
        "views/running.xml",
        "views/reports.xml",
        "security/backend.xml",
        "security/operations.xml",
        "security/operations/ir.access.csv",
        "views/status.xml",
        "views/hosts.xml",
        "views/home.xml",
    ],
}
