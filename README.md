# rdeploy

A CLI tool that makes it easy to build and deploy applications to Kubernetes on GCP. It wraps common tools (helm, kubectl, gcloud) into simple commands configured via a project-level YAML file.

## Installation

```bash
pip install rdeploy
```

## Quick Start

1. Create an `rdeploy.yaml` in your project root (see [Configuration](#configuration))
2. Run commands:

```bash
# Set cluster context
rdeploy set-context staging

# Build and push docker image
rdeploy cloudbuild staging v1.2.3

# Deploy to kubernetes
rdeploy upgrade staging v1.2.3

# Create a new release tag
rdeploy git-release patch
```

## Commands

`rdeploy <command> --help` (or `-h`) shows a command's arguments and options
and does nothing else, wherever it is on the line. An option the command
doesn't have is an error.

`helm`, `manage` and `compose` pass their command on to the other tool as one
quoted argument, options included: `rdeploy manage staging "migrate --plan"`.
A bare `--help` still shows rdeploy's own help; for the other tool's, use
`rdeploy manage staging help`.

| Command | Description |
|---------|-------------|
| `set-project` | Set the active GCP project |
| `set-cluster` | Set the active Kubernetes cluster |
| `set-context` | Switch cluster and namespace context |
| `kubectl-login` | Sign kubectl in to GKE under certificate-based access (see [kubectl under certificate-based access](#kubectl-under-certificate-based-access)) |
| `activate` | Fetch and set project, cluster, and namespace |
| `install` | Install a Helm chart deployment |
| `upgrade` | Upgrade a Helm deployment to a new image tag (atomic by default: waits for the rollout and rolls back on failure; use `--no-atomic` to skip, `--timeout` to adjust the wait, default `15m`). With `secretManager.enabled`, checks the secrets first (`--no-secret-check` skips it) |
| `helm` | Run arbitrary Helm commands |
| `helm-setup` | Download and configure a local Helm binary |
| `git-release` | Bump version and push a git tag |
| `next-version` | Show what the next version number would be |
| `latest-version` | Show the current latest version from git tags |
| `build` | Build and push a Docker image |
| `cloudbuild` | Build a Docker image via Google Cloud Build |
| `live-image` | Display the currently deployed image and tag |
| `shell` | Exec into a management container |
| `manage` | Run a Django management command in-cluster |
| `task` | Run a one-off command as a Kubernetes Job through Flux, for services with `gitops_repo` (see [One-off tasks through Flux](#one-off-tasks-through-flux)) |
| `release` | Push the next release tag to a config repo Flux follows by tag; `--rollback` tags the previous release (see [Release tags for Flux](#release-tags-for-flux)) |
| `task logs` | Print a task's output from Cloud Logging |
| `create-namespace` | Create a Kubernetes namespace |
| `secret list` | List a service's Secret Manager secrets and their newest version, never values (see [Secrets in Secret Manager](#secrets-in-secret-manager)) |
| `secret set` | Add a new version of a secret, from a hidden prompt or stdin |
| `secret check` | Check every key in `secretManager.keys` has an enabled version |
| `secret restart` | Restart the release's deployments so pods read new values |
| `secret migrate` | Copy values from the namespace's Kubernetes Secrets into Secret Manager |
| `upload-secrets` | Deprecated: upload secrets from an env file to a Kubernetes Secret |
| `decode-secret` | Deprecated: print decoded values of a Kubernetes Secret |
| `upload-static` | Upload static files to a GCS bucket |
| `create-bucket` | Create a private GCS bucket |
| `create-public-bucket` | Create a public GCS bucket |
| `create-volume` | Create a GCE persistent disk |
| `compose` | Wrapper for docker-compose |

## kubectl under certificate-based access

With Google Cloud certificate-based access (CBA), gcloud's tokens only work
alongside your device certificate, and kubectl can't present it.
`rdeploy kubectl-login` signs kubectl in through a separate OAuth client that
your organisation exempts from CBA instead. It asks only for
`openid email https://www.googleapis.com/auth/container.read-only`: enough to
identify you to the clusters, where Kubernetes RBAC decides what you can do,
and nothing else in Google Cloud.

The exemption is narrow and doesn't stand alone. Access to the clusters stays
layered:

- **Network isolation:** the control plane should have only a private
  endpoint, reachable from your private network through a bastion or similar
  access gateway, and limited to authorised networks. A token alone doesn't
  reach the cluster.
- **Least privilege:** the token can identify you and read GKE metadata, but
  can't call any other Google Cloud API or change clusters through the GKE API.
- **Device trust:** the OAuth client is fetched from Secret Manager with your
  gcloud login, which still needs your device certificate.
- **Short sessions:** your organisation sets how long a sign-in lasts (often
  12 hours), so a copied credentials file stops working soon after.
- **Kubernetes RBAC and audit logs:** what you can do inside a cluster, and
  the record of what you did, are unchanged.

It:

1. reads the OAuth client from Secret Manager with your gcloud login (or from
   a local file with `--client-json`),
2. opens your browser to sign in (OAuth loopback with PKCE),
3. saves the credentials to `~/.config/rdeploy/kubectl-credentials.json`,
   readable only by you,
4. finds the project's GKE clusters (`gcloud container clusters list`), adds
   any that are missing from your kubeconfig, and points their contexts at a
   kubectl user that uses those credentials.

### One-time setup

You need gcloud signed in with your work account and set up for your device
certificate, kubectl, and the GKE auth plugin
(`gcloud components install gke-gcloud-auth-plugin`). Then run this from any
project that has an `rdeploy.yaml`:

```bash
rdeploy kubectl-login
```

rdeploy takes the GCP project from that `rdeploy.yaml` and reads the OAuth
client from the Secret Manager secret `kubectl-oauth-client` in it. If your
`rdeploy.yaml` names several projects, you're elsewhere, or your organisation
uses another secret name, say so:

```bash
rdeploy kubectl-login --gcp-project my-project --secret my-secret
```

rdeploy saves the project and secret to `~/.config/rdeploy/kubectl-login.json`,
so later runs work from any directory. You can set `RDEPLOY_KUBECTL_PROJECT`
and `RDEPLOY_KUBECTL_SECRET` instead. Pass `--account you@example.com` if
gcloud's active account isn't the one to sign in with, and `--cluster NAME`
(repeatable) to configure only some clusters.

### When the session expires

Sessions last as long as your organisation allows, often 12 hours. When
kubectl fails with an authentication error such as `invalid_grant` or
`reauth related error`, sign in again:

```bash
rdeploy kubectl-login
```

If gcloud's own login has expired too, rdeploy signs gcloud in first: gcloud
asks for your password in the terminal, or opens the browser for
`gcloud auth login`.

To check whether the saved session is still valid (exits non-zero if not):

```bash
rdeploy kubectl-login --status
```

### Troubleshooting

- **`Unauthorized` right after signing in:** delete
  `~/.kube/gke_gcloud_auth_plugin_cache` and retry.
- **`access_not_configured` or "Access blocked" in the browser:** the OAuth
  client only allows the scopes above, so use `rdeploy kubectl-login` rather
  than `gcloud auth application-default login`, which always asks for more.
  If it still fails, your admin hasn't allowed the app for your account.
- **Back to the gcloud user:** `gcloud container clusters get-credentials`
  restores the default user on that cluster's context.

### For admins

The command expects a Desktop app OAuth client, exempted from CBA in your
access levels, limited to the scopes above, and stored as JSON (the file the
Cloud console downloads) in a Secret Manager secret your developers can read,
named `kubectl-oauth-client` in the project your `rdeploy.yaml` files name
unless you tell developers otherwise. Keep the session length short in the
app's session control, keep the control plane on a private endpoint behind
your access gateway, and leave CBA enforced for everything else.
rdeploy doesn't contain any organisation's client ID, project or cluster names.

## Secrets in Secret Manager

The `rehive-service` chart (1.4.0+) loads a service's secrets from Google
Secret Manager instead of a Kubernetes Secret. Each key under
`secretManager.keys` in the values file is one regional secret named
`<environment>--<service>--<KEY>`, which the pods read at startup through
Workload Identity:

```yaml
# etc/helm/staging/values.yaml
secretManager:
  enabled: true
  environment: staging
  keys: [DJANGO_SECRET, POSTGRES_PASSWORD]
```

`rdeploy secret` manages those secrets. Each command takes the rdeploy config
and reads everything else from the config's `helm_values_path`, the way the
chart does: `secretManager.environment`, `service` (default: `project_name`)
and `prefix`. The secrets' `project` and `location` come from
`secretManager.project` and `secretManager.location`, or else from
`cloud_provider.project` and `cloud_provider.region` in `rdeploy.yaml`. A
`zone` isn't used. The chart has its own defaults for these two, so if they
differ from your `cloud_provider`, set them in the values file.

```bash
rdeploy secret list staging              # names and newest version, never values
rdeploy secret set staging DJANGO_SECRET # value from a hidden prompt
rdeploy secret set staging DJANGO_SECRET --generate   # new random value
<command that prints the value> | rdeploy secret set staging SENTRY_DSN_KEY
rdeploy secret check staging             # every key has an enabled version
rdeploy secret restart staging           # pods read the new values
```

`rdeploy secret <action>` is short for invoke's `rdeploy secret.<action>`;
`rdeploy secret --help` lists the actions and `rdeploy secret set --help` shows
one's options.

`set` creates the secret if it's missing (labelled `env`, `service` and
`managed-by=rdeploy`) and adds a version. Values never go on the command line,
to the terminal or to disk: rdeploy passes them to gcloud on stdin. Pods read
values once, at startup, so run `restart` after `set`. `restart` restarts the
deployments labelled `app.kubernetes.io/instance=<project_name>` and waits
for each rollout.

`upgrade` runs the same check as `secret check` when the values file has
`secretManager.enabled: true`, and stops before helm if a key has no enabled
version. Otherwise new pods would wait in `ContainerCreating` until the atomic
upgrade times out. `--no-secret-check` skips it, for example if you can add
versions but not list them.

### `manage` and `shell`

Quote the whole management command once for your shell and quote arguments
with spaces inside it, for example `rdeploy manage staging "loaddata 'seed data.json'"`.
The command runs once. A nonzero exit code is passed back to the caller.
`manage` requests a terminal only when both stdin and stdout are terminals,
so it also works in CI and with redirected output. `shell` stays interactive.

`rdeploy manage` and `rdeploy shell` read the web Deployment's
`rehive.com/entrypoint` annotation, which the chart sets with Secret Manager
on. The management pod then gets the Deployment's service account, node
selector, tolerations, affinity, security contexts and secret volumes, and its command runs through that
loader (for example `/opt/rehive/bin/with-secrets python manage.py migrate`),
so it has the same secrets as the service. A plain `kubectl exec` skips the
loader: prefix the command with it yourself.

### Moving from Kubernetes Secrets

`rdeploy secret migrate` copies each key's value from the namespace's
Kubernetes Secrets into Secret Manager, then runs `secret check`. By default a
key comes from the field of the same name in the Secret named after the
release (`project_name`); `--map` points a key elsewhere:

```bash
rdeploy kubectl-login
rdeploy secret migrate staging --dry-run \
    --map POSTGRES_PASSWORD=postgres/postgres-password \
    --map RABBITMQ_PASSWORD=rabbitmq/rabbitmq-password
```

Drop `--dry-run` to copy. Values go from kubectl to gcloud in memory and are
never printed. Keys whose Secret or field doesn't exist are skipped. It stops
straight away if kubectl can't read the namespace, for example once the
`rdeploy kubectl-login` session has expired. It's safe to rerun: each run adds
a new version with the same value.

### Certificate-based access

Regional secrets are served from a regional endpoint, and under
certificate-based access from its mTLS form. rdeploy sets
`CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER` to
`https://secretmanager.<location>.rep.mtls.googleapis.com/` when
`GOOGLE_API_USE_CLIENT_CERTIFICATE=true` or gcloud's
`context_aware/use_client_certificate` is on, and to
`https://secretmanager.<location>.rep.googleapis.com/` otherwise. Without
this, gcloud fails with `ACCESS_TOKEN_TYPE_UNSUPPORTED` or "Project ID ...
does not match the expected format". An override already in your environment
wins.

## One-off tasks through Flux

A service that deploys through Flux has a folder in a config repo,
`my-org/gitops-staging` or `my-org/gitops-production`, named by `gitops_repo`
in its `rdeploy.yaml` config:

```
apps/<service>/values.yaml                the rehive-service chart's values (image.repository, image.tag)
apps/<service>/tasks/_template.yaml       a Job with TASK_NAME, TASK_IMAGE and `args: TASK_COMMAND`
apps/<service>/tasks/kustomization.yaml   lists the task files under resources:
apps/<service>/tasks/<name>.yaml          one file per task
```

`rdeploy task` runs a one-off command there, in a pod like the service's own
(same service account, env and Secret Manager secrets), and keeps a record of
it in the config repo:

```bash
rdeploy task staging -- python manage.py rebuild_search_index
rdeploy task production --slug fix-balances -- python manage.py fix_balances --since 2026-11-01
rdeploy task staging --dry-run -- python manage.py my_command   # only print the file
rdeploy task logs staging example-service-task-20261130-1405-rebuild-search-index
rdeploy task logs staging <name> --follow
```

Everything after `--` is the command, word for word as your shell split it.
`rdeploy task`:

1. clones the config's `gitops_repo` (branch `gitops_branch`, default `main`),
2. reads the image the service runs from `apps/<service>/values.yaml`
   (`image.repository:image.tag`),
3. fills in `_template.yaml`: the Job name
   `<service>-task-<yyyymmdd-HHMM>-<slug>` (UTC; `-2`, `-3`... if taken), the
   image, and the command as the container's `args`,
4. adds the file to `tasks/kustomization.yaml`,
5. shows the file and asks before going on (`--yes` skips the question),
6. on `staging` (or with `gitops_direct_push: true`) commits
   `task(<service>): <command>` and pushes it to the branch; otherwise pushes
   the branch `task/<name>` and opens a pull request with `gh`. The task runs
   once the pull request is merged.

The slug comes from the command (`python manage.py rebuild_search_index`
gives `rebuild-search-index`) unless you pass `--slug`. `--service` names
another folder than `project_name`. Commits use your own git config, signing
included. Set `RDEPLOY_GITOPS_REPO_URL` to clone from somewhere else than
`git@github.com:<gitops_repo>.git`; `{repo}` in it is replaced by
`gitops_repo`.

rdeploy refuses a template without the annotation
`kustomize.toolkit.fluxcd.io/ssa: IfNotPresent` or with
`ttlSecondsAfterFinished`: Flux creates the Job once and never updates or
re-creates it, so a task runs once.

`rdeploy task logs <config> <name>` reads the pod's output from Cloud
Logging (`--freshness`, default `7d`, says how far back to look; `--follow`
keeps polling). It matches the pod by the labels GKE copies from the Job,
`k8s-pod/job-name` or `k8s-pod/batch_kubernetes_io/job-name`. `manage` and
`shell` still work on these services but print a reminder to use
`rdeploy task`.

### Migrations or tasks

- Schema changes, and small data fixes that belong with them, go in Django
  migrations: they run with every deploy.
- Large backfills and other one-off commands are tasks.
- Every task command must be idempotent: running it twice has to be
  harmless: a task can be created twice, or stop halfway and need running
  again.

## Release tags for Flux

A config repo can deploy at release tags rather than on every merge: Flux's
GitRepository follows the newest semver tag in its range (for example
`ref: {semver: ">=1.0.0 <2.0.0"}`), so a merged pull request waits until
someone tags it. `rdeploy release` makes those tags:

```bash
rdeploy release production              # what's new since the last release, then the next tag
rdeploy release production --dry-run    # only show it
rdeploy release production --rollback  # tag the previous release's commit
rdeploy release production --rollback --to v1.20261201.0
rdeploy release production --allow-unreviewed "incident 42: hotfix, reviewed after merge"
rdeploy release production --no-wait    # don't wait for your newest merge (see below)
```

Release tags look like `v<major>.<YYYYMMDD>.<N>`, for example `v1.20261203.0`:
the date is one number because Flux's semver library refuses leading zeros
(`v2026.0105.0` would be ignored), and N counts that day's releases from 0, in
UTC. `release_tag_major` in the config sets the major (default 1). Other tags
in the repo are ignored, but `rdeploy release` warns about any that Flux would
rank above the new tag (`v9.9.9`, `99.0.0`): if the GitRepository's range
includes them, Flux follows them instead. Cap the range at the next major and
limit who can create tags, so a stray tag can't stall releases.

`rdeploy release <config>`:

1. clones the config's `gitops_repo` (branch `gitops_branch`, default `main`)
   with its tags,
2. lists the commits on the branch since the newest release tag (refusing
   when there are none), grouped by the service they change, one line each:
   the pull request that merged it and who approved it, then a link to
   GitHub's compare view,
3. refuses to go on if a commit reached the branch without a human approval
   (see below),
4. asks before going on (`--yes` skips the question),
5. tags the branch head with the next release tag, signed with your git
   signing setup (`git tag --sign`), and pushes it. The tag's message lists
   the pull requests. Flux deploys it at its next sync.

```
my-org/gitops-production (production)
Released now: v1.20261202.0
New on main since then:
  example-service
    #12 Release example-service 2222222 (image only: 2222222, merged by release-bot[bot])
  other-service
    #14 Raise other-service memory to 1Gi (approved by alice)
  Not deployed
    #15 CI: pin kustomize (approved by bob)
Compare: https://github.com/my-org/gitops-production/compare/v1.20261202.0...cfaff8f01986
Next tag: v1.20261203.0 on cfaff8f01986
```

### Merge, then release

Run from a service's repo straight after merging, `rdeploy release` waits for
that merge to reach the config repo before it tags: CI still has to build the
image and get the release pull request merged, and tagging before then
releases the previous image. It checks the newest commit on the service's
default branch (the GitHub repo of the directory's `origin` remote) against
the image tag in `apps/<service>/values.yaml` on the config repo's branch. It
is there once that tag starts with the commit or a newer one, as in
`<commit>` or `<commit>@sha256:<digest>`.

If it isn't there yet, rdeploy asks first and waits afterwards. It lists
what's on the config repo's branch now, plus the commit it's waiting for, and
asks once:

```
New on main since then:
  apps/other-service
    #39 Raise memory (approved by reviewer)
Next tag: v1.20261204.0, once the commit below arrives

Also in this release, once it arrives: example-service 1a2b3c4d5e6f (newest on main). Waiting for CI on 1a2b3c4d5e6f: Build

Release this and example-service 1a2b3c4d5e6f once it arrives? rdeploy waits, then pushes the next tag without asking again, unless something else lands on main meantime. (y/n)
```

Then it waits:

```
example-service 1a2b3c4d5e6f (newest on main) isn't in my-org/gitops-production yet. Waiting for it; nothing is tagged until it arrives, so Ctrl-C is safe.
  Waiting for CI on 1a2b3c4d5e6f: Build
  Waiting for release PR #21 to merge: https://github.com/my-org/gitops-production/pull/21
example-service 1a2b3c4d5e6f is in my-org/gitops-production.
```

and lists the release again. If the only new commits are image-only changes
to `apps/<service>/` (its release pull request), it pushes the tag without
asking again. If anything else landed in the meantime (another service's
release, a settings change, a release someone else pushed), it lists what
you didn't approve and asks again. Changes without a human approval still
stop it, before waiting and after. `--yes` never asks.

It stops without tagging when a CI run that the push started fails, when
the release pull request (branch `release/<service>`) has a failed check and
so needs a review, when nothing is running and no release pull request
turns up within three minutes, or after `--wait-timeout` minutes (default
60). Nothing is tagged until the end, so stopping it, or the laptop going to
sleep, loses nothing: run it again. On macOS it keeps the machine awake
while it waits, and it rings the terminal bell and shows a notification when
the release is pushed, needs you to confirm again, or stopped.

When your newest commit is already in the config repo, it lists the release
and asks before tagging, as without waiting.

`--no-wait` releases what's in the config repo now, and `--dry-run` only says
whether your newest commit is there yet. If the repo isn't on GitHub or the
image tag doesn't start with a commit, it doesn't wait and says why. Set
`release_source_repo` (`owner/name`) and `release_source_branch` in the
config when you run rdeploy from somewhere else. `--rollback` never waits.

It waits only for the service you run it from. Release pull requests still
open for other services (branches `release/<service>`) aren't in the tag, so
it lists them after the release, with where each one stands:

```
Not in this release, still on their way (they go out with the next one):
  other-service  release PR #31, checks running: https://github.com/my-org/gitops-production/pull/31
```

Wait for them and run it again, or let them go out with the next release.

After a merge, tag rules may require a status that is set on the config
repo's commit a little later (one that marks commits as being on the branch,
say). If GitHub refuses the tag for a missing status check, `rdeploy release`
retries the push for up to five minutes.

### Grouped by service

One tag releases everything merged since the last one, for every service in
the repo, so the list is grouped by service: a release of one service shows
plainly when another team's change goes out with it. A commit is listed under
each service whose directory it changes (`apps/<service>/` by default), and
under the top-level directory or file for anything else Flux may apply
(`clusters/`, or `apps/` itself for `apps/kustomization.yaml`). When a commit
is listed more than once, each line names its other groups:

```
  example-service
    #20 Chart 1.6.0 for all services (approved by alice; also other-service)
  other-service
    #20 Chart 1.6.0 for all services (approved by alice; also example-service)
```

A commit that
only changes files Flux never applies (CI, scripts, docs, Markdown) goes under
"Not deployed", last. The tag's message, `--dry-run` and `--rollback` use the
same grouping.

The layout is set in the config: `release_service_dirs` is a list of service
directory patterns, where `*` matches one directory
(default `[apps/*]`; `[clusters/*/apps/*]` names a service by its last
directory). `release_undeployed_paths` lists the files Flux never applies, as
patterns matched against the whole path, where `*` also matches `/`
(default `[.github/*, docs/*, scripts/*, '*.md', CODEOWNERS, LICENSE]`). Keep
that list to files no Flux Kustomization reads, because readers skip what's
listed under "Not deployed".

### Review happens on the pull requests

`rdeploy release` is the last look before Flux deploys, not a review. Before
tagging, it checks how each commit since the last release reached the branch.
A commit passes when it is the squash or merge commit of a pull request merged
into the branch, and a person (not a bot, not the author) approved the pull
request's last commit, with no later change request or dismissal. A commit
that only changes image references in YAML files also passes without an
approval, so an image release that a bot merges doesn't need a person. Anything
else stops the release:

```
  #15 Point ingress at a new host (NOT APPROVED, merged by release-bot[bot])
...
Not tagging: #15 reached main without a human approval and changes more than
image references. Review on GitHub, or release anyway with
--allow-unreviewed "<reason>"; the reason goes in the tag message.
```

It also stops when GitHub can't be reached, rather than tagging unchecked.
`--allow-unreviewed "<reason>"` releases anyway in both cases, and writes the
reason into the tag's message next to the list. `--dry-run` shows the same
view and says whether a release would stop. `--rollback` shows it too, as
what the rollback undoes, but never stops: it goes back to a commit that was
released before.

GitHub is read with `gh api graphql`, so `gh auth status` must show a login
that can read the config repo's pull requests. Rebase merges aren't recognized:
their commits aren't a pull request's merge commit, so they need an approval
of their own or `--allow-unreviewed`.

A commit is image-only when it only edits existing YAML files, every changed
line is a comment or a `key: value` line for an image key, and parsing the
files before and after shows only image values changed. Duplicate keys, or
edits two YAML parsers could read differently (such as `010` versus `8`), don't
count as image-only. The image keys are dotted paths matched against the end of
the changed key's path, with list positions left out. The default,
`[image, image.repository, image.registry, image.tag, image.digest]`, covers
Helm's `image.tag` and a container's `image:`. Set `release_image_keys` in the
config to change them, for example `[images.newTag, images.digest]` for
kustomize's `images:`. An image-only line shows the new values it sets, read
from the diff rather than the title, without the registry and with long ids
cut to 12 characters (`image only: 2222222`).

Set up signing to match the keys your GitRepository's `verify` Secret holds:
for SSH keys (`.sshpub`), `git config --global gpg.format ssh` and
`git config --global user.signingkey ~/.ssh/<key>.pub`. A tag signed with
another key or format doesn't verify, so Flux stays on the previous release
until the next correctly signed tag.

`--rollback` tags the newest earlier release whose commit is an ancestor of
the one released now (or `--to`'s, which must also be older), and lists the
pull requests it undoes. Flux
deploys the highest tag, so a new tag on an older commit rolls back without
moving or deleting any tag, and the tag list stays a record of what ran.
Rolling back twice goes further back. Configs that deploy every push
(`gitops_direct_push`, or the `staging` config) have no release tags.

## Configuration

rdeploy is configured via an `rdeploy.yaml` file in your project root. The file supports versioned schemas (v1, v2, v3).

### Version 3 (recommended)

```yaml
version: '3'
configs:
  staging:
    project_name: my-service
    namespace: staging
    kube_context: gke_my-project_us-central1_cluster-1
    docker_image: registry.example.com/my-project/my-service:latest
    cloud_provider:
      name: gcp
      project: my-project
      kube_cluster: cluster-1
      region: us-central1
      helm_registry: us-central1-docker.pkg.dev
    helm_values_path: ./etc/helm/staging/values.yaml
    helm_chart: helm-charts/rehive-service
    helm_chart_version: 0.2.0
    helm_version: 3.14.0
    use_system_helm: true

  production:
    project_name: my-service
    namespace: production
    kube_context: gke_my-project_us-central1_cluster-1
    docker_image: registry.example.com/my-project/my-service:latest
    cloud_provider:
      name: gcp
      project: my-project
      kube_cluster: cluster-1
      region: us-central1
      helm_registry: us-central1-docker.pkg.dev
    helm_values_path: ./etc/helm/production/values.yaml
    helm_chart: helm-charts/rehive-service
    helm_chart_version: 0.2.0
    helm_version: 3.14.0
    use_system_helm: true
```

### Version 2

```yaml
version: '2'
configs:
  staging:
    project_name: my-service
    namespace: staging
    docker_image: registry.example.com/my-project/my-service:latest
    cloud_provider:
      name: gcp
      project: my-project
      kube_cluster: cluster-1
      region: us-central1
      helm_registry: us-central1-docker.pkg.dev
    helm_values_path: ./etc/helm/staging/values.yaml
    helm_chart: rehive/rehive-service
    helm_chart_version: 0.1.38
    helm_version: 3.14.0
    use_system_helm: true
```

### Configuration Reference

| Field | Description |
|-------|-------------|
| `version` | Config schema version (`1`, `2`, or `3`) |
| `project_name` | Name of the Helm release and Kubernetes deployment |
| `namespace` | Kubernetes namespace |
| `kube_context` | (v3) Direct kubectl context name |
| `docker_image` | Docker image path |
| `cloud_provider.name` | Cloud provider (currently `gcp`) |
| `cloud_provider.project` | GCP project ID |
| `cloud_provider.kube_cluster` | Kubernetes cluster name |
| `cloud_provider.region` | GCP region |
| `cloud_provider.zone` | GCP zone (alternative to region) |
| `cloud_provider.helm_registry` | Artifact Registry host for Helm charts, e.g. `us-central1-docker.pkg.dev`. When set, the chart is downloaded with gcloud (see below) |
| `helm_values_path` | Path to Helm values file |
| `helm_chart` | Helm chart name; `REPOSITORY/CHART` when `helm_registry` is set |
| `helm_chart_version` | Helm chart version |
| `helm_version` | Helm binary version (for local installs) |
| `use_system_helm` | Use system Helm binary (default: `true`) |
| `gitops_repo` | GitHub repo (`owner/name`) of the Flux config repo the service deploys from, e.g. `my-org/gitops-staging`. Needed by `rdeploy task`. With it, `rdeploy secret` reads `secretManager.keys` from `apps/<service>/values.yaml` there instead of `helm_values_path` |
| `gitops_branch` | Branch Flux deploys from (default: `main`) |
| `gitops_direct_push` | `rdeploy task` pushes straight to `gitops_branch` instead of opening a pull request (default: `true` for the `staging` config, `false` otherwise) |
| `release_tag_major` | The major of `rdeploy release`'s tags, `v<major>.<YYYYMMDD>.<N>` (default `1`) |
| `release_image_keys` | YAML keys whose values are image references, as dotted paths: `rdeploy release` lets commits that only change these through without a human approval (default `[image, image.repository, image.registry, image.tag, image.digest]`) |
| `release_service_dirs` | Where each service's files are, as directory patterns: `rdeploy release` groups commits by the service they change (default `[apps/*]`) |
| `release_undeployed_paths` | Files Flux never applies, as path patterns: `rdeploy release` lists commits that only change these under "Not deployed" (default `[.github/*, docs/*, scripts/*, '*.md', CODEOWNERS, LICENSE]`) |

#### Charts in Artifact Registry

With `helm_registry` set, `install` and `upgrade` download the chart with
gcloud instead of logging Helm in to the registry: they resolve
`helm_chart_version` to a digest, download the chart, check it against the
digest, and pass Helm the local archive. This also works when the
organization requires certificate-based access, where Artifact Registry
rejects Helm's own login. You need read access to the repository
(`roles/artifactregistry.reader`).

If gcloud's login has expired, rdeploy asks before running `gcloud auth
login`. Without a terminal, such as in a script, it stops and tells you to
run it.

## Versioning

rdeploy uses semantic versioning for releases. The `git-release` command automates tagging:

```bash
# Patch release: 1.2.3 → 1.2.4
rdeploy git-release patch

# Minor release: 1.2.3 → 1.3.0
rdeploy git-release minor

# Major release: 1.2.3 → 2.0.0
rdeploy git-release major

# Pre-release: 1.2.3 → 1.2.4-rc.1
rdeploy git-release pre-patch

# Skip confirmation prompt
rdeploy git-release patch --force
```

## Development

```bash
# Clone and install in development mode
git clone https://github.com/rehive/rdeploy.git
cd rdeploy
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Run tests
pytest

# Run with coverage
coverage run -m pytest
coverage report
```

## Requirements

- Python 3.9+
- kubectl configured with cluster access (1.22 or later for `kubectl-login`)
- gcloud CLI configured and authenticated
- Helm 3.x

## Publishing to PyPI

```bash
rm -rf dist
python -m build
twine upload dist/*
```
