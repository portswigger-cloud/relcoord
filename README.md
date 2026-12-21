# relcoord version service

Small HTTP service for registering image versions and resolving the latest known version per image.

## TLS

By default relcoord listens for plain HTTP. Setting `tls_cert_path` and
`tls_key_path` to PEM files holding the certificate (chain) and private key
makes it listen for HTTPS instead, which lets clients use HTTP/2. Either both
are set or neither is; setting only one is a startup error.

```toml
tls_cert_path = "/etc/relcoord/tls.crt"
tls_key_path = "/etc/relcoord/tls.key"
```

Prefer this over HTTP/1.1 where you can: HTTP/1.1 request framing is open to
desync attacks, which HTTP/2 avoids. See <https://http1mustdie.com>.

## Authentication and roles

`/v1/image-versions`, `/v1/change` and `/v1/diffcomment` need a bearer token that
validates against a configured `[[role]]`: its issuer's signing keys, its
`audience`, and every claim its `claims` table names. The first role that
matches is the caller's. `/healthz` and `/v1/images/latest` are not
authenticated.

### Restricting a role to endpoints

A role says which of the authenticated endpoints it may call with
`allowed-endpoints`, naming any of `image-versions`, `change` and `diffcomment`:

```toml
[[role]]
name = "system-pr"
audience = "relcoord.fe-prod.portswigger.io"
issuer = "https://token.actions.githubusercontent.com"
claims = { repository = "example/system", sub = "repo:example/system:pull_request" }
allow-system = true
allowed-endpoints = ["diffcomment"]
```

A request to any other endpoint is refused with `endpoint_not_allowed` (403)
before its body is read. A role for pull request workflows needs only
`diffcomment`: with it, `allow-system` lets the role ask for a system-mode diff
and nothing more, because a diff pushes nothing.

A role without `allowed-endpoints` may call every authenticated endpoint, as
every role could before the key existed. That is kept so the key can be rolled
out role by role, and relcoord logs a deprecation warning for each such role at
startup: set it on every role. An endpoint name relcoord does not know, a name
listed twice and an empty list are startup errors, so a typo cannot quietly
change what a role may do.

### What a change may deploy

`/v1/change` pushes to the manifests repositories, so whatever the role, it
deploys only merged config:

- A token that carries a `ref` claim, as every GitHub Actions token does, must
  have been issued for `refs/heads/main`. One issued for a pull request, another
  branch or a tag is refused with `ref_not_allowed` (403). A token without the
  claim, such as a Kubernetes service account's, is left to its role. A role's
  `claims` should still pin `ref`, so that a token for another ref does not
  match it at all.
- The commit must be the tip of the config repository's default branch or one
  of its ancestors. relcoord resolves it in its clone and walks the default
  branch's history for it, before anything is checked out or generated. Any
  other commit is refused with `commit_not_on_default_branch` (403, or an
  `error` event carrying it when the response is streamed).

`/v1/diffcomment` checks neither: a diff exists to preview commits that have not
merged yet, and it pushes nothing. What a diff may run is covered under
"Plugins".

## Manifest diff comments

`POST /v1/diffcomment` reports what a config commit *would* do to the manifests
repositories, and comments the result on a pull request. It does the same work as
`POST /v1/change` — checks out the config commit, clones each configured output
repository, runs `manifest-builder`, and lets it create its manifest commit — but
stops there: nothing is pushed. The diff between the commit each manifests
checkout was cloned at and the commit `manifest-builder` created is what the
comment describes, so it is exactly the change a `/v1/change` for the same commit
would push.

```bash
curl -H 'content-type: application/json' \
  -d '{"config_repo": "https://github.com/example/system",
       "commit": "deadbeef", "pull_request": 42, "system": true}' \
  http://localhost:8080/v1/diffcomment
```

The request takes `config_repo`, `commit`, and the same optional `config_path`
and `system` fields as `/v1/change`; `image_repo` and `tag` are rejected, because
a diff reports what a config commit generates rather than registering a version.
`pull_request` is optional: with it, relcoord posts the comment to that pull
request of `config_repo`, which then has to be an `https://github.com` URL;
without it, the response carries the comment body it would have posted and
nothing is sent to GitHub.

A pull request that gets several commits should not collect a diff comment per
push, so the comment body carries a hidden `<!-- relcoord:manifest-diff -->` line
and relcoord edits the comment carrying that line instead of adding another.
`updated` in the response says which happened;
comments from anyone else, and relcoord comments posted before this marker existed,
are left alone.

The token that posts the comment is an idcat-issued installation token for
`config_repo`, taken from the same per-repository cache the clones use, so the
GitHub app configured under `[idcat]` needs permission to write pull request
comments on the repositories that call this endpoint.

Every output the commit asks for is generated, because which of *those* it
affects is not something the commit says: it is what generating shows. Which
outputs it asks for is a separate question, answered under "Selecting outputs"
below. The comment then covers the manifests repositories that changed, and
leaves the ones the commit generates nothing for out of it, so a change to a
section only one cluster is built from reads as that cluster's diff rather than
as a wall of unchanged clusters. A comment left with a single repository renders without a heading, and
one covering several heads each repository's diff with its URL; a change no
output is affected by comments that the generated output is unchanged.

