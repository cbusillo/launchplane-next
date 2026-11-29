# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Launchplane",
    "summary": "See Launchplane lanes, instances and data sets",
    "version": "20.0.1.0.0",
    "author": "Shiny Computers",
    "license": "LGPL-3",
    "depends": ["authentik_sso"],
    "application": True,
    "data": ["security/factory_login.xml", "security/ir.access.csv", "views/running.xml"],
}
