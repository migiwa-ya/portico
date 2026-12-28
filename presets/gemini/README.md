# Gemini API

Linux and Mac support `file`. Add `"gemini":{}` to `presets`.

## Configuration and keys

In `accounts.gemini-api`, set `binding` to `{"kind":"file","name":"gemini-api"}` and `prefix` to a prefix safe to publish. Put only the API key in the protected input `gemini-api`, without a newline.

Verify that `egress` in `lane-runtime.json` is `generativelanguage.googleapis.com:443`.

## Operations and limits

`chat.generate` uses `gemini-3.8-flash` and `gemini-pro-latest`. Both seats default to 8,000 output tokens with a maximum of 65,536. The [lane definition](definition.json) and [operation help](help.json) are registered with the [adapter](adapter.py). See the [public contract](../../docs/contract.md) for image, video and audio input requirements.

## Checks

Run `python3 -m unittest discover -t . -s presets/gemini/tests` from the repository root.

These checks make live upstream calls and may incur charges. Use a trusted terminal and trusted source code. Use only keys and inputs approved for acceptance testing.

- Check listing and generation for Flash and Pro, multiple turns, system messages, JPEG/PNG, aggregated SSE, the regular CLI, usage and compatibility with OpenCode Go if installed alongside Gemini. Verify that Portico rejects tools and GIFs before sending anything to Gemini.
- After deployment, send Flash two MP4s with audio, one lasting 5 seconds (about 2 MB) and one lasting 27 seconds (about 14 MB). Check input tokens and verify that the response mentions both visuals and audio at different timestamps. Verify that an MP4 over 16 MiB returns HTTP 400 with `error_details.reason` set to `media_limit_exceeded`. [Video and audio input contract](../../docs/contract.md#video-and-audio-input)
- On both seats, check explicit refusal alone, explicit refusal with no candidates and no candidates without explicit refusal. Use synthetic controls for cases you cannot reproduce upstream. For HTTP JSON and aggregated SSE requests and the regular CLI, use the acceptance criteria in the [Gemini fixed failure contract](../../docs/contract.md#fixed-failure-for-safety-refusals-and-missing-candidates).
