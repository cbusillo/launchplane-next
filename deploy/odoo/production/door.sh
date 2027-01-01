# Sourced by adopt-control and control-move, from deploy/odoo. Each step says when it fails, also inside a condition.
door=private/production-door.conf
rules=private/door/rules.conf
port=19443

set_variable() {
    { sed "/^$1=/d" .env && printf '%s=%s\n' "$1" "$2"; } > .env.changing && mv .env.changing .env && sync -f .env
}

render_control_door() {
    python3 production/settings.py --render-control-door "$1/private/production-sign-in.json" "$port"
}

# The door has one file mounted and would never see another put in its place. So that file names the rules in a folder, and
# there a whole new file takes the place of the earlier one. Until the first change the file itself holds the rules.
current_rules() { if [[ -e $rules ]]; then echo "$rules"; else echo "$door"; fi; }

put_in_place() { sync -f "$1.new" && mv "$1.new" "$1" && sync -f "$1"; }

# The folder is empty until the first change.
door_sees_its_files() {
    docker compose exec -T door sh -c 'cd /etc/nginx; cat conf.d/default.conf launchplane-session-headers.conf launchplane/* || true' |
        cmp -s - <(cat "$door" production/session-headers.conf "${rules%/*}"/*)
} 2>/dev/null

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
    docker compose run --rm --no-deps -v "$PWD/$1:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx door -t -q &&
        mkdir -p "${rules%/*}" && cp "$1" "$rules.new" && put_in_place "$rules" &&
        echo "include /etc/nginx/launchplane/${rules##*/};" > "$door.new" && put_in_place "$door" || return
    if docker compose up -d --no-deps --wait door && door_takes_new_rules; then return; fi
    docker compose up -d --no-deps --wait --force-recreate door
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

# The earlier rules are kept until the door has answered with the new ones, also over an interruption.
refresh_door() {
    # It stays empty when this fails.
    render_control_door "$PWD" > private/door.next || true
    if [[ ! -e private/door.before ]]; then
        if cmp -s private/door.next "$(current_rules)" && docker compose up -d --no-deps --wait door && door_sees_its_files &&
            door_answers_for "$1"; then return; fi
        cp "$(current_rules)" private/door.before.new && mv private/door.before.new private/door.before || return
    fi
    if [[ -s private/door.next ]] && use_door private/door.next && door_answers_for "$1"; then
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
