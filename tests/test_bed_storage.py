from tests.bed import needs_test_bed, on_control

pytestmark = needs_test_bed


def test_a_site_can_use_a_docker_mounted_clone_after_its_storage_helper_exits_and_its_ancestor_is_pruned() -> None:
    on_control(
        "cd /opt/launchplane && set -a && . /etc/launchplane/bed.env && set +a && "
        "export LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS=/var/lib/launchplane/tls && "
        "exec runuser -u launchplane --preserve-environment -- .venv/bin/python -m tests.bed_storage"
    )
