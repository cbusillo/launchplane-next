# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Launchplane Theme",
    "summary": "Light and dark appearance for Launchplane",
    "version": "20.0.1.0.0",
    "author": "Shiny Computers",
    "license": "LGPL-3",
    "category": "Hidden",
    "depends": ["house_standard", "web_dark_mode"],
    "assets": {
        "web._assets_primary_variables": [
            (
                "before",
                "web/static/src/scss/primary_variables.scss",
                "launchplane_theme/static/src/settings.scss",
            ),
        ],
        "web.dark_mode_variables": [
            ("remove", "launchplane_theme/static/src/settings.scss"),
            (
                "before",
                "web/static/src/scss/primary_variables.scss",
                "launchplane_theme/static/src/settings.scss",
            ),
        ],
        "web.assets_backend": [
            "launchplane_theme/static/src/fonts.scss",
            "launchplane_theme/static/src/backend.scss",
        ],
        "web.assets_frontend": [
            "launchplane_theme/static/src/fonts.scss",
            "launchplane_theme/static/src/sign_in.scss",
        ],
    },
}
