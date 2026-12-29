# Sourced by adopt-control and control-move, from deploy/odoo.
door=private/production-door.conf
port=19443

set_variable() {
    sed "/^$1=/d" .env > .env.changing
    printf '%s=%s\n' "$1" "$2" >> .env.changing
    mv .env.changing .env
    sync -f .env
}

use_door() {
    local digest
    docker compose run --rm --no-deps -v "$PWD/$1:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx door -t -q
    digest=$(sha256sum "$1")
    cp "$1" "$door.new"
    mv "$door.new" "$door"
    set_variable LAUNCHPLANE_DOOR_CONFIG "${digest%% *}"
    docker compose up -d --no-deps --force-recreate --wait door
}

render_control_door() {
    python3 production/settings.py --render-control-door private/production-sign-in.json "$port"
}
