FROM ghcr.io/cbusillo/odoo-docker:20.0-runtime@sha256:87727c5f368c505bf814ed3a966fafb805f1ab5e39ae3bc80e0e46f38d83df12 AS production
USER root
WORKDIR /opt/project
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project --no-hashes --output-file /tmp/versions.txt >/dev/null \
    && { uv pip install --no-cache --python /venv/bin/python --only-binary :all: -c /tmp/versions.txt \
       -c /opt/launchplane/base-python-constraints.txt docker aiohttp cryptography 'githubkit[auth-app]' httpx2 linkify-it-py markdown-it-py pydantic psycopg 'pyjwt[crypto]' scramp \
       || { echo "If a package's versions clash above, uv.lock and the base image differ. Run: uv lock --upgrade-package NAME==THE_IMAGES_VERSION" >&2; exit 1; }; } \
    && rm /tmp/versions.txt
COPY src/launchplane /opt/project/src/launchplane
COPY deploy/odoo/production/door.conf /opt/project/door.conf
COPY --from=ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f /usr/bin/gitleaks /usr/local/bin/gitleaks
COPY addons /opt/project/addons
COPY --from=shared /authentik_sso /opt/extra_addons/authentik_sso
COPY --from=shared /authentik_sso_login /opt/extra_addons/authentik_sso_login
COPY --from=shared /house_standard /opt/extra_addons/house_standard
COPY --from=shared /environment_banner /opt/extra_addons/environment_banner
COPY --from=shared /external_ids /opt/extra_addons/external_ids
COPY --from=shared /launchplane_readonly /opt/extra_addons/launchplane_readonly
COPY --from=shared /mail_resend_inbound /opt/extra_addons/mail_resend_inbound
ENV PYTHONPATH=/opt/project/src:/opt/extra_addons
ENV ODOO_SERVER_WIDE_MODULES=base,web,launchplane
ARG LAUNCHPLANE_REVISION=development
ARG LAUNCHPLANE_RUN_ID
ARG LAUNCHPLANE_RUN_ATTEMPT
RUN --mount=type=bind,source=deploy/odoo/date_page_files.py,target=/tmp/date_page_files.py \
    printf '%s\n' "$LAUNCHPLANE_REVISION" > /opt/project/revision \
    && printf '\nversion += "-%.12s"\n' "$LAUNCHPLANE_REVISION" >> /odoo/odoo/release.py \
    && /venv/bin/python -m py_compile /odoo/odoo/release.py \
    && /venv/bin/python /tmp/date_page_files.py /opt/project/addons /opt/extra_addons \
    && install -d -m 0700 -o ubuntu -g ubuntu /run/launchplane-operations /run/launchplane/odoo-private-settings
LABEL org.opencontainers.image.revision=$LAUNCHPLANE_REVISION
LABEL launchplane.run-id=$LAUNCHPLANE_RUN_ID
LABEL launchplane.run-attempt=$LAUNCHPLANE_RUN_ATTEMPT
USER ubuntu

# Only a build made from a known commit says so.
FROM production AS published
ENV ODOO_RELEASE_COMMIT=$LAUNCHPLANE_REVISION

FROM production AS bed
COPY --from=shared /test_support /opt/extra_addons/test_support
