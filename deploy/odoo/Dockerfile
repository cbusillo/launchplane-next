FROM ghcr.io/cbusillo/odoo-docker:20.0-runtime@sha256:9ff9aa2a8c95f7e2b4c8bc012c886fea04ee73ebd7c9abe16b5b9901e87a46b9 AS production
USER root
WORKDIR /opt/project
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project --no-hashes --output-file /tmp/versions.txt >/dev/null \
    && uv pip install --no-cache --python /venv/bin/python --only-binary :all: -c /tmp/versions.txt \
       -c /opt/launchplane/base-python-constraints.txt docker aiohttp cryptography 'githubkit[auth-app]' 'hishel[httpx2]' pydantic psycopg 'pyjwt[crypto]' scramp \
    && rm /tmp/versions.txt
COPY src/launchplane /opt/project/src/launchplane
COPY addons /opt/project/addons
COPY --from=shared /authentik_sso /opt/extra_addons/authentik_sso
COPY --from=shared /authentik_sso_login /opt/extra_addons/authentik_sso_login
COPY --from=shared /house_standard /opt/extra_addons/house_standard
COPY --from=shared /environment_banner /opt/extra_addons/environment_banner
COPY --from=shared /external_ids /opt/extra_addons/external_ids
COPY --from=shared /launchplane_readonly /opt/extra_addons/launchplane_readonly
COPY --from=oca_web /web_dark_mode /opt/extra_addons/web_dark_mode
ENV PYTHONPATH=/opt/project/src:/opt/extra_addons
ARG LAUNCHPLANE_REVISION=development
ARG LAUNCHPLANE_RUN_ID
ARG LAUNCHPLANE_RUN_ATTEMPT
RUN printf '%s\n' "$LAUNCHPLANE_REVISION" > /opt/project/revision \
    && install -d -m 0700 -o ubuntu -g ubuntu /run/launchplane-operations
LABEL org.opencontainers.image.revision=$LAUNCHPLANE_REVISION
LABEL launchplane.run-id=$LAUNCHPLANE_RUN_ID
LABEL launchplane.run-attempt=$LAUNCHPLANE_RUN_ATTEMPT
LABEL launchplane.executor.crash-window=enabled
USER ubuntu

FROM production AS bed
COPY --from=shared /test_support /opt/extra_addons/test_support
