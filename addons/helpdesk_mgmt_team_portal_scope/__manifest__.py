# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
# noinspection PyStatementEffect
{  # pyright: ignore[reportUnusedExpression]
    "name": "Helpdesk Team Portal Scope",
    "summary": "Limit a team's tickets and conversations to its customer and Helpdesk staff",
    "version": "20.0.1.0.0",
    "category": "After-Sales",
    "license": "AGPL-3",
    "author": "Shiny Computers",
    "depends": ["helpdesk_mgmt", "mail", "portal"],
    "data": ["security/access.xml", "views/team.xml", "views/portal.xml"],
    "installable": True,
}
