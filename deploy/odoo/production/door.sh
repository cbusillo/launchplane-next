# Sourced by adopt-control and control-move, from deploy/odoo. Each step says when it fails, also inside a condition.
door=private/production-door.conf
port=19443

set_variable() {
    { sed "/^$1=/d" .env && printf '%s=%s\n' "$1" "$2"; } > .env.changing && mv .env.changing .env && sync -f .env
}

render_control_door() {
    python3 production/settings.py --render-control-door "$1/private/production-sign-in.json" "$port"
}

# The door reads both files, so a change in either one needs a new container.
door_digest() {
    local digest
    digest=$(cat "$1" production/session-headers.conf | sha256sum) && printf '%s\n' "${digest%% *}"
}

use_door() {
    local digest
    docker compose run --rm --no-deps -v "$PWD/$1:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx door -t -q &&
        digest=$(door_digest "$1") &&
        cp "$1" "$door.new" && mv "$door.new" "$door" &&
        set_variable LAUNCHPLANE_DOOR_CONFIG "$digest" &&
        docker compose up -d --no-deps --force-recreate --wait door
}

door_answers_for() {
    local hostname answer
    hostname=$(python3 -c 'import json; print(json.load(open("private/production-sign-in.json"))["web_base_url"].removeprefix("https://"))') &&
        answer=$(curl -fsS --retry 10 --retry-all-errors --retry-delay 1 -H "Host: $hostname" \
            'http://127.0.0.1:8780/launchplane/release-status?revision=1') &&
        [[ $answer == "$1" ]]
}

# A door that doesn't answer for the serving build is worse than an old one, so the earlier door comes back.
refresh_door() {
    local wanted running container
    render_control_door "$PWD" > private/door.next && wanted=$(door_digest private/door.next) &&
        container=$(docker compose ps -q door) || return
    running=$(docker inspect --format '{{index .Config.Labels "launchplane.door.config"}}' "$container") || return
    if [[ $running == "$wanted" ]]; then return; fi
    cp "$door" private/door.before || return
    if use_door private/door.next && door_answers_for "$1"; then return; fi
    echo 'The new sign-in door did not answer for the serving build. The earlier door is back.' >&2
    use_door private/door.before
    return 1
}
