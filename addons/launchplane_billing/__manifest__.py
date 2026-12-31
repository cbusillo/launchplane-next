# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Launchplane Billing",
    "summary": "Open billing papers only to the Client who signs in",
    "version": "20.0.1.0.0",
    "author": "Shiny Computers",
    "license": "LGPL-3",
    "depends": ["launchplane", "sale_management", "sale_margin", "spreadsheet_dashboard"],
    "auto_install": ["launchplane"],
    "data": [
        "security/roles.xml",
        "security/ir.access.csv",
        "data/billing.xml",
        "data/weeks.xml",
        "views/agreement.xml",
        "views/emails.xml",
        "views/weeks.xml",
    ],
}
