# Deploy to Cloud Run

Finish steps 1, 2, and 5 of [setup.md](setup.md) first. You need the project, all of the scopes, and the Web application client saved as `.secrets/web-client.json`. The project also needs [billing](https://console.cloud.google.com/billing/projects).

Run these commands from the root of the repository, in one terminal session.

## Contents

- [1. Set the names](#1-set-the-names)
- [2. Create the database and the server's account](#2-create-the-database-and-the-servers-account)
- [3. Store the secrets](#3-store-the-secrets)
- [4. Deploy](#4-deploy)
- [5. Connect an agent](#5-connect-an-agent)
- [Allow another person](#allow-another-person)
- [Deploy from GitHub](#deploy-from-github)

## 1. Set the names

```sh
export PROJECT_ID=your-project-id
export REGION=us-central1
export ALLOWED_EMAIL=you@example.com
export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
export SERVER_ACCOUNT="health-mcp@$PROJECT_ID.iam.gserviceaccount.com"
export PUBLIC_URL="https://health-mcp-$PROJECT_NUMBER.$REGION.run.app"
```

## 2. Create the database and the server's account

The database location cannot be changed later.

```sh
gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com firestore.googleapis.com \
  secretmanager.googleapis.com --project="$PROJECT_ID"
gcloud firestore databases create --location="$REGION" --project="$PROJECT_ID"
gcloud iam service-accounts create health-mcp --project="$PROJECT_ID"
gcloud projects add-iam-policy-binding "$PROJECT_ID" --condition=None \
  --member="serviceAccount:$SERVER_ACCOUNT" --role=roles/datastore.user
gcloud projects add-iam-policy-binding "$PROJECT_ID" --condition=None \
  --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
  --role=roles/run.builder
```

## 3. Store the secrets

```sh
read_client() {
  python3 -c 'import json, sys; sys.stdout.write(json.load(open(".secrets/web-client.json"))["web"][sys.argv[1]])' "$1"
}
save_secret() {
  gcloud secrets create "$1" --data-file=- --project="$PROJECT_ID"
  gcloud secrets add-iam-policy-binding "$1" --project="$PROJECT_ID" \
    --member="serviceAccount:$SERVER_ACCOUNT" --role=roles/secretmanager.secretAccessor
}
read_client client_secret | save_secret google-client-secret
openssl rand -hex 32 | tr -d '\n' | save_secret signing-key
openssl rand -hex 32 | tr -d '\n' | save_secret encryption-key
```

Changing either key later signs everyone out.

## 4. Deploy

New permissions can take a few minutes to apply. If the build is refused, wait and run this again.

```sh
gcloud run deploy health-mcp --source=. --project="$PROJECT_ID" --region="$REGION" \
  --service-account="$SERVER_ACCOUNT" --allow-unauthenticated \
  --min-instances=0 --max-instances=1 --memory=512Mi --cpu=1 --cpu-boost --timeout=240 \
  --set-env-vars="GOOGLE_CLIENT_ID=$(read_client client_id),PUBLIC_URL=$PUBLIC_URL,ALLOWED_EMAILS=$ALLOWED_EMAIL,TOKEN_STORE=firestore" \
  --set-secrets=GOOGLE_CLIENT_SECRET=google-client-secret:1,SIGNING_KEY=signing-key:1,ENCRYPTION_KEY=encryption-key:1
```

The server has to be reachable from the internet for agents to use it. Anyone can load the sign-in page, but only allowed accounts get past it.

## 5. Connect an agent

1. Under [Clients](https://console.cloud.google.com/auth/clients), open the Web application client and add your `PUBLIC_URL` followed by `/auth/callback` as an authorized redirect URI.
2. Follow [Configuring Agents](../README.md#configuring-agents). Your server address is your `PUBLIC_URL` followed by `/mcp`.

Google ends sign-ins after 7 days while the app's status is **Testing**. Changing it to **In production** under [Audience](https://console.cloud.google.com/auth/audience) should prevent that. The unverified app warning remains.

## Allow another person

While the app is in **Testing**, add their Google account as a test user under [Audience](https://console.cloud.google.com/auth/audience). Then set the full list of allowed addresses. This replaces the old list, so include everyone.

```sh
gcloud run services update health-mcp --project="$PROJECT_ID" --region="$REGION" \
  --update-env-vars='^;^ALLOWED_EMAILS=you@example.com,friend@example.com'
```

Send them the server address and a link to [Configuring Agents](../README.md#configuring-agents). To remove someone, set the list again without them.

## Deploy from GitHub

This is optional. It lets a merge to `main` in your fork deploy the server without storing a Google key.

```sh
export GITHUB_REPO=your-name/mcp-google-health
export REPO_ID=$(gh api "repos/$GITHUB_REPO" --jq .id)
export DEPLOY_ACCOUNT="github-deploy@$PROJECT_ID.iam.gserviceaccount.com"

gcloud services enable iam.googleapis.com iamcredentials.googleapis.com \
  sts.googleapis.com --project="$PROJECT_ID"
gcloud iam service-accounts create github-deploy --project="$PROJECT_ID"
gcloud iam workload-identity-pools create github --location=global --project="$PROJECT_ID"
gcloud iam workload-identity-pools providers create-oidc health-mcp --location=global \
  --workload-identity-pool=github --project="$PROJECT_ID" \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping='google.subject=assertion.sub,attribute.repository_id=assertion.repository_id' \
  --attribute-condition="assertion.repository_id == '$REPO_ID' && assertion.ref == 'refs/heads/main'"

gcloud artifacts repositories add-iam-policy-binding cloud-run-source-deploy \
  --location="$REGION" --project="$PROJECT_ID" \
  --member="serviceAccount:$DEPLOY_ACCOUNT" --role=roles/artifactregistry.writer
gcloud run services add-iam-policy-binding health-mcp --region="$REGION" --project="$PROJECT_ID" \
  --member="serviceAccount:$DEPLOY_ACCOUNT" --role=roles/run.developer
gcloud iam service-accounts add-iam-policy-binding "$SERVER_ACCOUNT" --project="$PROJECT_ID" \
  --member="serviceAccount:$DEPLOY_ACCOUNT" --role=roles/iam.serviceAccountUser
gcloud iam service-accounts add-iam-policy-binding "$DEPLOY_ACCOUNT" --project="$PROJECT_ID" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/attribute.repository_id/$REPO_ID"
```

Then replace the project ID, project number, and region in [deploy.yml](../.github/workflows/deploy.yml) with yours. Protect `main`, because anyone who can push to it controls the server.