`outputs` and `diffs` in the response still report every output that was
generated and every repository that was diffed, unaffected ones included, which
is where a reader who wants to see that a cluster was considered and left alone
finds it.

The `200` response body reports the diff and the comment:

```json
{
  "message": "1 manifests repository would change, commented",
  "config_repo": "https://github.com/example/system",
  "commit": "deadbeef",
  "pull_request": 42,
  "generated": 37,
  "outputs": [
    {"name": "example-dev", "repository": "https://github.com/example/manifests",
     "directory": "example-dev", "generated": 37}
  ],
  "diffs": [
    {"repository": "https://github.com/example/manifests",
     "stat": " example-dev/api.yaml | 2 +-\n", "summary": "", "diff": "diff --git ..."}
  ],
  "validations": [
    {"output": "example-dev", "checks": ["structural"], "error": null,
     "passed": true, "digest": "sha256:…", "cached": false,
     "verdicts": [{"passed": true, "tool": "structural", "tool_version": "1",
                   "ruleset_digest": "sha256:…", "findings": []}]}
  ],
  "comment": {"posted": true, "updated": false,
              "url": "https://github.com/...", "body": "..."}
}
```

Every generated manifest carries a manifest-id annotation that changes whenever
the manifest does, and a change to a shared label or annotation rewrites every
manifest that has it, so the comment leaves the ids out of the diff it shows and
summarizes those repeated metadata-only changes instead of showing them. `diffs[].diff` is always the unabridged diff, which is where the comment
points a reader who needs the part it left out.

`Accept: text/event-stream` works here too, with the same event shapes as
`/v1/change` and phases `source-checkout`, `deploy-config`,
`default-branch-plugins`, `system-checkout`,
`manifests-checkout`, `generate`, `generated`, `validate`, `running`,
`validated`, `validation-failed`, `validation-error`, `no-validation`,
`raw-iam-kms-refused`, `diff`, `no-changes`, `comment`, `commented` and
`no-comment`.

## Selecting outputs

A config repository that declares targets is generated into the outputs whose
targets it declares, and no others. relcoord matches a target name against each
output's `target`, or its name where it sets none, so a repository deploying to
one cluster of several declares that one target and stays unaffected by outputs
added here later.

A declared target matching no configured output fails the change, naming the
target. "Not for any of these clusters" is not a thing a repository can mean by
a target: read that way, a mistyped name would deploy nothing and report
nothing.

Two kinds of config are generated into every output instead. A directory that
declares config blocks directly has no targets to select with, and a system-mode
request comes from the repository where the outputs are declared in the first
place, so an unknown target there is a misconfiguration and stays
manifest-builder's to report.

Rollout stages are configured against every output, so a change that generates
into some of them keeps the configured ordering and finds the other stages with
nothing to do.

### Selecting outputs by section

A config repository can leave the outputs to the system repository instead, by
naming the section it holds in the request. `/v1/change` and `/v1/diffcomment`
take an optional `section`:

```bash
curl -H 'content-type: application/json' \
  -d '{"config_repo": "https://github.com/example/frontend",
       "commit": "deadbeef", "section": "frontend"}' \
  http://localhost:8080/v1/change
```

Relcoord reads the top-level `config.toml` of the `system-repository` (the same
shallow clone of `main` that supplies the plugins, `version = 2`) and generates
into the output of every `[[target]]` whose `sections` include the one named. A
cluster added to the system repository that builds the section is then deployed
to without the repository being touched. Targets match outputs the way declared
targets do: by the output's `target`, or its name where it sets none.

```toml
[[target]]
name = "fe-dev"
sections = ["frontend"]

[[target]]
name = "fe-prod"
sections = ["frontend"]
```

The config directory of such a repository declares config blocks directly, since
the section is what picks the targets, and each output is generated with the
`vars` of its system repository `[[target]]`, overridden by the output's own
configured `vars`. These are refused: a `section` no target builds, a target of
the section that no output is configured for, a repository that also declares
targets of its own, a `section` without a `system-repository`, and a `section`
combined with `system`. The role's output restriction still applies.

### Restricting a role to an output

What a config repository declares says where it *wants* to deploy. A `[[role]]`
says where it *may*, which is not the same question: without one, any
authenticated repository can reach any cluster by declaring a target named after
it.

```toml
[[role]]
name = "grafana-resources"
audience = "relcoord.observability-prod.portswigger.io"
issuer = "https://token.actions.githubusercontent.com"
claims = { repository = "example/grafana-resources", ref = "refs/heads/main" }
output = "observability-prod"
```

`output` names one and `outputs` a list of several. The outputs a role names are
both the ceiling and the default: a change from this role deploys
`observability-prod` without asking, and cannot reach another cluster whatever
its config declares. A role naming none is unrestricted, which is what every
role was before this existed.

A request may narrow within what its role permits, with an `output` or `outputs`
field of its own, for a repository that deploys to several clusters and wants one
of them this time:

```bash
curl -H 'content-type: application/json' \
  -d '{"config_repo": "https://github.com/example/grafana-resources",
       "commit": "deadbeef", "output": "observability-prod"}' \
  http://localhost:8080/v1/change
```

