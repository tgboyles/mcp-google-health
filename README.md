# mcp-google-health

An [MCP](https://modelcontextprotocol.io) server that connects Claude to Google Health. Tell Claude what you ate and it logs the meal. Ask how your sleep tracks with your steps and it runs the numbers.

This is a personal project. It is not affiliated with Google or Anthropic, and it does not give medical advice.

## What it does

| Tool | Purpose |
|---|---|
| `log_meal` | Log foods with estimated calories and nutrients |
| `log_water` | Log water |
| `log_measurement` | Log weight or body fat |
| `log_exercise` | Log a workout |
| `log_sleep` | Log a night of sleep or a nap |
| `list_entries` | List individual entries from any source, including trackers |
| `delete_entries` | Delete entries this server added |
| `get_daily_summary` | Show food, water, steps, exercise, sleep, resting heart rate, and weight by day |
| `analyze_relationship` | Measure how two daily metrics move together |

Google Health does not let this server change or delete data that came from another app or device. Entries cannot be edited, so a correction means deleting the entry and logging it again.

## How it works

The server is written in Python with [FastMCP](https://gofastmcp.com) and runs on Google Cloud Run. You sign in with Google, and only email addresses on the server's allowlist get in.

Health data is read from Google when you ask for it. The server does not store it. Sign-in tokens are encrypted and kept in Firestore.

## Request access

My server is private, and access is by invitation. To ask for it, email me at the address on [my GitHub profile](https://github.com/tgboyles). Include the Google account you use for Google Health and a sentence about how you plan to use it. Do not send health data. I may say no.

If I add you, I will send you the server address. In Claude's settings, add it as a custom connector and sign in with that Google account. Google will warn you that the app is unverified. Accounts managed by a workplace or school do not work with Google Health.

Know what you are agreeing to. Your health data passes through a server I run. Your sign-in tokens are encrypted, but I hold the key, so you are trusting me with access to your data. If that is not acceptable, run your own copy. You can withdraw access at any time from [your Google account](https://myaccount.google.com/connections).

## Deploy your own

You need a personal Google account, a Google Cloud project with billing, and the [gcloud CLI](https://cloud.google.com/sdk/docs/install).

1. Follow [docs/setup.md](docs/setup.md) to create the project, the consent screen, and the OAuth clients.
2. Follow [docs/deploy.md](docs/deploy.md) to put the server on Cloud Run and connect Claude to it.

The server shuts down when idle, so the cost for one person should be low. Set a budget alert anyway.

## Develop locally

You need Python 3.14, the version used in production. The tests run against a stand-in for Google Health, so they need no Google account.

```sh
git clone https://github.com/tgboyles/mcp-google-health.git
cd mcp-google-health
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```

To run the server against your own Google Health account, follow [docs/setup.md](docs/setup.md) through step 5.

| Path | Contents |
|---|---|
| [server.py](src/mcp_google_health/server.py) | The tools |
| [health.py](src/mcp_google_health/health.py) | The Google Health API client |
| [auth.py](src/mcp_google_health/auth.py) | Google sign-in and the allowlist |
| [analysis.py](src/mcp_google_health/analysis.py) | Correlations |
| [startup.py](src/mcp_google_health/startup.py) | Faster cold starts on Cloud Run |

## Submit a pull request

1. For anything large, email me before you write it.
2. Fork the repository and create a branch.
3. Make one change per pull request, and add tests for new behavior.
4. Run the tests.
5. Open a pull request against `main`. Say what changed, why, and whether you tried it with a real Google Health account.

Tests run on GitHub after I approve them for outside contributors. They must pass before a merge, and the branch must be up to date with `main`. Merging deploys to my live server, so I review changes to sign-in, dependencies, and workflows closely.

Never commit credentials or real health data, including in tests and screenshots.

## Report a security problem

Do not open a public pull request for it. Email me at the address on [my GitHub profile](https://github.com/tgboyles).

## License

[MIT](LICENSE)
