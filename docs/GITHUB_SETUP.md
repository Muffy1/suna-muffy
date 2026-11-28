# GitHub Setup for the Muffy1 Org (PAT, App, Actions)

How to wire up GitHub access so CI/CD and automation work on this fork.
Tokens and App keys are shown once on github.com: store them in a password
manager right away, and never paste them into chats, issues or commits.

## 1. Fine-grained personal access token (PAT)

1. github.com → Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token.
2. Resource owner: the `Muffy1` organization, not your personal account.
   If `Muffy1` is not listed, first allow fine-grained PATs in
   Org Settings → Third-party Access → Personal access tokens.
3. Repository access: "Only select repositories" → `suna-muffy` and
   `Suna-muff-Generalist-AI-Agent`.
4. Repository permissions (minimum for CI/CD and automation):
   - Contents: Read and write
   - Pull requests: Read and write
   - Actions: Read and write
   - Workflows: Read and write
   - Secrets: Read and write (only if automating secret setup)
   - Packages (GHCR image pushes) are an account permission on classic
     tokens; for Actions, prefer the built-in `GITHUB_TOKEN` with
     `packages: write`.
5. Set an expiry (90 days recommended) and generate.

Use it as `GH_TOKEN` for the `gh` CLI, for example with
`scripts/setup-github-secrets.sh Muffy1/suna-muffy`.

## 2. GitHub App (preferred over a PAT for org automation)

An App gives scoped, revocable credentials that don't belong to one person.

1. Org Settings (Muffy1) → Developer settings → GitHub Apps → New GitHub App.
2. Homepage URL: this repository's URL. Turn webhooks off unless needed.
3. Repository permissions: Contents, Pull requests, Actions, Checks
   (all Read and write).
4. Create the App, then Generate a private key (downloads a `.pem`).
5. Install App on the Muffy1 org, limited to the Suna repositories.
6. Store the App ID as an Actions variable `APP_ID` and the key as a secret
   `APP_PRIVATE_KEY`, then mint short-lived tokens in workflows:

   ```yaml
   - uses: actions/create-github-app-token@v1
     id: app-token
     with:
       app-id: ${{ vars.APP_ID }}
       private-key: ${{ secrets.APP_PRIVATE_KEY }}
   ```

## 3. Org and repository settings

- Org Settings → Actions → General: allow GitHub Actions; set workflow
  permissions to "Read and write" if workflows push images or commits.
- Repo Settings → Actions → General: same, per repository.
- Repo Settings → Secrets and variables → Actions: add the secrets below.

## 4. Actions secrets used by this repo's workflows

Run `scripts/setup-github-secrets.sh [owner/repo]` (needs `gh`), or add
them by hand. See `.github/CICD_SETUP.md` for what each one does.

| Secret | Used for |
| --- | --- |
| `AWS_DEV_HOST`, `AWS_DEV_USERNAME`, `AWS_DEV_KEY` | DEV deploy |
| `AWS_STAGING_HOST`, `AWS_STAGING_USERNAME`, `AWS_STAGING_KEY` | STAGING deploy |
| `AWS_PRODUCTION_HOST`, `AWS_PRODUCTION_USERNAME`, `AWS_PRODUCTION_KEY` | PRODUCTION deploy |
| `AWS_DEPLOYMENT_ROLE` | ECS deploy |
| `{DEV,STAGING,PRODUCTION}_SUPABASE_URL`, `_SUPABASE_ANON_KEY`, `_SUPABASE_SERVICE_ROLE_KEY`, `_SUPABASE_JWT_SECRET` | per-environment backend config |
| `{DEV,STAGING,PRODUCTION}_KORTIX_ADMIN_API_KEY` | admin API |
| `DEV_DATABASE_URL`, `STAGING_DATABASE_URL`, `PROD_DATABASE_URL` | `sync-db-to-staging.yml` |

`GITHUB_TOKEN` is provided automatically. Use a PAT or App token only when
a workflow needs cross-repo access or must trigger other workflows.

## 5. Branch strategy (existing workflows)

- `main` → auto-deploys DEV
- `staging` → auto-deploys STAGING
- `PRODUCTION` → auto-deploys PRODUCTION
- `promote-branch.yml` promotes main → staging → PRODUCTION