Selecting an output the role does not name is refused with `output_not_allowed`
(403), and so is selecting one at all from a role that names none: the set it
would be choosing from was never configured, so naming one is asking for
something the role does not have rather than for less than it has.

The restriction applies before a config's own targets are read, so the two
compose in the order they are written: the role decides which outputs exist for
this caller, and the config's targets select among those. A config declaring a
target for an output its role withholds is therefore refused rather than
quietly generated for the rest — the config is right and the caller is not
allowed to deploy it, and the message says that rather than sending whoever
reads it looking for a typo.

`/v1/diffcomment` is restricted the same way, because a diff that previews
outputs the change cannot reach previews the wrong change.

A role naming an output this deployment does not configure is a startup error,
as is naming outputs with `manifests-repository` rather than `[[output]]`
entries. A typo there would otherwise narrow a pipeline to nothing rather than
fail at the request.

### Generating into a namespace of the role's choosing

A config repository generates into the namespace named after it: a change from
`example/grafana-resources` is generated as namespace `grafana-resources`, and
only that namespace's directory of each output is committed and deployed. A role
can name another one, for a repository whose namespace is not its name:

```toml
[[role]]
name = "auth-org-hub"
audience = "relcoord.fe-prod.portswigger.io"
issuer = "https://token.actions.githubusercontent.com"
claims = { repository = "example/auth-org-hub", ref = "refs/heads/main" }
outputs = ["fe-dev", "fe-prod"]
namespace = "auth"
```

A change from this role is generated as namespace `auth`, and config entries
that leave out their `namespace` get that one. The namespace belongs to the
repository the role names: generating it replaces what is in its directory, so
two repositories given the same namespace overwrite each other. System mode
generates every namespace and ignores it.

The names `system` and `owners` are refused when the configuration loads:
manifest-builder keeps owner files in `owners/`, and generating a namespace
named `system` would replace the system repository's own.

A config that writes into any namespace other than the one it is generated as is
refused with `invalid_deploy_config` (400), naming the files and both
namespaces, rather than generating them and deploying nothing.
`/v1/diffcomment` is refused the same way.

## Manifest validation

