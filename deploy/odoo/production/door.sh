# Sourced by adopt-control and control-move, from deploy/odoo. Each step says when it fails, also inside a condition.
door=private/production-door.conf
port=19443

set_variable() {
    { sed "/^$1=/d" .env && printf '%s=%s\n' "$1" "$2"; } > .env.changing && mv .env.changing .env && sync -f .env
}

render_control_door() {
    python3 production/settings.py --render-control-door "$1/private/production-sign-in.json" "$port"
}

# The running door has this file open, so it is written and never replaced. The whole of it waits beside it until the door
# has taken it.
write_door() { cat "$door.ready" > "$door" && sync -f "$door"; }

# A server that stopped while the rules were written starts its door on half of them. This needs nothing else to run.
finish_door() {
    if [[ -e $door.ready ]]; then write_door && docker compose restart door && rm "$door.ready"; fi
}

# It sees another file when one was put in its place instead of written into it.
door_sees_its_files() {
    docker compose exec -T door cat /etc/nginx/conf.d/default.conf /etc/nginx/launchplane-session-headers.conf |
        cmp -s - <(cat "$door" production/session-headers.conf)
}

door_workers() { docker compose exec -T door pgrep -f 'nginx: worker process *$'; }

# Nginx keeps the earlier rules, and says so only in its log, when it can't take the new ones while it runs. New workers show
# that it took them.
door_takes_new_rules() {
    local before now
    door_sees_its_files && before=$(door_workers) && docker compose exec -T door nginx -s reload || return
    for _ in {1..20}; do
        if now=$(door_workers) && ! grep -qxF "$before" <<< "$now"; then return; fi
        sleep 0.25
    done
    return 1
}

# The running door reads its new rules, so nobody notices. One that can't is replaced, and is gone for a moment.
use_door() {
    docker compose run --rm --no-deps -v "$PWD/$1:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx door -t -q || return
    if [[ ! -e $door.ready ]] && cmp -s "$1" "$door" && docker compose up -d --no-deps --wait door && door_sees_its_files; then
        return
    fi
    cp "$1" "$door.new" && sync -f "$door.new" && mv "$door.new" "$door.ready" && sync -f "$door.ready" && write_door || return
    if ! { docker compose up -d --no-deps --wait door && door_takes_new_rules; }; then
        docker compose up -d --no-deps --wait --force-recreate door || return
    fi
    rm "$door.ready"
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
