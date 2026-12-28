# Security policy

This server handles health data and Google sign-in tokens, so I treat security reports as urgent.

## Report a problem

Use [private vulnerability reporting](https://github.com/tgboyles/mcp-google-health/security/advisories/new). Only I can see the report. Do not open a public issue or pull request, and do not include real health data.

Say what the problem is, how to reproduce it, and what an attacker could do with it. I will reply within a week.

## Scope

In scope:

- The code in this repository, including sign-in, the allowlist, token storage, and the tools.
- The deployment workflow and its access to Google Cloud.

Out of scope:

- Google Health, Google sign-in, and the AI agents that connect to the server. Report those to Google, Anthropic, OpenAI, or the agent's maker.
- Copies of this server that other people run.

## Supported versions

Only the latest release is supported. Fixes go to `main` and deploy from there.
