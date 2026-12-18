# The Commons

The Commons is a local-first research runtime for independent proposals, rotating
critique and evidence checks. This public distribution starts with a fresh
history. Study transcripts, evaluation answers and personal workspaces stay private.

The code is available under the MIT license.

## Run locally

Use Python 3.11 or 3.12 in a fresh virtual environment.

```sh
python -m pip install -r qualification.txt
python -m pip install --no-build-isolation ".[gui,test]"
commons cycle
commons status
commons export --output round.md
commons-gui open
```

The command above runs a simulation. Keep the generated database and exports
private. For included ChatGPT usage, use Settings to create an isolated Codex
profile, sign in, and check usage and model availability. For the CLI, use
`commons cycle --codex --codex-home PROFILE --codex-model MODEL --codex-effort low`
only after confirming that pair and the twelve-attempt default budget. The
separate `--live` option uses paid OpenRouter.

## Verify

Run `python -m unittest discover -s tests -v` after installing. Tests use
offline fixtures. The sample workspace database, historical evaluation packs,
research archives, and private project records are intentionally excluded.
Commands requiring those inputs need separately supplied data.
