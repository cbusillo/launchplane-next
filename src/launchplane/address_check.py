import json
import sys
from contextlib import closing

from docker import DockerClient
from docker.errors import DockerException
from docker.tls import TLSConfig
from requests import RequestException

from launchplane.docker_answers import ContainerHostError, command_result


def main() -> None:
    options = json.load(sys.stdin)
    tls = TLSConfig(client_cert=options["cert"], verify=options["verify"]) if options["cert"] else False
    with closing(DockerClient(base_url=options["address"], version=options["version"], tls=tls)) as client:
        result = command_result(client.containers.get(options["container"]), options["command"])
    sys.stdout.write(json.dumps([result.exit_code, result.output]))


if __name__ == "__main__":
    try:
        main()
    except (ContainerHostError, DockerException, RequestException, OSError, ValueError) as failure:
        sys.exit(str(failure))