With a `[validator]` section, every generated tree is validated by
[manifest-validator](https://github.com/portswigger-cloud/manifest-validator)
before it goes anywhere. `/v1/diffcomment` reports the verdict in its comment
and gates nothing, so a reviewer sees on the pull request what the merge would
be refused for.

Validation on `/v1/change` is disabled for now: the verdict gated nothing worth
the latency and the extra way for a change to fail, so those call sites are
commented out in `ChangeProcessor.process` and `make_change_processor`. What
follows describes them as they will behave once they are restored.

```toml
[validator]
url = "http://manifest-validator.platform.svc:8080"
# How long a scan may take. A cold kics run over a large tree is the slow case.
timeout-seconds = 900

[[output]]
name = "example-dev"
repository = "https://github.com/example/manifests"
directory = "example-dev"
checks = ["structural", "image-policy", "kics"]

[[output]]
name = "example-prod"
repository = "https://github.com/example/manifests"
directory = "example-prod"
checks = ["structural", "image-policy", "kics"]
```

One output is one tree is one validation, so promoting to `example-dev` scans
what dev will run and promoting to `example-prod` scans what prod will run. The
same checks belong on both: a rule dev is not held to is a rule that fails for
the first time on the way to prod, where it is most expensive to act on, and
scanning dev first is what makes it an early warning instead. `checks` is per
output because the two trees are separate scans, not because their policies
should differ.

An output that names no `checks` is validated with manifest-validator's default
checks, which is every check it configures without `default = false`. Naming
none is the usual case: that service owns which checks exist and which are
defaults, so leaving `checks` out keeps the selection in one place.

`checks` are names and nothing else. Which tools run, their versions, the
rulesets and the pass/fail decision are manifest-validator's configuration,
because relcoord's own config is generated by the pipeline being validated: a
threshold moved here would need a `system` pull request, a regeneration, an Argo
sync and a pod restart to change.

What gets validated is the output's directory as it now stands, not the files the
commit happened to touch — the checks are about the manifests that will be
deployed. An output a commit leaves alone is therefore validated too, which costs
a request and no scan, because the validator keys its cache on the content digest
of exactly that tree.

A tree that fails, and a validator that cannot be reached, are one condition for
`/v1/change` when it validates: it pushes on a green verdict and on nothing
else, so both fail the request with `manifest_validation_failed` (422) and leave
the manifests repository untouched. Because a rollout pushes its stages in
order, a dev output that fails also stops prod — the stages after it are never
generated. A diff reports either as part of its comment and still returns the
diff it came for: an endpoint that loses the diff because a scanner was down is
worse than one that says the scan did not run.

Without a `[validator]` section nothing is validated and nothing is gated, which
is what a deployment that has not adopted manifest-validator gets. Naming
`checks` on an output with no validator configured is a startup error rather than
a line in the log.

A finding is either accepted by manifest-validator, with the reason it was, or
it fails the verdict; the comment counts the first and tables the second.
Whether a finding is tolerable is that service's business, not relcoord's —
relcoord reads `passed` and never recomputes it.

`validations` in the `/v1/diffcomment` response carries every output's verdict:
its `checks`, the content `digest` that was scanned, whether the verdict was
`cached`, and each check's findings with the `tool_version` and `ruleset_digest`
that produced them. A finding whose `accepted` is set did not fail the verdict,
and says why.

## Raw AWS and Crossplane resources

Only the system repository may generate Crossplane AWS resources or Crossplane's
own definitions directly: anything, of any kind and version, in `aws.m.upbound.io`,
`aws.upbound.io`, `sql.m.crossplane.io` or `sql.crossplane.io` or a group under one
of them, or in exactly
`apiextensions.crossplane.io`, `pkg.crossplane.io` or `ops.crossplane.io`.

| Group | What lives there |
| --- | --- |
| `aws.m.upbound.io` and every group under it | Crossplane v2's namespaced AWS resources, one group per service (`iam.aws.m.upbound.io`, `kms.aws.m.upbound.io`, `s3.aws.m.upbound.io`, ...), and the provider's `ProviderConfig` |
| `aws.upbound.io` and every group under it | The same for Crossplane v1, cluster-scoped |
| `sql.m.crossplane.io` and every group under it | provider-sql's namespaced resources, one group per database engine (`postgresql.sql.m.crossplane.io`, ...): roles, grants, databases and the `ProviderConfig` that logs in as the database's admin |
| `sql.crossplane.io` and every group under it | The same, cluster-scoped |
| `apiextensions.crossplane.io` | `CompositeResourceDefinition`, `Composition`, `EnvironmentConfig` |
| `pkg.crossplane.io` | `Provider`, `Function`, `Configuration` and their runtime configuration |
| `ops.crossplane.io` | Crossplane v2 `Operation`s, which run functions against other resources |

An IAM role or KMS key is an identity or a key; a bucket, queue or repository
policy grants access as IAM does; a `ProviderConfig` says which AWS identity
Crossplane acts as; a provider-sql `Role` or `Grant` acts in a database as its
admin, whose login a `PostgresDatabase` keeps in its own namespace; and a
Composition, Function or EnvironmentConfig decides
what a composite becomes. Every other repository asks for what it needs through
a composite resource, such as a `KMSPermission`, whose Composition (system's)
decides which raw resources it becomes. Composite resources in other groups
(`portswigger.io`, ...) and resources of other providers are not affected.

The exemption is a system-mode request to generate the configured
`system-repository`, from a verified token issued to that same repository: the
`repository` claim of a GitHub Actions token and the request's `config_repo`
both compared with that URL's owner and name. System mode alone is a property
of the role and does not say which repository holds it; the token alone does
not say what is being generated, since `config_repo` is whatever the caller
sent, so the system repository's own token asking for another repository to be
generated as system is refused. A request without a verified token, as with
authentication disabled, is exempt from nothing.

What is checked is what the generation publishes and nothing else: for a
repository generating into its own namespace, that namespace's directory as
manifest-builder leaves it, every document of every file and every item of a
`List`. Resources already deployed by another owner never stop a change, and a
change that removes its own raw resources is deployed like any other. A file
that cannot be read as YAML is refused rather than passed.

`/v1/change` checks each output as it is generated, before anything generated
for that output is pushed, and fails with `raw_iam_kms_not_allowed` (422) naming
each resource and its file. In a rollout the refused output and every stage after
it are not pushed, but stages before it may already have been: a change that is
refused only on a production output can leave its development outputs deployed,
as any other stage failure does. `/v1/diffcomment` puts the same list at the top of its comment, posts it,
and then fails the same way, so the check that asked for the diff fails as the
merge would. A comment GitHub refuses does not change that answer: the request
still fails with the refusal, and says the comment could not be posted. Both stream a `raw-iam-kms-refused` progress event per output. This
is the one thing a diff gates, and it does so whether or not a `[validator]` is
configured: it is relcoord's rule, not manifest-validator's, because only
relcoord knows which repository a manifest came from.

This is a check on GitOps sources, not Kubernetes admission. It does not see
what a cluster admin applies directly, nor the resources a Composition composes
from a composite resource, which is how a `KMSPermission` becomes IAM and KMS
resources by design. Config repositories can also load manifest-builder plugins
from their own `plugins/` directory, which run inside relcoord. relcoord runs
only merged plugins (see "Plugins"), but a repository's merged plugins can still
do anything relcoord can, so this keeps honest mistakes out rather than
containing a repository's own code.


## Plugins

manifest-builder plugins are Python modules that it imports into relcoord's own
process, where they run with relcoord's credentials. A generation loads the
config directory's own `plugins/` (in system mode, the system repository's
root `plugins/`) and, for a repository that is not generated as system, the
`plugins/` of `system-repository`'s `main` as well.

A change runs only merged plugins, because it checks out only default-branch
commits (see "What a change may deploy"). A diff renders a commit that has not
merged, so it does not run that commit's plugins. Before generating, relcoord
replaces the config directory's `plugins/` in its checkout with the default
branch's (or removes it, where the default branch has none), and commits that
locally so the checkout stays clean for manifest-builder. Everything else the
commit changes is generated as it stands. `system-repository`'s plugins always
come from its `main`, for diffs and changes alike.

The trade-off is that a pull request that changes plugins does not see their
effect in its diff comment. The comment says so in a note above the diff,
naming the plugins directory and the default-branch commit the plugins came
from, and a streamed diff reports a `default-branch-plugins` progress event.
Review a plugin change on its own merits: what it does to the manifests is
first generated when it merges.


## Progress streaming

`POST /v1/change` normally answers with a single `202` JSON body once the change
has been processed. A client that wants to display the steps as they happen can
send `Accept: text/event-stream` instead, and gets the same outcome delivered as
server-sent events:

```bash
curl -N -H 'accept: text/event-stream' -H 'content-type: application/json' \
  -d '{"config_repo": "https://github.com/example/config", "commit": "deadbeef"}' \
  http://localhost:8080/v1/change
```

The stream carries four kinds of event:

- `accepted` — sent immediately, with a `message`, `config_repo`, and `commit`, so the client can render something before any git
  work starts.
- `progress` — one per step, with a stable `phase` (`source-checkout`,
  `deploy-config`, `system-checkout`, `rollout-stage`, `manifests-checkout`,
  `generate`, `generated`, `changed-objects`, `raw-iam-kms-refused`,
  `no-changes`, `push`,
  `rebased`, `pushed`, `deployment-detection`, `rollout-stage-verified`, and
  with `generate-while-waiting` also `predicted-outputs` and `generate-ahead`),
  a human readable `message`, and a `detail` object with specifics of the step.
  The validation phases (`validate`, `running`, `validated`, `validation-failed`,
  `validation-error`, `no-validation`) come back with validation on a change.
- `complete` — the same body the non-streaming response would have returned,
  whose `message` says where the change was deployed.
- `error` — a change that failed, carrying the `status`, `error` and `message`
  that the non-streaming response would have used.

Every event carries a `message` written to be read on its own, so a client can
print the stream as it arrives without knowing any payload shape. What a message
leaves out is in `detail`: the temporary workspace, the full commit hashes,
every changed object where the message named the first few. A step
whose only interest is to whoever debugs relcoord — the temporary directory it
works in, the manifests commit named by the push lines either side of it — is
logged rather than streamed, which is why there is no `workspace` or `commit`
phase.

Comment lines (`: keep-alive`) are sent while a step is slow, so intermediate
proxies do not treat the connection as dead.

Because the HTTP status is committed before any manifest work begins, a streamed
response is always `202` and processing failures arrive as a terminal `error`
event. Everything that can be rejected up front — validation, authentication,
the `system` role check, and image version registration — still fails with a
regular status code and JSON body, whatever the client accepts. So do the
role's endpoint restriction and the token's `ref`, both checked before any work
starts.

Disconnecting does not cancel a change in progress; the server finishes the work
and logs the outcome.

## Concurrency

Manifests repositories are independent of one another, so a change and a diff
work on several of them at once: each is cloned, generated into and then
pushed or diffed on a thread of its own. `max-concurrency` (default 4) caps how
many run together. Outputs that share a manifests repository generate one
after another by default, because each commits on top of the one before it in
the same checkout; `max-output-concurrency` generates them side by side instead,
as "Generating a repository's outputs at once" below describes.

```toml
max-concurrency = 4
```

A change generates every repository of a rollout stage before it pushes any of
them, and then pushes them in configured order. A generation that fails anywhere
in the stage therefore pushes nothing, where before it would have left the
repositories ahead of it pushed. When several fail, the error reported is that
of the first in configured order, not of whichever failed first. With
`generate-while-waiting`, a stage is pushed in up to two parts instead, each
generated whole first; see "Generating while a stage waits" below.

Changes from different config repositories can push to one manifests repository
at the same time: nothing queues them across repositories, and each change
clones the manifests repository once, when it starts. A stage whose push finds
the branch moved since then fetches it, rebases its commits onto it, reports
`rebased`, and pushes again, up to three times. Each config repository
generates into directories of its own, so the rebase has nothing to merge, and
a stage that does conflict fails without pushing. A push the remote refuses
while the branch has not moved fails the change with the remote's reason,
since rebasing cannot help it.

A diff sends each output's tree to the validator as soon as that output is
generated, on a pool of up to `max-concurrency` requests, and goes on to the
next output while the verdict is pending.

Progress events from different repositories interleave on the stream in the
order the work happens. Every event of a repository's work names its
`repository` or `output` in `detail`, and the response lists outputs and diffs
in configured order.

manifest-builder renders the helm charts of a single generation on a pool of
its own, so the number of helm processes a request can run is a multiple of
`max-concurrency`.

### Generating a repository's outputs at once

Every system target writes to the one manifests repository, so a system diff or
rollout stage generates its targets one after another, each using about one
core. `max-output-concurrency` generates up to that many of a repository's
outputs at once:

```toml
max-output-concurrency = 3   # default 1: one after another, as before
```

With it above 1, each output of a batch (a stage's outputs of one repository, or
a diff's) is generated by a worker process of its own, into a scratch repository
of its own. The scratch repository borrows the change's clone's objects (git
alternates) and checks out only the root files and the output's directory (a
cone-mode sparse checkout), at the commit the clone stands at when the batch
starts, so every output of the batch generates from the same base. Once the
whole batch has generated, what each output committed is committed onto the
clone in configured order, with that output's commit message and author. The
history, the trees and the diff come out as generating one after another makes
them, the namespace owner files and pruning included, because manifest-builder
reads and commits only inside the output's directory, and owner files live
there too. Pushing, rebasing, rollout stages, generating while a stage waits and
validation are unchanged: they happen between batches, never during one.

Processes rather than threads, because the per-output work is Python that holds
the GIL, and because manifest-builder keeps per-process state (the plugin modules
it imports afresh each run and the resource scopes they declare) that a second
generation in the same process could race on. Workers are forked from a
forkserver that has relcoord's modules loaded, which keeps starting one cheap,
and each lives for the one output it generates, so its memory is handed back as
soon as that output is done. The
helm chart cache is shared, which is safe across processes: a chart is unpacked
into a staging directory and renamed into place.

A batch is generated one after another, as before, when:

- two of its outputs write overlapping directories: the same directory, one
  inside the other, or the repository root;
- an output's directory, or one on the way to it, is a symlink or a file in the
  clone rather than a directory, or the output's directory holds a symlink (an
  owner file linked from elsewhere, say), which a scratch repository checking
  out that directory alone could not follow;
