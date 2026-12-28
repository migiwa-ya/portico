# Approval inputs for Mac deployment

Prepare the pinned Python version, deployment settings, and executables required by the selected lanes. Independently verify the Python executable’s SHA-256 and signing Team ID. Review additional tools against the selected preset’s requirements. The build signs the generated bridge ad hoc with `codesign --sign -` and verifies it locally. Whoever prepares the deployment must give the SHA-256 hash of the generated `review.json` to the person performing installation as root. See the [Mac installation instructions](../setup/mac/README.md#portico-installation).

If `file` is the only secret source, pass `-` as both the third and fourth arguments as shown below. Use absolute paths for the settings and the new staging directory.

```sh
PYTHON_BIN="$PYTHON_BIN" sh setup/mac/build.sh "$SETTINGS" "$STAGE" - -
```
