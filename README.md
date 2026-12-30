# Portico

[日本語](README.ja.md)

Portico accepts requests from local apps and AI agents over HTTP or through the CLI. It sends allowed operations to external services. For example, a script can generate chat responses or read GitHub issues without receiving an API key.

## Who should use Portico

Portico suits administrators of development machines or CI systems who want to limit which services and operations each caller can use. It is unsuitable for direct exposure to the internet or for callers that need to specify arbitrary URLs or authentication headers.

## Protections and limits

- The caller sets `model` to a public ID (a seat). The seat selects an execution path (a lane) that groups operations, destinations, and key references.
- Each API lane uses a dedicated OS account. The key bridge checks the request against the connection source and gives the key to the worker. Neither the entrance nor the caller receives the upstream key.
- The worker checks the TLS endpoint against the registered destination rules and checks responses for the key. OS network restrictions vary by lane.
- Portico trusts root, the deployed code, and the secret source. It cannot protect against compromise of these components or code that leaks the key by transforming it arbitrarily. It does not restrict the caller’s own network traffic.
- Some allowed operations incur charges or write data. Users manage the data they send and the permissions they grant upstream.

## Supported operating systems and requirements

Installation requires root access, dedicated accounts, a Python build that has passed pre-install review, and credentials for the services you use. Standard API lanes can use [file](adapters/file/) to read protected files. On both operating systems, the template defaults to `file` for `--source`. To use another secret source such as Bitwarden, add the corresponding adapter.

- **macOS** uses the signed python.org Framework build of Python 3.13 or later, launchd, Seatbelt, Swift 5.7 or later and code signing tools. Homebrew Python and corporate proxies are unsupported. Build on the target Mac. Check [network and login prerequisites](setup/mac/README.md#prerequisites).
- **Linux** requires x86_64, systemd as PID 1, `systemd-analyze verify`, cgroup v2 only, nftables, seccomp, pidfd/`SO_PEERPIDFD`, Python 3.13.x and direct HTTPS. Enabled Landlock ABI 7 or later is essential and usually requires Linux 6.15 or newer. Run the [feature checks](setup/linux/README.md#preflight-checks-on-the-target-machine) on WSL2 too. ARM, systems without systemd and networks requiring an HTTP proxy are unsupported.

## Presets

Choose presets to select the lanes and dedicated services to deploy. The table lists the seven presets in the public release. Verify that they work in each environment during installation.

| Folder | Purpose |
| --- | --- |
| [anthropic](presets/anthropic/) | Generate chat responses with Claude’s Messages API. |
| [colab](presets/colab/) | Manage Colab sessions, run code, and transfer files. |
| [gemini](presets/gemini/) | Send input including images, video, and audio to Gemini. |
| [github](presets/github/) | Work with issues, pull requests, Git, and more in specified repositories. |
| [jev](presets/jev/) | Send state and questions to the Jev API and receive decisions. |
| [openai_compatible](presets/openai_compatible/) | Send chat requests to OpenCode Go and the OpenAI API. |
| [openai_image](presets/openai_image/) | Generate and edit images with the OpenAI API and manage budgets. |

Select implementations in `presets` and keep only the lanes you want in `accounts`. For example, `openai_compatible` supports OpenAI and OpenCode Go independently. Both Mac and Linux support the bundled `file` adapter for `openai_image`.

## Repository layout

| Path | Contents |
| --- | --- |
| [portico/](portico/) | Core: HTTP and CLI request handling, shared types and validation. |
| [lanes/](lanes/) | Lane registration and loading, and shared parts for API lanes. |
| [runtime/](runtime/) | Code that runs after deployment: key bridge, daemons and worker isolation. |
| [setup/](setup/) | Installation, updates and removal for macOS and Linux. |
| [adapters/](adapters/) | Secret sources. Portico includes `file`. |
| [presets/](presets/) | One directory per preset with its implementation, help, tools and tests. |
| [clients/](clients/) | Caller tools: `pgh` for GitHub and configuration generators for Codex, opencode and Pi. |
| [docs/](docs/) | Documentation and [architecture diagrams](docs/diagram/README.md). |
| [tests/](tests/) | Tests that span several directories. |
| `site/`, `tests/site/` | Reserved for your own files. Portico ships nothing here. |

This layout has three goals:

- **Review what handles keys separately.** `runtime/` holds the code that keeps running, and `setup/` holds the code that installs it.
- **Add or remove a service in one place.** Files specific to a preset stay in its directory. Secret sources are separate, so you can change where keys come from without changing presets.
- **Pull updates with few conflicts.** Add your own files under new names and register them in `site/`. See [Customize Portico](docs/customizing.md).

## Quick start

For a first install, start with the [Linux prerequisites](setup/linux/README.md#prerequisites) or [Mac prerequisites](setup/mac/README.md#prerequisites). Follow the steps to secure the approved source under root control and check Python and the entrance account before creating settings.

For [automated replacement](docs/operations.md#automated-replacement), root copies the stage into a private workspace before review. Verification compares packaged sources byte for byte with the approved commit. Installation uses the same private copy.

See [Choosing presets](docs/operations.md#choosing-presets) to keep only the lanes and seats you need. To preview the Linux template from the reviewed source root, run this optional command. It retrieves no keys and installs nothing.

```sh
python3 -B -m setup.linux.settings template --enabled-only
```

After installation, as the entrance user, set `PORTICO_ROOT` to the deployment directory. On both Mac and Linux, run this command to see the seats and operations visible to you.

```sh
printf '%s\n' '{"operation":"portico.list","model":"portico","input":{}}' \
  | "$PORTICO_ROOT/portico"
```

On success, the command exits with code 0 and lists seats in the JSON field `result.seats`. The list includes pending seats.

## Documentation

- [Find seats and operations with the CLI](docs/discovery.md) · [HTTP and CLI inputs, limits, and errors](docs/contract.md)
- [Design and isolation assumptions](docs/architecture.md) · [Add a lane](docs/lane-api.md#add-your-own-lane) · [Naming conventions](docs/naming.md) · [Glossary](docs/glossary.md)
- [Customize Portico and pull updates](docs/customizing.md)
- [Operations and connectivity checks](docs/operations.md) · [Mac build inputs](docs/mac-build-inputs.md)

## Tests

Run from the repository root. Some tests depend on the OS or your privileges. Use a short temporary path on a filesystem that permits execution. On Linux, keep it outside the source tree.

Linux:

```sh
TMPDIR=/tmp python3 -B -m unittest discover -t . -s . -p 'test_*.py'
```

On macOS, `/tmp` is a symlink to a shared directory, so use a short path in your home directory:

```sh
mkdir -p ~/.portico-test
TMPDIR="$HOME/.portico-test" python3 -B -m unittest discover -t . -s . -p 'test_*.py'
```

## Feedback and contributions

Report bugs and suggest improvements in GitHub Issues. We do not accept pull requests from outside contributors. Never include keys or tokens in an issue.

Report vulnerabilities privately as described in the [security policy](SECURITY.md), not in an issue.

## License

[Apache-2.0](LICENSE) · [NOTICE](NOTICE)