- it has a single output.

The first two are logged ("generating the outputs of ... one after another").

A failure stops further outputs of the batch from starting, lets the ones
generating finish, since a generation cannot be interrupted part way, and then
fails the change or diff with the first failure in configured order, which is
the one generating one after another would have reported. Nothing of a failed
batch is committed or pushed. A worker that dies, for example killed for running
out of memory, fails its output the same way rather than taking relcoord with
it. It is noticed as it happens, and what it was running, helm included, is
killed with it: a worker leads a process group of its own, which everything it
starts joins.

A generation waiting for a slot gives up as soon as it is no longer wanted:
when another output of its batch has failed, or, generating ahead of a rollout
stage, when the stage it was generating during has been verified or has failed.
Other requests holding every slot therefore never hold up a rollout's result.

The limit is relcoord's as a whole, shared by every change and diff and every
repository being generated, so the CPU and memory relcoord needs grow with it,
not with the traffic. Every generation takes a slot while it runs, including the
ones a batch generates one after another in relcoord's own process once the
setting is above 1. Plan for roughly one core and one generation's peak memory
per slot, on top of what relcoord needs anyway. A worker renders its output's
helm charts on manifest-builder's own pool, as relcoord's process does.
[docs/output-concurrency.md](docs/output-concurrency.md) has the measurements,
what the gain is worth against the cores it reserves, and how to enable it on a
deployment.

