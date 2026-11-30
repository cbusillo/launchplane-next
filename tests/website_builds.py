import shlex

from tests.bed import on_scratch

WEBSITE_A = "launchplane-test-website:1.30.6"
WEBSITE_B = "launchplane-test-website:1.31.8"
WEBSITE_PAGE = f"Launchplane website {WEBSITE_A}"


def prepare_websites() -> None:
    for image in (WEBSITE_A, WEBSITE_B):
        version = image.partition(":")[2]
        page = f"Launchplane website {image}"
        dockerfile = f"FROM nginx:{version}-alpine\nRUN echo {shlex.quote(page)} > /usr/share/nginx/html/index.html\n"
        on_scratch(f"docker image inspect {image} >/dev/null 2>&1 || docker build -q -t {image} -", given=dockerfile)
