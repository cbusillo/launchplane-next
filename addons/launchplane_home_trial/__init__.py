import json

from odoo.api import Environment
from odoo.tools import file_open

from . import models as models


def load_sample(env: Environment) -> None:
    with file_open("launchplane_home_trial/data/sample.json") as source:
        sample = json.load(source)
    changes: dict[str, dict[str, dict[str, object]]] = {"good": {}, "bad": sample["bad_day"]}
    env["launchplane.home.trial"].create(
        [
            sample["every_site"] | site | changed.get(site["name"], {}) | {"day": day, "sequence": place}
            for day, changed in changes.items()
            for place, site in enumerate(sample["sites"])
        ]
    )
