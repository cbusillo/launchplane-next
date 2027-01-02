# The chat's client

Connects a Claude Code session with [its chat in Launchplane](../README.md#a-live-conversation-with-one-seat). It's a Claude Code plugin with its program inside, and it needs only [uv](https://docs.astral.sh/uv/) on the computer.

**No seat uses it yet.** The seats and the Director's own sessions still run the client from Discord Blue. This one does the same.

## Names

| What | Value |
| --- | --- |
| Plugin | `chat@launchplane` |
| Start option | `--channels plugin:chat@launchplane` |
| Server | `plugin:chat:chat` |
| Command | `uv run --quiet --locked --no-dev --project <the plugin's folder> launchplane-chat` |
| Entry in the managed settings' `allowedChannelPlugins` | `{"plugin": "chat", "marketplace": "launchplane"}` |

## Settings

- `LAUNCHPLANE_CHAT_CONFIG` names a TOML file with `server_url` and `token_file`. Without it the session stays out of the chat.
- `DISCORD_BLUE_SESSION_KIND` says who started the session, `director` or `spawned`. The name is the same as for Discord Blue's client, so that a session started by an agent never passes for the Director's.

Both clients can be installed at once. This one connects only when its own variable names a file. Discord Blue's reads `DISCORD_BLUE_CHANNEL_CONFIG`, and without it falls back to `~/.config/discord-blue/codex-bridge.toml`. It stays silent there only while that file says `mirror = false`, or while there is none. With that, a start command sets only the variable of the plugin it names, and the other client stays silent.

## Install

```sh
/plugin install chat --marketplace cbusillo/launchplane-next
```

It can wake a session only once the computer's managed settings allow it. The first start of each new version fetches what the program needs, so it needs the network once.

## Pictures

- A picture that Claude sends with `SendUserFile` shows in the chat where it was sent, with its caption, and one pasted in the terminal shows at that line. It works by itself.
- PNG, JPEG, WebP and GIF, by what is in the file, up to 10 MB. Anything else shows its name only.
- The session waits for no picture. One that doesn't arrive is named in the chat, and it can be opened in the terminal.
- What a subagent sends isn't shown. Codex isn't supported.

## A new version

Claude Code offers an update when `version` in `.claude-plugin/plugin.json` rises. A change without that reaches nobody.

## Tests

```sh
uv run --locked --directory chat-plugin python -m unittest discover -s tests -t .
```