Progress events and traces stay per output: a `generate manifests <output>`
span still covers each output, now overlapping the others', and includes
creating the output's scratch repository.

## Versions

`--version` reports the running release and the manifest-builder it generates
manifests with, and the same line is logged at startup:

```bash
relcoord --version
```

```
relcoord 0.1.0-38225f79 (manifest-builder 0.7.4)
```

In a container image that is the tag the image was published under: the nearest
reachable `vX.Y.Z` git tag and a hash of the build context, which together name
one build rather than only the release it came from. The publish workflow passes
it to the build, which writes it to `/usr/share/relcoord/image-tag` — the final
image has no shell to write it with, and nothing mounts over `/usr/share`, unlike
`/etc/relcoord`, where a mounted CA certificate would hide it.

Outside a container image there is no tag, and the version is the one the package
was built with. That comes from the same nearest reachable git tag, via
`hatch-vcs`, so a checkout reports something like `0.1.1.dev103+g3269f1e`. The
container build has no `.git` to read — copying it in would rebuild the layers
above it on every commit — so the workflow passes the version in as well.

## Development

Run the test suite:

```bash
uv run pytest
```

Start the service locally:

```bash
uv run relcoord
```

By default the service uses in-memory storage. You can also select it explicitly:

```toml
[persistence]
backend = "in-memory"
```

See `relcoord.toml.example` for a remote SurrealDB backend configured with
idmouse-issued database tokens:

```toml
[persistence]
backend = "surrealdb"
uri = "ws://localhost:8000/"
namespace = "default"
database = "relcoord"

[persistence.idmouse]
url = "http://localhost:9000/token"
token-path = "/tmp/idmouse-bearer-token"
```

The service can also store image versions in DynamoDB:

```toml
[persistence]
backend = "dynamodb"
table-name = "relcoord-image-versions"
region-name = "eu-west-2"
```

The DynamoDB table must already exist with string partition key `pk` and string
sort key `sk`. AWS credentials are resolved using the standard boto3 provider
chain. For local development against DynamoDB Local, set `endpoint-url`.

Non-system config repositories can share manifest-builder plugins from a
separate system repository:

```toml
system-repository = "https://github.com/example/system"
```

Relcoord shallow-clones its latest `main` commit for each non-system change or
diff and loads the `plugins` directory. The repository and resolved commit are
recorded in the generated manifest commit. System changes do not clone it;
their plugins continue to come from the `config_repo` checkout itself.

