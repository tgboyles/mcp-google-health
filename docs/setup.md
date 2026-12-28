# Google Cloud setup

These steps create what `scripts/check_access.py` needs. Use a personal Google account for the health data. Workspace accounts cannot link to Google Health.

## Contents

- [1. Create the project](#1-create-the-project)
- [2. Configure the consent screen](#2-configure-the-consent-screen)
- [3. Create a desktop client](#3-create-a-desktop-client)
- [4. Run the check](#4-run-the-check)
- [5. Run the server locally](#5-run-the-server-locally)
- [Run the tests](#run-the-tests)
- [Deployment](#deployment)

## 1. Create the project

Project IDs are unique across Google Cloud, so choose your own. The ID cannot contain "google".

```sh
export PROJECT_ID=your-project-id
gcloud projects create "$PROJECT_ID" --name="mcp-google-health"
gcloud services enable health.googleapis.com --project="$PROJECT_ID"
```

## 2. Configure the consent screen

Open <https://console.cloud.google.com/auth/overview> and select the project.

1. Click **Get started**. Enter an app name and support email.
2. Set the audience to **External**.
3. Under **Audience**, leave the status as **Testing** and add your account as a test user.
4. Under **Data Access**, add these Google Health API scopes:
   - `.activity_and_fitness.readonly`
   - `.nutrition.readonly`
   - `.nutrition.writeonly`

## 3. Create a desktop client

Under **Clients**, create a client of type **Desktop app** and download the JSON file. Save it as `.secrets/client.json`. Git ignores that folder.

The hosted server will need a separate client of type **Web application**.

## 4. Run the check

```sh
python3 scripts/check_access.py .secrets/client.json
```

Google shows a warning that the app is unverified. Continue and grant every permission.

The script reads a week of steps, logs a 1 kcal test snack, reads it back, and deletes it. It does not save tokens or health data.

## 5. Run the server locally

1. Under **Data Access**, also add these scopes:
   - `.activity_and_fitness.writeonly`
   - `.ecg.readonly`
   - `.health_metrics_and_measurements.readonly`
   - `.health_metrics_and_measurements.writeonly`
   - `.irn.readonly`
   - `.logged_symptoms.writeonly`
   - `.mindfulness.readonly`
   - `.mindfulness.writeonly`
   - `.profile.readonly`
   - `.profile.writeonly`
   - `.settings.readonly`
   - `.settings.writeonly`
   - `.sleep.readonly`
   - `.sleep.writeonly`
2. Under **Clients**, create a client of type **Web application**. Add this authorized redirect URI:

   ```
   http://localhost:8080/auth/callback
   ```

3. Download the JSON file and save it as `.secrets/web-client.json`.
4. Install and start the server. Only the address you pass can sign in.

   ```sh
   python3.14 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/pip install --no-deps -e .
   scripts/run_local.sh you@example.com
   ```

5. In another terminal, connect Claude Code. Then run `/mcp` inside Claude Code to sign in.

   ```sh
   claude mcp add --transport http google-health http://localhost:8080/mcp
   ```

## Run the tests

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m ruff check
.venv/bin/python -m pytest
```

## Deployment

To set up a server for the first time, see [deploy.md](deploy.md).

Merging to `main` runs [deploy.yml](../.github/workflows/deploy.yml). It runs the tests, builds the image, and starts the new version without traffic. Live traffic moves only if that version passes a health check, and it moves back if the live check fails.

The pipeline changes only the code. Change settings, secrets, and OAuth scopes in Google Cloud yourself.

Each successful deployment also publishes a GitHub release with notes from the merged pull requests. The patch number goes up by one each time. To start a new series, change `version` in `pyproject.toml`, such as to `0.2.0`.

GitHub signs in through Workload Identity Federation, so there is no key to store. Google accepts only this repository's `main` branch. The `github-deploy` service account can push images and update the `health-mcp` service, and has no project-wide roles.

To undo a deployment, list the versions and pick an earlier one:

```sh
gcloud run revisions list --service=health-mcp --region=us-central1 --project="$PROJECT_ID"
gcloud run services update-traffic health-mcp --to-revisions=REVISION=100 \
  --region=us-central1 --project="$PROJECT_ID"
```

The next merge to `main` replaces it, so revert the bad commit as well.
