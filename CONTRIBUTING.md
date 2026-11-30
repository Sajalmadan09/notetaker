# Contributing to Kiroku

Thanks for helping. Bug reports, ideas and pull requests are all welcome.

## Reporting a bug or suggesting an idea

Open an issue. For bugs, include your macOS version, your Kiroku version (Kiroku → About, or
the release you downloaded) and what you expected to happen. Please don't attach recordings
of other people.

## Making a change

1. Fork the repo and create a branch from `main`.
2. Make your change and run the checks below.
3. Open a pull request against `main` and say what it changes and why. Screenshots help
   for anything visible.

`main` is protected: every change goes through a pull request, the tests must pass, and a
maintainer reviews it before it's merged.

## Setting up

You need a Mac with Apple silicon, [uv](https://docs.astral.sh/uv/), Node.js and Xcode's
command line tools.

```bash
uv sync                                   # Python environment
uv run python -m notetaker                # run the app (server on 127.0.0.1:8010 + window)
cd web && npm ci && npm run dev           # web UI with hot reload (proxied to the server)
cd swift && swift build -c release        # dictation / floating button / meeting recorder helper
bash scripts/package_macos.sh             # build dist/Kiroku.app and the release zips
```

The speech models download on first use (some are gated on Hugging Face; the app's setup
page explains). The Chrome extension lives in `extension/`: load it unpacked from
chrome://extensions.

## Checks (the same ones run on every pull request)

```bash
uv run pytest -q
for f in extension/*.js; do node --check "$f"; done
node --test tests/ext_ics.test.mjs
(cd web && npm run build)
(cd swift && swift build -c release)
```

Tests that need the speech models are skipped when they aren't downloaded.

## What fits Kiroku

- **Local first.** Audio never leaves the Mac. Anything that sends text online (AI notes,
  connectors) must be something the user switches on, and the app must say so.
- **No new heavy dependencies** without a good reason; prefer what's already in the project.
- **The look is manga ink-on-paper:** paper and ink colours, one red accent, hard borders.
  No gradients, glows or sparkles.
- **Plain words in the UI.** Write for people who aren't technical.

By contributing you agree that your contribution is licensed under the MIT License, like
the rest of the project.