Manifest generation outputs are configured with `[[output]]` entries. Each
output names a manifests repository, an optional directory inside that
repository, and optional variables passed to `manifest-builder`. When
`directory` is omitted, manifests are written at the repository root:

```toml
[[output]]
name = "example-dev"
repository = "https://github.com/example/manifests"
directory = "example-dev"

[output.vars]
cluster_name = "example-dev"
account_id = 111122223333
issuer = "https://oidc.eks.eu-west-1.amazonaws.com/id/EXAMPLEDEVCLUSTERID"
```

`manifest-builder` config directories come in two layouts, told apart by the
`version` field of the top-level `config.toml` (or `manifest-builder.toml`) of
the commit being processed. A directory that declares config blocks directly
(`version = 1`, or no `version` at all) is rendered with the `vars` of the
output. A directory that declares `[[target]]` entries (`version = 2`) instead
picks one target by name, and relcoord passes the output's `target`:

```toml
[[output]]
name = "example-dev"
repository = "https://github.com/example/manifests"
directory = "example-dev"
target = "dev"
```

`target` defaults to the name of the output, so it only needs setting when the
targets in the config repositories are named differently. Which of the two
applies is a property of each config commit rather than of the output, so an
output serving both kinds of repository keeps its `vars` and its `target`
configured side by side.

## Deployment detection

With `detect-deployment = true`, a change does not end at the manifests push:
relcoord goes on to watch the cluster the manifests are deployed to until the
change has actually materialised there, and logs it when it has.

What it waits for comes from `manifest-builder`, which reports the Kubernetes
objects each commit touched — kind, namespace where the object has one, and
name — and stamps every manifest it wrote with a `noa.re/manifest-id`
annotation, a hash of that object's content. relcoord reports the objects in the
`changed-objects` progress event and in the `outputs` of the change response,
and then waits for each created or modified object to carry its manifest-id and
each removed object to be gone. Objects are waited for with a list narrowed to the object's name
followed by a watch, so a rollout is observed as it happens rather than polled
for.

Carrying the manifest-id says the write landed, not that it took effect, so for the
kinds that roll a write out to pods the wait goes further. A Deployment has to
have had its new generation observed, its new ReplicaSet scaled up, the old ones
drained and the new pods become available; a StatefulSet has to have had its new
generation observed, every replica become ready and the replicas its update
strategy covers updated to the new revision. These are the checks `kubectl
rollout status` makes, and like it relcoord treats a partitioned StatefulSet
rollout as complete once the ordinals above the partition are updated, since the
ordinals below it are held back on purpose. A StatefulSet updated `OnDelete` has
nothing rolling the change out — its pods are replaced whenever someone deletes
them — so there the write landing is as far as detection waits. A Deployment the
cluster has given up on, one that is paused or one whose rollout exceeded its
progress deadline, fails the wait immediately rather than waiting out the
timeout.

To know where to list and watch an object of a given kind, relcoord first asks
the cluster which resources it serves. It uses aggregated discovery
(`apidiscovery.k8s.io/v2`, GA since Kubernetes 1.30), which describes the whole
catalogue in one request to `/api` and one to `/apis`. An API server that does
not offer it answers those requests with the older documents, and relcoord then
reads them one group-version at a time as before, which from a cluster in another
region is a round trip each. A group-version aggregated discovery marks `Stale`,
typically an aggregated API such as `metrics.k8s.io` whose service is down, is
left out and logged as a warning: a change that does not use it is not held up,
and one that does waits for it to come back like any kind not served yet, until
the timeout. A refused or failing discovery request still fails the wait. Each
round of discovery is a `discover api resources` span, carrying the format, the
number of requests and any stale group-versions, and logs a `discovered N kind(s)
in cluster ... in Ns` line, so the setup can be told apart from the wait for
the objects themselves.

The connection properties live on the output whose deployment they describe.
With deployment detection enabled, every output must explicitly set
`connection-type` to either `eks` or `local`:

```toml
detect-deployment = true

[[output]]
name = "example-dev"
repository = "https://github.com/example/manifests"
directory = "example-dev"
connection-type = "eks"
api-endpoint = "https://EXAMPLEDEVCLUSTERID.gr7.eu-west-1.eks.amazonaws.com"
ca-path = "/etc/relcoord/example-dev-ca.pem"
region = "eu-west-1"
```

EKS authentication uses a presigned STS `GetCallerIdentity` URL signed as
relcoord's own identity and re-signed as it ages. The cluster therefore needs
an access entry for relcoord's IAM role, granting at least `get`, `list` and
`watch` on the objects it deploys — and because the token is signed rather than
fetched, that role can live in a different AWS account from the cluster.

The API endpoint and CA certificate are configured rather than looked up:
`eks:DescribeCluster` only resolves clusters in the caller's own account, so
there is no call that returns them for a cluster elsewhere. Both come from, run
in the cluster's own account:

```bash
aws eks describe-cluster --name example-dev --query 'cluster.{endpoint:endpoint,ca:certificateAuthority.data}'
```

