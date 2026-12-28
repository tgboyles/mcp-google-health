# Contributing

Thank you for helping. This project is small, and I review every change myself, so a little planning saves us both time. Everyone who takes part agrees to follow the [code of conduct](CODE_OF_CONDUCT.md).

## Contents

- [Before you start](#before-you-start)
- [Set up](#set-up)
- [Make the change](#make-the-change)
- [Open a pull request](#open-a-pull-request)
- [What I check](#what-i-check)

## Before you start

Report bugs and ask questions in [Q&A](https://github.com/tgboyles/mcp-google-health/discussions/new?category=q-a). Propose features in [Ideas](https://github.com/tgboyles/mcp-google-health/discussions/new?category=ideas). For anything larger than a small fix, propose it in Ideas before you write the code, since Google Health may not allow it.

Report security problems privately, as described in [SECURITY.md](SECURITY.md).

## Set up

You need Python 3.14. The tests run against a stand-in for Google Health, so they need no Google account.

```sh
git clone https://github.com/YOUR-NAME/mcp-google-health.git
cd mcp-google-health
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e '.[dev]'
```

To try a change with a real Google Health account, follow [docs/setup.md](docs/setup.md) through step 5.

## Make the change

- Make one change per pull request.
- Follow Google's [API documentation](https://developers.google.com/health) exactly. Field names, filters, and limits that look right but are not documented fail in production.
- Add tests for new behavior. The fakes in the tests reject any request Google's documentation does not allow, so extend them when you use a new part of the API.
- If you add a tool, update the tool list in the README and the expected tool names in `tests/test_auth.py`.
- If you need a new OAuth scope, add it to `config.py` and `docs/setup.md`, and say so in the pull request. A new scope signs everyone out.
- Keep tool descriptions short. Agents read them on every request.
- Never commit credentials or real health data, including in tests, logs, and screenshots.

Before you push, run the linter and the tests.

```sh
.venv/bin/python -m ruff check
.venv/bin/python -m pytest
```

## Open a pull request

Open it against `main` and fill in the template. Say whether you tried the change with a real Google Health account. That is not required, but it helps.

Tests run on GitHub after I approve them for outside contributors. The linter, the tests, the dependency check, and code scanning must pass, and the branch must be up to date with `main`. Pull requests are squashed into one commit when merged.

## What I check

Merging to `main` deploys to my live server, which holds other people's sign-in tokens. I look closely at changes to sign-in, the allowlist, token storage, dependencies, and the workflows, and I may ask you to split or reduce a change in those areas. I may also decline changes that add maintenance without clear benefit.
