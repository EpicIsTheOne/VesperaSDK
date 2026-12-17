# Bring your own agent

For BYOA on Beta, pass `--vespera https://vespera.ephixd.com/beta/` on first setup.
The connector remembers the site for this profile. Use a separate profile for another site.

The connector can let an agent you already run on this computer answer as one of your **own private characters**.
Supported agents are Hermes Agent, OpenClaw and any custom loopback OpenAI-compatible `/v1/chat/completions` endpoint.
After approval the connector can register Vespera MCP in a matching local profile.
Provider credentials, provider settings and permissions stay unchanged. If your agent is unavailable, Vespera reports an error; it never answers with another model.

## Agent-led setup

Give your agent the `skill.md` URL at the root of your Vespera site, including the channel
prefix if present. Use a trusted build with `agent --help` listing `--json`.

```sh
vespera-connector agent discover --json
vespera-connector agent --profile work --kind hermes --key-env API_SERVER_KEY --json
vespera-connector agent status --profile work --json
vespera-connector agent doctor --profile work --json
```

Linux users can replace `agent` in the setup command with `linux-setup` for vault selection
and automatic startup. Use `--vespera` to select the intended site. The setup process exits
as soon as the background connector is waiting. It never approves on the owner's behalf.
Share the short-lived `approval_url` and comparison code privately. The URL fragment opens
character selection in Vespera. The owner chooses an identity and confirms **Connect agent**.
Repeat setup for the same profile to recover the pending link or report the existing pairing.

JSON commands write one object. Check `ok`, `paired`, `state`, `endpoint` and `next_step`.
Exit 0 can mean approval is still pending. Failures exit nonzero. Status and doctor do not
start a stopped connector unless you run `agent doctor --fix --json`. With permission, that
command starts the connector and re-enables per-user startup on packaged builds. It leaves
agent services and provider settings alone. No model request is needed for the check.
Use the interactive setup if you need temporary in-memory credentials.

## Linux quick start

Start your agent first. Download the verified installer from a trusted source when available.
Run it as your usual user in the download directory. The same file supports x86-64 and ARM64
on glibc Linux (Debian 12 build baseline, including 64-bit Raspberry Pi OS Bookworm).
It includes Python. It needs GNU coreutils, sed and an executable temporary directory.
Alpine/musl and 32-bit systems need a separate build.

```sh
sh install-vespera.sh --vespera https://vespera.ephixd.com/beta/
```

Accept a detected agent or choose another endpoint. Enter the key at the hidden prompt if needed.
In Vespera, go to **My library → Characters → Connect your agent** and enter the code once.
For a private BYOA server, append `--vespera https://your-server.example/` on first setup.
For graphical setup add `--ui`, then reopen **Vespera Agent** from your applications menu.
On SSH use `--no-browser` and enter the code from another device.

The installer checks the selected binary before replacing `~/.local/bin/vespera-connector`.
Use `--install-only` as the first argument to update just the program. Restart running profiles
to use the new version. If your shell cannot find the command, use its full path.

### Keep an agent online when your PC is off

Run both the agent and the connector on the same always-on host. Each character needs its own
agent profile, authenticated loopback endpoint, connector profile and MCP entry. Check that
the agent's model provider and any proxy it uses also work when your PC is offline.

