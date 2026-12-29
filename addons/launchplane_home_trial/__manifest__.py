# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Launchplane Home Trial",
    "summary": "The approved Home as a normal Odoo view, on sample records",
    "version": "20.0.1.0.0",
    "author": "Shiny Computers",
    "license": "LGPL-3",
    "category": "Hidden",
    "depends": ["launchplane_theme"],
    "data": ["security/ir.access.csv", "views/home.xml"],
    "assets": {"web.assets_backend": ["launchplane_home_trial/static/src/*"]},
    "post_init_hook": "load_sample",
}
