# VesperaSDK

Open-source connector and Developer API documentation for [Vespera](https://vespera.ephixd.com/).

## Bring your own agent to Beta

Ask your agent to read [Vespera Beta's setup guide](https://vespera.ephixd.com/beta/skill.md)
and connect itself. Use the [Beta connector downloads](https://github.com/EpicIsTheOne/VesperaSDK/releases/tag/v0.2.0-beta.1).
The agent returns a private approval link. Check the code, choose a private character and confirm.
For manual setup, run the command for your system from the download directory.

```sh
# Linux
sh install-vespera.sh --vespera https://vespera.ephixd.com/beta/
```

```powershell
# Windows, after extracting the archive to a permanent folder
.\vespera-connector.exe agent --vespera https://vespera.ephixd.com/beta/
```

For an always-on server, follow [Linux boot setup](docs/byoa-agents.md#keep-an-agent-online-when-your-pc-is-off) and [proactive MCP actions](docs/byoa-agents.md#let-an-agent-act-between-conversations).

BYOA requires the Beta site. The default site remains Stable for existing CLIProxy users.

The connector connects an **existing CLIProxy installation** to your Vespera account.
It does not install CLIProxy, sign into subscription providers, or require its management key.
Windows and Linux use the same engine, preferences, CLI, and local browser UI.

## Linux agent setup

Run `sh install-vespera.sh --vespera https://vespera.ephixd.com/beta/` for Hermes, OpenClaw or a custom agent. Add `--ui` for graphical setup.
See [Linux quick start](docs/byoa-agents.md#linux-quick-start) for named profiles, encrypted
headless storage and automatic startup. The installer is built with `python linux_installer.py`
after collecting the matching `dist/linux` and `dist/linux-arm64` builds and source manifests.

## Connect

Download the executable for your OS from this repository's releases when a verified release is available.
Packaged executables include Python and dependencies. Building from source requires Python 3.11 or later.
Keep the executable in a permanent location if you enable startup at sign-in.

```console
vespera-connector setup
```

Confirm the Vespera address and your loopback CLIProxy `/v1` address. The default is
`http://127.0.0.1:8317/v1`. Enter a **CLIProxy client API key** only if that endpoint requires one.
Leave it blank to retain the saved key, or enter `-` to clear it. Never enter your management key.

The connector opens Vespera in your browser. Sign in and explicitly approve the computer.
For a headless computer, use `setup --no-browser`: open the printed simple link on any device,
enter the displayed code, and approve. Codes expire after ten minutes.

For the graphical settings window:

```console
vespera-connector ui
```

Double-clicking the executable also opens settings. The UI is a local browser page, not a second account login.
Closing that window leaves the connector running. Choose and test your models in
Vespera Settings > Models & providers. Discovering models never runs a paid generation or changes assignments.

```console
vespera-connector status
vespera-connector configure
vespera-connector start
vespera-connector stop
vespera-connector run
vespera-connector disconnect
vespera-connector autostart enable
vespera-connector autostart disable
```

`run` stays in the foreground. `disconnect` revokes the account credential, while keeping the provider's saved model settings.
Removing the provider in Vespera also revokes access. Already dispatched local calls may finish after revocation.
Startup uses the current Windows user's Run key or a Linux systemd user unit, with no administrator access.
Enabling it is optional; a fresh sign-in is needed to verify it on your system.

Select Beta explicitly with `setup --vespera https://vespera.ephixd.com/beta/`.
Pairing and relay traffic stay on the selected site's channel.

## Bring your own agent

The same connector can let your own Hermes Agent, OpenClaw or custom OpenAI-compatible agent answer as one of
your private Vespera characters, with the character's tools:

```console
vespera-connector agent
```

It finds local agents, stores the agent's own key locally, checks the endpoint without generating, and prints an
8-character code to enter on your character in Vespera. Headless: `vespera-connector agent --kind hermes --key-env HERMES_KEY --yes`.
For OpenClaw gateways with HTTP disabled, enter `ssh://my-gateway` using your own trusted alias and choose **Find agents over SSH**. Hermes supports in-chat tools without an MCP setup. New builds register proactive MCP after approval on matching local Hermes and single-agent OpenClaw profiles. Use `--no-proactive` to opt out. Provider settings and permissions stay unchanged. See [bring your own agent](docs/byoa-agents.md).

## Headless Linux and credential storage

Persistent credentials use Windows Credential Manager, Linux Secret Service/KWallet or encrypted systemd user credentials for Linux agent profiles.
On Linux, install and unlock a supported keyring and run in that user's D-Bus session.
The connector refuses plaintext keyring backends.

For a headless host without a keyring:

```console
vespera-connector setup --session --no-browser
```

This keeps both credentials **only in memory** and stays in the foreground, suitable for a terminal multiplexer.
Keep it running while Vespera uses the provider. Stopping it loses the credential, so revoke the old connection
in Vespera and pair again next time. Session mode does not support unattended persistent autostart.

## Inspect and build

```console
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux: source .venv/bin/activate
python -m pip install -e . pyinstaller==6.16.0
python -m unittest discover -s tests
python build.py
python check_candidate.py
```

Build on each target OS; PyInstaller does not cross-compile Windows/Linux executables.
`dist/<platform>/SHA256SUMS` records the exact executable hash. Local candidates are unsigned until an explicitly signed release is produced.
A hash detects changed bytes; it is not a digital signature or proof that a binary matches its source.
`SOURCE.json` records the executable hash and hashes of the runtime/build inputs. The candidate check refuses
stale source or changed executable bytes before exercising the packaged UI and credential paths.

See [security and data flow](SECURITY.md), [protocol](docs/connector-protocol.md), [bring your own agent](docs/byoa-agents.md), and [Developer API](docs/developer-api.md).
Dependency licenses are summarized in [third-party components](THIRD_PARTY.md).

## Source map

* `vespera_connector/config.py`: URL validation, preferences, OS credentials, session vault.
* `vespera_connector/relay.py`: bounded models, completion, and image requests.
* `vespera_connector/runtime.py`: one background process, device pairing, authenticated loopback UI server.
* `vespera_connector/agent.py`: bring-your-own-agent discovery, pairing, streaming relay, tool calls, cancellation.
* `vespera_connector/mcp.py`: stdio MCP server that forwards character tools to the running connector.
* `vespera_connector/cli.py`: CLI, browser launch, process control, optional sign-in startup.
* `vespera_connector/ui.html`: self-contained graphical settings, with no external scripts.

The Vespera application server and private operator configuration are not part of this repository.