`ca-path` points at that CA decoded from base64 into a PEM file. `region`
defaults to the region of relcoord's AWS session, and `eks-cluster-name` to the
name of the output.

To watch the cluster relcoord itself runs in, configure a local connection:

```toml
[[output]]
name = "local"
repository = "https://github.com/example/manifests"
directory = "local"
connection-type = "local"
```

Local connections use `https://kubernetes.default.svc` and the service-account
CA certificate and bearer token mounted under
`/var/run/secrets/kubernetes.io/serviceaccount`. `api-endpoint` and `ca-path`
can still be set explicitly when the in-cluster defaults are not suitable. The
service account needs `get`, `list`, and `watch` access to deployed objects.

The `relcoord-eks-kubeconfig` command writes the same credentials into a
kubeconfig context, which is the quickest way to check that a cluster's access
entry works before turning detection on:

```bash
relcoord-eks-kubeconfig example-dev --region eu-west-1 \
  --endpoint https://EXAMPLEDEVCLUSTERID.gr7.eu-west-1.eks.amazonaws.com \
  --ca-file /etc/relcoord/example-dev-ca.pem
```

## Rollouts

Without a rollout, a change deploys every output at once: the manifests are
pushed, and relcoord follows each deployment into its cluster in the background.
A `[[rollout]]` puts an order on that instead. Its stages are deployed one at a
time, and a stage is not started until every deployment of the stage before it
has been observed in its cluster:

```toml
detect-deployment = true

[[rollout]]
name = "linear"

[[rollout.stage]]
outputs = ["platform-dev"]

[[rollout.stage]]
outputs = ["platform-prod", "observability"]
```

Which outputs a change affects is not configured. An output whose manifests the
config commit leaves alone generates no changes, so it is not pushed and there is
no deployment of it to wait for — it drops out of the rollout for that change.
That is what makes one pipeline serve config repositories whose targets are built
from different sections: a change to a section every target shares walks the
whole pipeline, dev first, while a change to a section only `observability` is
built from finds the first stage empty and reaches `observability` straight away.

Because a stage waits, `[[rollout]]` requires `detect-deployment = true`. Every
output must appear in exactly one stage of one rollout: an output named twice
would have two stages pushing to one cluster, and an output named nowhere would
deploy outside the rollout that was configured to order it. Rollouts are walked
in the order they are configured, one at a time, so several rollouts express
pipelines that are independent rather than pipelines that run concurrently.

A deployment a stage waits for and does not observe within the detection timeout
fails the change with `rollout_stage_failed`, and the stages after it are neither
generated nor pushed. What earlier stages pushed stays pushed, which is the point
of deploying to `platform-dev` first.

A rollout therefore holds a `/v1/change` request open for as long as the whole
pipeline takes, waiting included. `Accept: text/event-stream` is the way to watch
it happen: `rollout-stage` reports the stage being deployed and
`rollout-stage-verified` the outputs whose deployment it observed, and the
`outputs` of the response say which rollout and stage each output was deployed
by.

Outputs sharing a manifests repository are pushed as one commit per stage rather
than one commit per change, since a stage cannot push what a later stage has not
generated yet.

### Generating while a stage waits

Most of a rollout is waiting. Generating an output takes seconds, while seeing
it arrive in its cluster takes tens of seconds, and the two otherwise happen in
turn: every output of a stage is generated before any of it is pushed, and the
next stage is not generated until this one has been observed.
`generate-while-waiting` overlaps them:

```toml
detect-deployment = true
generate-while-waiting = true
```

While a stage's deployments are waited for, the next stage is generated. Its
commits sit on top of everything this stage pushed and are pushed only once the
stage has been verified, so nothing reaches a later stage's clusters any sooner,
and what was generated ahead is pushed as it is rather than generated again. A
generation that fails ahead is raised once the stage being waited for has been
verified, which is where generating that stage would have raised it.

A system-mode change to a config that declares targets is also read for the
outputs it can reach. relcoord diffs the commit against its first parent:

- a path inside a section directory reaches the targets built from that
  section;
- a change to the config file reaches the targets whose `[[target]]` entries
  changed, or every target where its version did;
- any other path reaches every target.

Each stage then generates its predicted outputs first, pushes them, and
generates the rest while their deployments are waited for, so a commit that
touches one cluster's section has that cluster pushed without waiting for the
rest of its stage to be generated. An output the prediction missed is still
generated, and pushed as soon as it has been. A stage is let go only once all of
its outputs have been generated and every deployment it pushed has been
observed, so a wrong prediction costs time and never changes the order a
rollout deploys in. A `predicted-outputs` progress event says what was
predicted; a prediction that cannot be made leaves each stage in its configured
order.

Pushing a stage in two parts changes what a failure leaves behind. A stage
generated whole pushes nothing when one of its outputs fails to generate; with
a prediction, the predicted outputs have been pushed by the time the rest is
generated, and stay pushed, the way a deployment that is not observed leaves
its stage pushed.

The diff is the commit's own, so a change that also deploys earlier commits, as
one that replaced a queued change does, predicts only what its own commit
touched. An output reached only by the earlier commits is generated with the
rest of its stage rather than first.

Without a `[[rollout]]` nothing waits, so `generate-while-waiting` requires one.
