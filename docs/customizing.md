# Customize Portico and pull updates

Add presets, secret sources, settings and records as new files. Leave the files that come with Portico unchanged to reduce conflicts when you pull updates.

## Where to put your files

Portico never ships files in `site/` or `tests/site/`. Both directories are yours. Create them when you need them.

| Path | Contents |
| --- | --- |
| `site/presets.json` | Presets you add, in the format `{"example": {}}`. |
| `site/adapters.json` | Secret sources you add, in the format `{"local": "local_store"}`. |
| `site/` | Other local settings and documentation, such as input files for `settings template --site`. |
| `tests/site/` | Tests that depend on your configuration. |
| `presets/<name>/` | The implementation, help and tests of a preset you add. |
| `adapters/<name>/` | The implementation of a secret source you add. |

Both JSON files are optional. Portico reads them together with the [standard presets](../presets/enabled.json) and [standard secret sources](../adapters/enabled.py). You cannot register a name or kind that already exists. Choose names that later versions of Portico are unlikely to use, for example by starting them with your organization's name.

Never put key values in these files. Store only key references.

## Add a preset

1. Create `presets/example/preset.json` and its implementation. Follow the [registration rules](lane-api.md#register-a-preset). You can [reuse the OpenAI-compatible driver](lane-api.md#openai-compatible-upstream) or [implement a typed operation](lane-api.md#shape-2--typed-operations).
2. Add `{"example": {}}` to `site/presets.json`. This adds the preset to the default selection for the checkout.
3. For deployment, also list the preset in `presets` in the deployment settings.

## Add a secret source

1. Implement the source in `adapters/local_store/__init__.py`. On Mac, put the Swift file in the same directory. See the [Python interface and Swift typecheck command](lane-api.md#add-a-secret-source).
2. Add `{"local": "local_store"}` to `site/adapters.json`. The key is the implementation's `kind`. The value is the name of a package directly under `adapters/`. Paths and symbolic links are invalid.

## Test your additions

Registration checks cover unselected presets too. Keep virtual environments and unrelated files outside the checkout because tests scan Python and Markdown files, including untracked files.

Run the [tests](../README.md#tests) from the repository root with your site files in place. Use a short temporary path for Unix sockets. Add `__init__.py` to new test packages so discovery can find them.

```sh
tmp=/tmp
if [ "$(uname)" = Darwin ]; then
    tmp="$HOME/.portico-test"
    mkdir -p "$tmp"
fi
TMPDIR="$tmp" python3 -B -m unittest discover -t . -s . -p 'test_*.py'
```

## Keep your files in a private repository

Commit custom registrations and implementations together in the approved private repository. For [automated replacement](operations.md#automated-replacement), the source owner creates an unprefixed tar with `git archive`. It omits uncommitted changes.

Files in `site/` can reveal account names, UIDs, destinations and key reference names. A GitHub fork of a public repository is also public. To keep these files private, create an empty private repository and pull Portico into it instead of forking.

```sh
git clone "$PORTICO_URL" portico
cd portico
git remote rename origin upstream
git remote set-url --push upstream DISABLED
git remote add origin "$PRIVATE_URL"
git push -u origin main
```

Set `PORTICO_URL` to the public Portico repository and `PRIVATE_URL` to your empty private repository. The invalid push URL prevents accidental pushes to the public repository.

To pull updates, merge the public branch and run the [tests](../README.md#tests) before deployment.

```sh
git fetch upstream
git merge upstream/main
```
