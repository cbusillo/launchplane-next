FROM ghcr.io/cbusillo/odoo-docker:20.0-runtime@sha256:6341ab0f61d2a1fb8344eaa8e671ad0df83c647719e2fbcd2c1e8ec90033954b
USER root
WORKDIR /opt/project
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project --no-hashes --output-file /tmp/versions.txt >/dev/null \
    && uv pip install --python /venv/bin/python --only-binary :all: -c /tmp/versions.txt \
       -c /opt/launchplane/base-python-constraints.txt docker aiodocker 'githubkit[auth-app]' 'hishel[httpx2]' pydantic 'psycopg[pool]' scramp \
    && rm /tmp/versions.txt
COPY src/launchplane /opt/project/src/launchplane
COPY addons /opt/project/addons
COPY --from=shared /authentik_sso /opt/extra_addons/authentik_sso
COPY --from=shared /authentik_sso_login /opt/extra_addons/authentik_sso_login
COPY --from=shared /house_standard /opt/extra_addons/house_standard
COPY --from=shared /environment_banner /opt/extra_addons/environment_banner
COPY --from=shared /test_support /opt/extra_addons/test_support
ENV PYTHONPATH=/opt/project/src:/opt/extra_addons
ARG LAUNCHPLANE_REVISION=development
RUN printf '%s\n' "$LAUNCHPLANE_REVISION" > /opt/project/revision
LABEL org.opencontainers.image.revision=$LAUNCHPLANE_REVISION
USER ubuntu
