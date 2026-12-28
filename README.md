# mcp-google-health

An [MCP](https://modelcontextprotocol.io) server that connects AI agents such as Claude to Google Health. Tell your agent what you ate and it logs the meal. Ask how your sleep tracks with your steps and it runs the numbers.

This is a personal project. It is not affiliated with Google, Anthropic, or OpenAI, and it does not give medical advice.

## Contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Request access](#request-access)
- [Configuring Agents](#configuring-agents)
  - [Claude](#claude)
  - [Gemini](#gemini)
  - [ChatGPT](#chatgpt)
  - [If something goes wrong](#if-something-goes-wrong)
- [Get help or suggest a feature](#get-help-or-suggest-a-feature)
- [Deploy your own](#deploy-your-own)
- [Develop locally](#develop-locally)
- [Submit a pull request](#submit-a-pull-request)
- [Report a security problem](#report-a-security-problem)
- [License](#license)

## What it does

| Tool | Purpose |
|---|---|
| `log_meal` | Log foods with estimated calories and nutrients |
| `log_water` | Log water |
| `log_measurement` | Log weight, body fat, or height |
| `log_exercise` | Log a workout |
| `log_sleep` | Log a night of sleep or a nap |
| `log_mood` | Log how you felt |
| `log_symptoms` | Log symptoms |
| `search_foods` | Find a food in Google's food list |
| `log_found_food` | Log a food from that search, with Google's nutrition data |
| `list_entries` | List individual entries from any source, including workouts, ECGs, and heart alerts |
| `update_entry` | Change an entry this server added |
| `delete_entries` | Delete entries this server added |
| `get_daily_summary` | Show food, water, steps, exercise, sleep, resting heart rate, and weight by day |
| `get_daily_metrics` | Show activity, heart, recovery, breathing, temperature, and running metrics by day |
| `get_timeline` | Show one metric by minute, by hour, or reading by reading |
| `analyze_relationship` | Measure how two daily metrics move together |
| `get_profile` | Show your age, time zone, units, and stride length |
| `update_settings` | Change your units or stride length |
| `list_devices` | Show paired devices, battery levels, and last sync |

Google Health sets some limits.

- This server cannot change or delete data that came from another app or device.
- Foods logged with `log_meal` cannot be edited. Delete them and log them again.
- Moods and symptoms can be logged and deleted but not read back.
- Goals are not available to other apps.
- Google offers no food search, so `search_foods` reads through the food list and may stop before the end.

## How it works

The server is written in Python with [FastMCP](https://gofastmcp.com) and runs on Google Cloud Run. You sign in with Google, and only email addresses on the server's allowlist get in.

Health data is read from Google when you ask for it. The server does not store it. Sign-in tokens are encrypted and kept in Firestore.

## Request access

My server is private, and access is by invitation. To ask for it, email me at the address on [my GitHub profile](https://github.com/tgboyles). Include the Google account you use for Google Health and a sentence about how you plan to use it. Do not send health data. I may say no.

If I add you, I will send you the server address. Then follow [Configuring Agents](#configuring-agents). Accounts managed by a workplace or school do not work with Google Health.

Know what you are agreeing to. Your health data passes through a server I run. Your sign-in tokens are encrypted, but I hold the key, so you are trusting me with access to your data. Every agent you connect gets the full set of permissions, read and write, so a misbehaving agent session can see or change anything this server can. If that is not acceptable, run your own copy. You can withdraw access at any time from [your Google account](https://myaccount.google.com/connections).

## Configuring Agents

You need a server address and an account on its allowlist. The address ends in `/mcp`, such as `https://your-server.example/mcp`. Use your own in place of that one below.

Every agent opens a Google sign-in page the first time. Use the account that was given access. Google warns that the app is unverified, so continue only if you trust whoever runs the server. Grant every permission, because sign-in is refused if any are missing.

What you ask for is also sent to the company behind your agent, under its privacy terms.

I use Claude. The ChatGPT and Gemini steps follow their documentation, but I have not confirmed them with a real account.

### Claude

1. On the web or in the desktop app, open the [connectors page](https://claude.ai/customize/connectors).
2. Click **+ Add**, then **Add custom connector**.
3. Enter the server address and continue. Keep the sign-in method Claude detects, which should be OAuth.
4. Click **Add**, then connect and sign in.

The connector also works in the mobile app once it is added. On Team and Enterprise plans, an owner has to add it first. See [Claude's guide](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

For Claude Code, run this command. Then run `/mcp` inside Claude Code to sign in.

```sh
claude mcp add --transport http --scope user google-health https://your-server.example/mcp
```

### Gemini

Google limits custom apps to personal accounts in the US, in English, for people 18 or over. History must be on.

1. On a computer, open [gemini.google.com](https://gemini.google.com).
2. Go to **Settings**, then **Connected Apps**. If it is missing, click **Personal Intelligence** first.
3. Under **Custom apps**, add a custom app and enter the server address. Leave the client ID and secret blank.
4. Click **Next** and sign in.

The app then works on the web and in the mobile app. Type `@` in a prompt to choose it. See [Google's guide](https://support.google.com/gemini/answer/17209137).

For Gemini CLI, run this command. Then run `/mcp auth google-health` inside Gemini CLI to sign in.

```sh
gemini mcp add --transport http --scope user google-health https://your-server.example/mcp
```

### ChatGPT

1. On the web, open [Plugins](https://chatgpt.com/plugins).
2. Click the plus button, then **Add custom MCP server**.
3. Enter a name. Under **Connection**, enter the server address.
4. Choose **OAuth** for authentication and leave the client ID and secret blank.
5. Review the risk warning, then click **Create as a plugin**.
6. Install the plugin and sign in.

Type `@` in a prompt to choose it. A workspace administrator may have to allow custom servers. See [OpenAI's guide](https://developers.openai.com/api/docs/guides/custom-mcp-server).

### If something goes wrong

- **Tools are missing.** Start a new chat. If that fails, remove the server from your agent and add it again.
- **Sign-in fails the first time.** The server may have been waking up. Try again.
- **You are asked to sign in every week.** Google ends sign-ins after 7 days while the server's Google app is in testing.

If none of that helps, ask in [Discussions](#get-help-or-suggest-a-feature).

## Get help or suggest a feature

Use [GitHub Discussions](https://github.com/tgboyles/mcp-google-health/discussions) for everything except access requests and security problems.

- To report a bug or ask a question, start a discussion in [Q&A](https://github.com/tgboyles/mcp-google-health/discussions/new?category=q-a).
- To request a feature or propose a change, start one in [Ideas](https://github.com/tgboyles/mcp-google-health/discussions/new?category=ideas).
- Search first, since someone may have asked already.

Discussions are public. Do not post health data, tokens, or your email address. Report security problems privately, as described in [Report a security problem](#report-a-security-problem).

## Deploy your own

You need a personal Google account, a Google Cloud project with billing, and the [gcloud CLI](https://cloud.google.com/sdk/docs/install).

1. Follow [docs/setup.md](docs/setup.md) to create the project, the consent screen, and the OAuth clients.
2. Follow [docs/deploy.md](docs/deploy.md) to put the server on Cloud Run.
3. Connect your agent as described in [Configuring Agents](#configuring-agents).

The server shuts down when idle, so the cost for one person should be low. Set a budget alert anyway.

## Develop locally

You need Python 3.14, the version used in production. The tests run against a stand-in for Google Health, so they need no Google account.

```sh
git clone https://github.com/tgboyles/mcp-google-health.git
cd mcp-google-health
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m ruff check
.venv/bin/python -m pytest
```

To run the server against your own Google Health account, follow [docs/setup.md](docs/setup.md) through step 5.

| Path | Contents |
|---|---|
| [server.py](src/mcp_google_health/server.py) | The tools |
| [health.py](src/mcp_google_health/health.py) | The Google Health API client |
| [metrics.py](src/mcp_google_health/metrics.py) | Metrics by day and through the day |
| [foods.py](src/mcp_google_health/foods.py) | Food search |
| [feelings.py](src/mcp_google_health/feelings.py) | The moods and symptoms Google accepts |
| [account.py](src/mcp_google_health/account.py) | Profile, settings, and devices |
| [auth.py](src/mcp_google_health/auth.py) | Google sign-in and the allowlist |
| [analysis.py](src/mcp_google_health/analysis.py) | Correlations |
| [startup.py](src/mcp_google_health/startup.py) | Faster cold starts on Cloud Run |

## Submit a pull request

1. For anything large, propose it in [Ideas](https://github.com/tgboyles/mcp-google-health/discussions/new?category=ideas) before you write it.
2. Fork the repository and create a branch.
3. Make one change per pull request, and add tests for new behavior.
4. Run the linter and the tests.
5. Open a pull request against `main`. Say what changed, why, and whether you tried it with a real Google Health account.

Tests run on GitHub after I approve them for outside contributors. They must pass before a merge, and the branch must be up to date with `main`. Merging deploys to my live server, so I review changes to sign-in, dependencies, and workflows closely.

Never commit credentials or real health data, including in tests and screenshots.

## Report a security problem

Use [private vulnerability reporting](https://github.com/tgboyles/mcp-google-health/security/advisories/new), not a public pull request. See [SECURITY.md](SECURITY.md) for what to include.

## License

[MIT](LICENSE)
