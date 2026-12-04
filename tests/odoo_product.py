import base64

from launchplane.instance import LaneBuild
from launchplane.judge import Work
from launchplane.odoo import Odoo
from launchplane.product import Database, Product
from launchplane.record import Asked
from tests.recorded_git_host import IMAGE, LATER_RUN, REPOSITORY, RUN, WORKFLOW, build_of

BUILD_A = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
BUILD_B = LaneBuild(product="site", lane="testing", build=build_of(LATER_RUN), published=True)
MOVE_B = Asked(product=BUILD_B.product, lane=BUILD_B.lane, work=Work.MOVE, build=BUILD_B.build, run=LATER_RUN)

ADDONS_PATH = ["/opt/project/addons", "/opt/project/addons/shared", "/opt/launchplane/addons", "/odoo/addons", "/odoo/odoo/addons"]
# As TK's manifest for the recorded run listed them.
MODULES = [
    "launchplane_settings",
    "disable_odoo_online",
    "crm",
    "contacts",
    "website_crm",
    "website_livechat",
    "crm_livechat",
    "base_automation",
    "auth_passkey",
    "tk_website",
    "tk_listings",
]
ATTACHMENT = "launchplane-check"
ATTACHMENT_BYTES: bytes = b"invented bytes for the quiet check\n"
ATTACHMENT_SHA256 = "5b8e2378c01c9392fc415eb0d02888d76f0a04ea8dec78a3860b07181260ffb4"
TK = Product(
    health_path="/web/login",
    database=Database(image="postgres:18-alpine"),
    odoo=Odoo(
        repository=REPOSITORY,
        workflow=WORKFLOW,
        image=IMAGE,
        addons_path=ADDONS_PATH,
        modules=MODULES,
        attachment=ATTACHMENT,
        sha256=ATTACHMENT_SHA256,
    ),
)
# The same product once its releases update a module on a copy of the lane's data.
TK_UPDATING = TK.model_copy(update={"odoo": TK.odoo and TK.odoo.model_copy(update={"update": ["tk_website"]})})


def first_start_product(content: bytes = ATTACHMENT_BYTES, *, modules: tuple[str, ...] | None = None) -> Product:
    description = TK.model_dump(mode="json")
    description["odoo"]["first_start"] = {"attachment": base64.b64encode(content).decode()}
    if modules is not None:
        description["odoo"]["modules"] = list(modules)
    return Product.model_validate(description)
