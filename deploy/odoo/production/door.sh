# Sourced by adopt-control and control-move, from deploy/odoo. Each step says when it fails, also inside a condition.
door=private/production-door.conf
port=19443

set_variable() {
    { sed "/^$1=/d" .env && printf '%s=%s\n' "$1" "$2"; } > .env.changing && mv .env.changing .env && sync -f .env
}

render_control_door() {
    python3 production/settings.py --render-control-door "$1/private/production-sign-in.json" "$port"
}

# Compose makes a new door when its own settings or this digest of the two files it reads change.
use_door() {
    local digest
    docker compose run --rm --no-deps -v "$PWD/$1:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx door -t -q &&
        digest=$(cat "$1" production/session-headers.conf | sha256sum) &&
        cp "$1" "$door.new" && mv "$door.new" "$door" &&
        set_variable LAUNCHPLANE_DOOR_CONFIG "${digest%% *}" &&
        docker compose up -d --no-deps --wait door
}

public_hostname() {
    python3 -c 'import json; print(json.load(open("private/production-sign-in.json"))["web_base_url"].removeprefix("https://"))'
}

revision_from() { curl -fsS --retry 30 --retry-all-errors --retry-delay 1 "${@:2}" "$1/launchplane/release-status?revision=1"; }

routed_revision() {
    local hostname
    hostname=$(public_hostname) && revision_from "https://$hostname:$port" --insecure --resolve "$hostname:$port:127.0.0.1"
}

door_answers_for() {
    local hostname answer
    hostname=$(public_hostname) && answer=$(revision_from http://127.0.0.1:8780 -H "Host: $hostname") && [[ $answer == "$1" ]]
}

# The earlier door is kept until the new one has answered, also over an interruption.
refresh_door() {
    if [[ ! -e private/door.before ]]; then
        cp "$door" private/door.before.new && mv private/door.before.new private/door.before || return
    fi
    if render_control_door "$PWD" > private/door.next && use_door private/door.next && door_answers_for "$1"; then
        rm private/door.before
        return
    fi
    if use_door private/door.before && door_answers_for "$1"; then
        echo 'The new sign-in door did not answer for the serving build. The earlier door is back.' >&2
    else
        echo 'Neither the new sign-in door nor the earlier one answers for the serving build. The control administrator must repair it.' >&2
    fi
    return 1
}