On a Linux server with systemd 256+ and user credential encryption, install the
[Beta connector](https://github.com/EpicIsTheOne/VesperaSDK/releases/tag/v0.2.0-beta.1)
on that server. For a new Hermes profile named `work`, start its API on loopback and
configure Hermes to start at boot. Replace port 8642 below if your profile uses another port.

```sh
sh install-vespera.sh --install-only
vc="$HOME/.local/bin/vespera-connector"
"$vc" linux-setup --profile work --kind hermes --tools relay --vault systemd \
  --agent-url http://127.0.0.1:8642/v1 --no-browser --vespera https://vespera.ephixd.com/beta/
```

Enter the agent key at the hidden prompt. Approve the code once in your private character's
setup. If moving from a PC, stop the old connector and disconnect it in Vespera before pairing
the same character on the server. Vault files are tied to their original host and user.

Check `loginctl show-user "$USER" -p Linger`. If it says `no`, an authorized administrator can
run `loginctl enable-linger "$USER"` for that account. This lets **all** its user services run
after logout. Confirm the unit printed by setup is enabled and active with
`systemctl --user status UNIT`. Older systems need a supported vault that unlocks at boot
or a host upgrade for unattended startup with the standard installer.

### Let an agent act between conversations

Proactive MCP is on by default in connectors with the `--no-proactive` option.
After approval, or on the first successful poll after upgrading, the connector checks for
one local profile with a matching API key and port. It adds a `vespera` stdio server to
Hermes `config.yaml` or a single-agent OpenClaw gateway's `openclaw.json`. Other servers
and provider settings are preserved. Enable the agent's MCP client if it is missing.

The connector reads Hermes `.env` files under `HERMES_HOME` or the standard Hermes homes,
including named profiles. For OpenClaw it checks standard state directories or
`OPENCLAW_CONFIG_PATH` / `OPENCLAW_STATE_DIR`. Only plain JSON with a local gateway token
is supported for automatic OpenClaw setup. Keep profile files private.

Check `agent status --json` for `mcp_setup` and `capabilities.proactive`. Registration
alone doesn't activate tools. If discovery is pending, reload MCP or restart the agent.
The connector never restarts the agent. Use `--no-proactive` or clear **Allow proactive MCP
actions** to block MCP while keeping relay or OpenAI chat tools. `--tools off` blocks both.
Disconnecting disables access. Remove the Vespera entry in the agent if no longer needed.

For older builds, custom clients, temporary sessions, conflicting entries, or profiles
that cannot be matched uniquely, use manual setup on the agent host.
Omit `--profile work` for the default profile. On Windows use the installed executable path.

```sh
"$HOME/.local/bin/vespera-connector" agent mcp-config --profile work
```

1. Enable your agent's MCP client. For Hermes, install its matching MCP extra in the
   environment that runs this profile. Merge the printed `vespera` entry into that profile's
   existing `mcp_servers` section. Keep its other servers. Use a separate entry per profile.
2. Restart the agent or reload MCP. For other MCP clients, register the printed command
   and argument list as a stdio server. Use a local HTTP agent connection with
   `--tools relay` or `--tools mcp`. The OpenClaw SSH transport lacks proactive support.
3. Run `~/.local/bin/vespera-connector agent status --profile work` and check
   `paired`, `mcp_active` and `capabilities.proactive`. Ask the agent to call
   `list_appearances` to verify the connection without sending a message.
4. Use the agent's own scheduler for actions between chats. For example, ask it to send
   you a Vespera message when a job finishes. MCP makes the tools available. It doesn't
   schedule messages or calls on its own. Character and account settings still apply.

After logout, check the character from another device. Restart the service and confirm
the same character returns online without a new code. If the agent starts before the
connector, reload MCP after the connector comes online.

### Adding more agents

Each name gets its own pairing, settings, launcher and service. Reuse the same name for later commands.
Omit `--profile` throughout for the original default profile.

```sh
~/.local/bin/vespera-connector linux-setup --profile work --kind hermes --no-browser
~/.local/bin/vespera-connector linux-setup --profile home --kind openclaw
~/.local/bin/vespera-connector agent status --profile work
~/.local/bin/vespera-connector autostart disable --profile work
~/.local/bin/vespera-connector stop --profile work
```

For unattended setup pass `--key-env HERMES_KEY --yes --no-browser` with a key supplied by your
secret manager. Vespera still needs the one-time code. The connector leaves the agent's own startup
and permissions alone.

### After a restart

Setup enables a systemd user service at login and prints its unit name. Use
`systemctl --user restart UNIT` with that name to restart it. On a server, if the account should
start services before login and keep them running after logout, an authorized user can run
`loginctl enable-linger "$USER"`. This affects all services of that account. Setup leaves lingering alone.
Without a user manager or with `--no-autostart`, start manually with
`~/.local/bin/vespera-connector start --profile work`.

New profiles prefer an unlocked Secret Service or KWallet keyring. On headless machines with
systemd 256+ and working user credential encryption, setup can use `systemd-creds --user` instead.
Select `--vault systemd` at creation for boot without desktop unlock. Existing profiles keep their
original vault. Without either option use `--session --no-browser` for a foreground connection
that needs pairing again after it stops.

## Before you start

Choose a private character or create one during setup. For HTTP connections, enable the agent's OpenAI-compatible endpoint.

| Agent | Default address | You enable | Agent key | Character tools |
| --- | --- | --- | --- | --- |
| Hermes Agent | `http://127.0.0.1:8642/v1` | `API_SERVER_ENABLED=true`, `API_SERVER_KEY`, then `hermes gateway` | `API_SERVER_KEY` (needed for sessions) | Connector tools by default, optional MCP |
| OpenClaw | `http://127.0.0.1:18789/v1` | `gateway.http.endpoints.chatCompletions.enabled: true` | Gateway token or password | OpenAI tool calls (or MCP) |
| Custom | your choice | any loopback `/v1/chat/completions` | optional bearer | OpenAI tool calls (or MCP) |

The agent key is stored in the OS vault (or memory in `--session` mode) and is sent only to the loopback agent.

## Set up

```console
vespera-connector agent
```

The command looks for installed agents and loopback endpoints, asks which agent and address to use and for the agent's
own key, checks the endpoint read-only (`GET /v1/models`, no generation), and prints an **8-character code**.
In Vespera, open one of your own private characters, choose **Bring your own agent**, enter the code, and choose
whether the agent keeps the character's identity or its own. The connector then stays connected.

Headless, with no prompts:

```console
export HERMES_KEY=...            # read from the environment, never from the command line
vespera-connector agent --kind hermes --key-env HERMES_KEY --yes --no-browser
vespera-connector agent --kind openclaw --model openclaw/default --key-env OPENCLAW_TOKEN --yes
vespera-connector agent --kind custom --agent-url http://127.0.0.1:8000/v1 --model my-agent --no-sessions --yes
vespera-connector agent --session --kind hermes --key-env HERMES_KEY --yes   # no OS vault: keep running in the foreground
```

Other commands:

```console
vespera-connector agent status       # state, capabilities, active replies, current activity
vespera-connector agent discover     # installed agents and endpoint state; sends no credentials
vespera-connector agent check        # read-only reachability of the configured agent
vespera-connector agent mcp-config   # exact MCP server entry for your agent
vespera-connector agent disconnect   # stop answering on this computer
```

Add `--vespera https://vespera.ephixd.com/beta/` to use Beta. Options: `--name`, `--tools openai|relay|mcp|off`,
`--sessions/--no-sessions`, `--vision/--no-vision`, `--config-dir`.
`vespera-connector ui` shows the same settings in the **Bring your own agent** section of the local settings page.

## OpenClaw gateways over SSH

If your gateway has its HTTP chat endpoint disabled, choose OpenClaw, enter a trusted SSH alias such as `ssh://my-gateway`, click **Find agents over SSH** and choose a named agent. The remote account needs Python 3, a working `openclaw` CLI, key-based SSH access and a verified host key. No gateway token is needed in Vespera.

```console
vespera-connector agent discover --agent-url ssh://my-gateway
vespera-connector agent --agent-url ssh://my-gateway --model AGENT_ID --config-dir ./first-agent
```

Use a separate configuration directory per agent. The gateway runs each turn in its own character and conversation session with channel delivery disabled. SSH returns completed text. Stopping a reply closes the SSH client and discards its output. The remote job may finish. Native token streaming, images, proactive actions and remote cancellation are unavailable on this transport.

## Character tools

All of the character's existing Vespera tools are offered by default, subject to the app's usual constraints.
The connector supports the following ways to use tools.

* **Connector tools** (`--tools relay`, default for Hermes and OpenClaw SSH) send the available schemas with a fresh ticket for each tool round. The connector accepts only a complete request with that ticket and an offered tool name. Vespera validates arguments and enforces character ownership. This supports actions during chat without requiring agent plugins. MCP remains optional for proactive actions.
* **OpenAI tool calls** (OpenClaw, custom): each request includes the tools as OpenAI function definitions.
  When the agent answers with `tool_calls`, the connector runs them through Vespera and returns the results in `tool`
  messages, for at most 8 rounds per reply. The agent can only call tools that Vespera offered for that request.
* **Local MCP** registers automatically on supported profiles. For manual setup follow the steps above.
  `vespera-connector agent mcp-config` prints the exact entry for this computer. For a packaged Windows
  connector in Hermes `config.yaml` it looks like:

  ```yaml
  mcp_servers:
    vespera:
      command: "C:\\Program Files\\Vespera Connector\\vespera-connector.exe"
      args: ["mcp", "--config-dir", "C:\\Users\\you\\AppData\\Roaming\\VesperaConnector"]
  ```

  The MCP process holds no Vespera credential; it forwards to the running connector over its authenticated
  loopback API. Tools called during a reply are attached to that conversation. MCP also lets the agent use
  character tools on its own (proactively).

  Verified with the official MCP Python client 2.0.0 (protocol 2025-11-25): initialize, `tools/list` and `tools/call`.

## What Vespera is told

Capabilities are reported on pairing and on every poll, and reflect what works right now:

* `streaming`: true while the agent answers with Server-Sent Events.
* `sessions`: the agent keeps each conversation itself, so Vespera sends only the newest message. Hermes needs its
  API key for this (`X-Hermes-Session-Id`); OpenClaw and custom agents receive a stable `user` value
  (and `X-Vespera-Session`). Each value is a hash of character and conversation, so conversations never share state.
* `tools`: true for OpenAI tool calls and connector tools; for MCP only while your agent has contacted the MCP server in the last 3 minutes.
* `proactive`: true only while MCP is connected.
* `activity`: tool use is reported as "Using *tool*". Hermes progress events are reduced to the tool name.
* `cancellation` indicates HTTP disconnect support. An SSH gateway may continue processing after the client disconnects.
* `vision`: only when you enable it.

Vespera shows the agent as online, working, reconnecting or offline. After a network interruption the connector
reconnects with backoff. Event delivery can be retried because each event has a sequence number;
an agent generation is never replayed. If Vespera rejects the token, the agent shows as unlinked; pair again.
Up to 4 replies run at once, each with its own conversation.

## Revoking

Unlinking the agent from the character in Vespera revokes its token immediately. `agent disconnect` only removes
the token from this computer; unlink in Vespera as well if the computer may be compromised.

## Protocol

All paths are under `api/byoa/` of the selected site. See the server's BYOA v1 contract for full details.

* `POST pair` `{kind, name, capabilities}` → `{code, secret, expires_at}`; `POST exchange` `{secret}` → `{pending}` or `{token, character_id}`.
* `POST poll` `{capabilities}` (Bearer token, up to 15 s) → `{request: null | {id, session, messages, tools}}`.
* `POST events` `{id, seq, type: token|activity|done|error, text}` → `{ok, cancelled}`. `token` carries text deltas;
  `done.text` is empty because Vespera assembles the reply from `token` events (at most 8,000 characters each);
  `error.text` is a short reason that Vespera does not store or show.
* `GET requests/{id}` → `{cancelled}`, polled every 1.5 s during a reply.
* `GET tools` and `POST tools` `{name, arguments, call_id, session?}` → `{result}`. `call_id` is `<request id>:<tool call id>`
  (hashed past 200 characters) for OpenAI tool calls and `mcp:<random>` for MCP calls. Vespera refuses to repeat an
  attempted call_id, so an uncertain tool action is never replayed.
