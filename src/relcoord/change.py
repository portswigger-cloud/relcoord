# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2026 PortSwigger Ltd
from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import quote

from dulwich import porcelain
from dulwich.client import FetchPackResult
from dulwich.diff_tree import tree_changes
from dulwich.errors import NotTreeError
from dulwich.object_store import (
    commit_tree_changes,
    iter_tree_contents,
    tree_lookup_path,
)
from dulwich.objects import Blob, Commit, ObjectID
from dulwich.objectspec import AmbiguousShortId, parse_commit
from dulwich.refs import HEADREF, Ref
from dulwich.repo import Repo
from manifest_builder import (
    ExternalPlugins,
    GenerationResult,
    declared_targets,
    generate,
)
from manifest_builder.config import (
    TARGETS_VERSION,
    Target,
    config_version,
    find_config_file,
    load_toml_file,
    parse_targets,
)

from relcoord.config import (
    DEFAULT_MAX_CONCURRENCY,
    IdcatSettings,
    OutputSettings,
    RolloutSettings,
)
from relcoord.git import (
    GitCredentialError,
    GitCredentials,
    github_https_credentials,
    with_fresh_token_on_unauthorized,
)
from relcoord.github import GithubCommentError, GithubIssueCommenter, IssueCommenter
from relcoord.kubernetes import KubernetesDeploymentDetector, KubernetesObjectRef
from relcoord.manifest_diff import (
    DiffSection,
    ManifestDiff,
    build_comment_body,
    build_rebase_required_comment,
    comment_marker,
    manifest_diff,
    render_raw_iam_kms_refusal,
    render_validation_summary,
)
from relcoord.output_workers import (
    Generation,
    OutputWorkers,
    generate_batch,
    submit_in_context,
)
from relcoord.raw_iam_kms import (
    RawResource,
    find_raw_resources,
    generated_tree,
    may_generate_raw_iam_kms,
    refusal_message,
)
from relcoord.tracing import span
from relcoord.validator import (
    Finding,
    OutputValidation,
    SourceFiles,
    TreeValidator,
    Validation,
    ValidationError,
    read_tree,
)

logger = logging.getLogger(__name__)

# relcoord has nowhere to upload an artifact to, so the full diff travels back
# with the response that asked for the comment.
FULL_DIFF_REFERENCE = "returned in the relcoord response for this request"

# Subdirectory of the configured system repository holding the plugin modules,
# matching the layout manifest-builder expects of a config directory.
PLUGINS_DIRECTORY = "plugins"

# Where a clone records its remote's default branch, which it was cloned from
# and which neither checking out a commit nor rebasing moves.
DEFAULT_BRANCH_REF = Ref(b"refs/remotes/origin/HEAD")

# Who commits the default branch's plugins over a diff's checkout. The commit
# never leaves relcoord: it only keeps the checkout clean for manifest-builder.
PLUGINS_COMMIT_IDENTITY = b"relcoord <relcoord@localhost>"

# How much of a commit hash a progress message shows, matching what git prints.
SHORT_COMMIT_LENGTH = 7

# How many Kubernetes objects a progress message names before summarising the
# rest as a count. A change to a shared label rewrites everything that carries
# it, and a line listing hundreds of objects is one nobody reads.
MAX_REPORTED_OBJECTS = 3


class ChangeProcessingError(Exception):
    pass


#: Where the system repository is checked out within a change's workspace.
SYSTEM_CHECKOUT_DIRECTORY = "system"


class DeployConfigError(ChangeProcessingError):
    pass


class NamespaceMismatchError(DeployConfigError):
    """Raised when a deploy config generates outside the namespace it is generated as.

    manifest-builder writes a config block's explicit ``namespace`` wherever it
    says, but only diffs and commits the directory of the namespace it was asked
    to generate, so without this a change into another namespace reports that
    nothing changed and deploys nothing.
    """


class SystemRepositoryError(ChangeProcessingError):
    """Raised when the configured system repository has no plugins directory.

    That is a relcoord configuration mistake rather than anything the change
    request did, so it is worth naming the repository the operator configured;
    manifest-builder would otherwise fail naming only a temporary path.
    """


class CredentialError(ChangeProcessingError):
    """Raised when git credentials for a repository cannot be obtained.

    This commonly happens when idcat does not grant the configured GitHub app
    access to the requested repository, which is an expected condition rather
    than a bug, so callers should report it without a stack trace.
    """


class GitTransportError(ChangeProcessingError):
    """Raised when a git clone or push fails at the transport level.

    dulwich does not always surface a descriptive message (for example a
    NotGitRepository error when a repository is missing, private, or otherwise
    inaccessible), so this carries whatever detail is available and is reported
    without a stack trace.
    """


class PushRefusedError(GitTransportError):
    """Raised when the remote did not take a push of the manifests repository.

    Either the branch had moved on to a commit the checkout does not have, which
    another config repository pushing meanwhile causes, or the remote refused
    the ref update outright. The first is retried on top of the moved branch;
    the second, and the first once retrying has run out, fail the change.
    """


# How many times a stage's push is tried while the branch it updates keeps
# moving. Each retry fetches and rebases first, so it only fails again if
# another push lands in the moment between that fetch and the retry.
PUSH_ATTEMPTS = 3


class DeploymentDetectionError(ChangeProcessingError):
    pass


class RolloutStageError(DeploymentDetectionError):
    """Raised when a rollout stage's deployment was not observed.

    What the stage pushed stays pushed and the stages after it are not started,
    so this reports on the deployment rather than on a fault in relcoord, and is
    reported without a stack trace.
    """


class ManifestValidationError(ChangeProcessingError):
    """Raised when a generated tree must not be pushed.

    Either manifest-validator failed it, or no verdict could be had at all. The
    two are one condition here: relcoord pushes on a green verdict and on
    nothing else, so a scanner that cannot be reached stops a change exactly as
    a finding does. It says nothing about relcoord, so it is reported without a
    stack trace.
    """


class RawIamKmsError(ChangeProcessingError):
    """Raised when a repository other than system generates raw AWS or Crossplane resources.

    A change raises it before the refused output is pushed, so that output and
    the stages after it are left as they were, though earlier stages of a
    rollout may already be pushed; a diff raises it once the comment saying why
    is posted.
    Like a failed validation, it says nothing about relcoord.
    """


class CommitNotOnDefaultBranchError(ChangeProcessingError):
    """Raised when a change asks to deploy a commit its default branch does not have.

    A change deploys only what has been merged, so a commit that is not the
    default branch's tip or one of its ancestors is refused before anything is
    checked out or generated from it. It says nothing about relcoord, so it is
    reported without a stack trace.
    """


class CommentPostError(ChangeProcessingError):
    """Raised when a manifest diff comment could not be posted to GitHub.

    The diff itself succeeded in this case, so the failure is about GitHub
    rejecting the comment rather than about the manifests, and is reported
    without a stack trace.
    """


class RebaseConflictError(ChangeProcessingError):
    """Raised when a diff's source branch will not rebase onto the default branch.

    A diff is only worth publishing if it reflects what merging would actually
    deploy, and a branch that does not rebase cleanly cannot be diffed honestly.
    The diff path catches this and asks for a manual rebase rather than
    publishing a diff that is almost certainly wrong.
    """


# How many findings a failure message names before summarising the rest as a
# count. The whole verdict is in the progress event and in the response.
MAX_REPORTED_FINDINGS = 3


class DeploymentDetector(Protocol):
    def wait_for_success(
        self,
        *,
        created_or_modified: Mapping[Any, str],
        removed: set[Any],
    ) -> None: ...


@dataclass(frozen=True)
class ChangeProgress:
    """A step reported by :meth:`ChangeProcessor.process` as it happens.

    ``phase`` names the kind of step and is the stable part of the contract;
    ``message`` is human readable and intended for display; ``detail`` carries
    JSON serialisable specifics of the step.
    """

    phase: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


ProgressSink = Callable[[ChangeProgress], None]


def ignore_progress(event: ChangeProgress) -> None:
    """Discard progress events, for callers that do not observe them."""


@dataclass(frozen=True)
class ChangeResult:
    repo: str
    commit: str
    deploy_config: Path
    manifests_checkout: Path
    generated_count: int
    outputs: tuple[OutputResult, ...] = ()


@dataclass(frozen=True)
class OutputResult:
    """What one configured output contributed to a change.

    ``created_or_modified`` and ``removed`` name the Kubernetes objects the
    commit touched, which manifest-builder reads back out of the manifests it
    wrote. Deployment detection waits for each created or modified object to
    carry the noa.re/manifest-id manifest-builder stamped on it, and for each
    removed one to be gone.
    """

    name: str
    repository: str
    directory: Path
    manifests_checkout: Path
    generated_count: int
    cluster: str | None = None
    created_or_modified: tuple[KubernetesObjectRef, ...] = ()
    removed: tuple[KubernetesObjectRef, ...] = ()
    rollout: str | None = None
    """Rollout that deployed this output, absent without [[rollout]] entries."""
    stage: int | None = None
    """One-based position of this output's stage within its rollout."""


@dataclass(frozen=True)
class ChangeStage:
    """One step of the plan a change is deployed in.

    ``rollout`` is None for the single stage of a deployment that configures no
    rollouts, where every output is deployed together and nothing gates anything.
    """

    outputs: tuple[OutputSettings, ...]
    rollout: str | None = None
    index: int = 1
    count: int = 1

    @property
    def label(self) -> str:
        """How a stage is referred to once its rollout has been named."""
        if self.rollout is None:
            return "all outputs"
        return f"stage {self.index} of {self.count}"


# Generates one output of a stage into a manifests checkout, given the output,
# its stage, as manifests_checkout= the checkout and, as generation=, where to
# generate it; everything else about the change is bound already.
type GenerateOutput = Callable[..., tuple[OutputResult, GenerationResult]]


@dataclass(frozen=True)
class ChangeProcessor:
    manifests_repository: str | None = None
    system_repository: str | None = None
    """Shared repository whose ``plugins`` directory parses non-system config."""
    outputs: Sequence[OutputSettings] = ()
    rollouts: Sequence[RolloutSettings] = ()
    """Pipelines the outputs are deployed in, one stage at a time."""
    idcat: IdcatSettings | None = None
    detect_deployment: bool = False
    deployment_detector: DeploymentDetector | None = None
    """Detector to use for every output, in place of connecting to its cluster."""
    validator: TreeValidator | None = None
    """Validator every generated tree is gated on, absent without [validator]."""
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    """How many manifests repositories of a stage are generated at once."""
    output_workers: OutputWorkers | None = None
    """Worker processes the outputs of one repository generate on side by side.

    None, the default, generates them one after another in this process. See
    :mod:`relcoord.output_workers`.
    """
    generate_while_waiting: bool = False
    """Generate while a rollout stage waits for its deployments.

    A stage then pushes what it has generated before the rest of it is, and the
    next stage is generated while this one is waited for; see
    :meth:`_deploy_generating_while_waiting`.
    """

    def process(
        self,
        repo: str,
        commit: str,
        image: str | None,
        config_path: str = ".deploy",
        system: bool = False,
        outputs: Sequence[str] = (),
        *,
        section: str | None = None,
        source_repository: str | None = None,
        namespace: str | None = None,
        progress: ProgressSink = ignore_progress,
    ) -> ChangeResult:
        """Generate and push one config commit.

        ``source_repository`` is the repository the request's verified token was
        issued to, None without one. Together with ``system`` it decides whether
        the change may generate raw AWS and Crossplane resources; ``repo`` never does.
        ``namespace`` is the one the request's role generates into, None for the
        namespace named after ``repo``.
        """
        with span(
            "change.process",
            **{
                "relcoord.repo": repo,
                "relcoord.commit": commit,
                "relcoord.image": image,
            },
        ):
            return self._process(
                repo,
                commit,
                image,
                config_path,
                system,
                outputs,
                section,
                namespace,
                may_generate_raw_iam_kms(
                    system=system,
                    source_repository=source_repository,
                    config_repo=repo,
                    system_repository=self.system_repository,
                ),
                progress,
            )

    def _process(
        self,
        repo: str,
        commit: str,
        image: str | None,
        config_path: str,
        system: bool,
        outputs: Sequence[str],
        section: str | None,
        role_namespace: str | None,
        raw_iam_kms_allowed: bool,
        progress: ProgressSink,
    ) -> ChangeResult:
        def report(phase: str, message: str, **detail: Any) -> None:
            progress(ChangeProgress(phase=phase, message=message, detail=detail))

        workdir = Path(tempfile.mkdtemp(prefix="relcoord-change-"))
        try:
            source_checkout = workdir / "source"
            output_settings = self._configured_outputs()
            permitted = _permitted_outputs(output_settings, outputs)
            checkout_by_repository = _checkout_paths_by_repository(workdir, permitted)
            # The workspace is a temporary directory nobody watching a deployment
            # cares about, so it is logged for whoever debugs a change and left
            # out of the stream.
            logger.info(
                "change step 1/7: created temporary workspace %s for repo %s "
                "at commit %s",
                workdir,
                repo,
                commit,
            )
            logger.info(
                "change step 2/7: checking out source repo %s at commit %s",
                repo,
                commit,
            )
            report(
                "source-checkout",
                f"checking out {short_repo(repo)} at {short_commit(commit)}",
                repo=repo,
                commit=commit,
            )
            with span("checkout source", **{"relcoord.repo": repo}):
                _checkout_commit(repo, commit, source_checkout, self.idcat)
            with span("load deploy config"):
                deploy_config, namespace = _deploy_config_and_namespace(
                    source_checkout, repo, commit, config_path, system, role_namespace
                )
                declared = declared_targets(deploy_config)
                _check_section_selection(section, declared, self.system_repository)
                declares_targets = declared is not None
                selected_outputs = _selected_outputs(
                    permitted, declared, system, configured=output_settings
                )
            logger.info(
                "change step 3/7: found deploy config at %s (system mode: %s, "
                "targets: %s)",
                deploy_config,
                system,
                declares_targets,
            )
            report(
                "deploy-config",
                _deploy_config_message(namespace, config_path, system),
                deploy_config=str(deploy_config),
                system=system,
                namespace=namespace,
                targets=declares_targets,
            )
            with span("fetch system plugins"):
                plugins = _system_plugins(
                    self.system_repository,
                    workdir,
                    system,
                    self.idcat,
                    report,
                    step="change step 3/7",
                )
            if section is not None:
                selected_outputs = _section_outputs(
                    permitted,
                    section,
                    workdir / SYSTEM_CHECKOUT_DIRECTORY,
                    configured=output_settings,
                )

            stages = _change_stages(output_settings, self.rollouts, selected_outputs)
            if self.generate_while_waiting and self.detect_deployment and self.rollouts:
                predicted = (
                    self._predict_outputs(source_checkout, selected_outputs, report)
                    if system and declares_targets
                    else None
                )
                deployed = self._deploy_generating_while_waiting(
                    stages,
                    predicted,
                    generate_output=partial(
                        self._generate_output,
                        deploy_config=deploy_config,
                        declares_targets=declares_targets,
                        image=image,
                        namespace=namespace,
                        plugins=plugins,
                        raw_iam_kms_allowed=raw_iam_kms_allowed,
                        report=report,
                    ),
                    checkout_by_repository=checkout_by_repository,
                    deploy_config=deploy_config,
                    repo=repo,
                    commit=commit,
                    report=report,
                )
                return ChangeResult(
                    repo=repo,
                    commit=commit,
                    deploy_config=deploy_config,
                    manifests_checkout=deployed[0].manifests_checkout,
                    generated_count=sum(output.generated_count for output in deployed),
                    outputs=tuple(deployed),
                )

            output_results: list[OutputResult] = []
            total_generated = 0
            cloned: set[str] = set()

            for stage in stages:
                _report_stage(stage, report)
                stage_results: list[tuple[OutputSettings, GenerationResult]] = []
                repositories = list(_outputs_by_repository(stage.outputs))

                # Every repository of the stage is generated before any of them
                # is pushed, so a failure anywhere in the stage pushes nothing.
                generated = _run_concurrently(
                    [
                        partial(
                            self._generate_repository,
                            repository,
                            stage_outputs,
                            stage,
                            clone=repository not in cloned,
                            deploy_config=deploy_config,
                            manifests_checkout=checkout_by_repository[repository],
                            declares_targets=declares_targets,
                            image=image,
                            namespace=namespace,
                            plugins=plugins,
                            raw_iam_kms_allowed=raw_iam_kms_allowed,
                            report=report,
                        )
                        for repository, stage_outputs in repositories
                    ],
                    self.max_concurrency,
                )
                cloned.update(repository for repository, _ in repositories)

                for (repository, stage_outputs), repository_results in zip(
                    repositories, generated, strict=True
                ):
                    manifests_checkout = checkout_by_repository[repository]
                    for output, (output_result, generation_result) in zip(
                        stage_outputs, repository_results, strict=True
                    ):
                        output_results.append(output_result)
                        stage_results.append((output, generation_result))
                        total_generated += output_result.generated_count

                    if not any(
                        generation_result.created_or_modified
                        or generation_result.removed
                        for _, generation_result in repository_results
                    ):
                        logger.info(
                            "change step 6/7: manifest-builder produced no changes "
                            "for repo %s; nothing to commit or push",
                            repository,
                        )
                        report(
                            "no-changes",
                            f"no changes for {short_repo(repository)}",
                            repository=repository,
                        )
                        continue

                    self._push_manifests(
                        repository, manifests_checkout, repo, commit, report
                    )

                if self.detect_deployment:
                    self._detect_stage_deployments(stage, stage_results, report)
            return ChangeResult(
                repo=repo,
                commit=commit,
                deploy_config=deploy_config,
                manifests_checkout=output_results[0].manifests_checkout,
                generated_count=total_generated,
                outputs=tuple(output_results),
            )
        except ChangeProcessingError:
            raise
        except Exception as exc:
            raise ChangeProcessingError(str(exc)) from exc
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _configured_outputs(self) -> tuple[OutputSettings, ...]:
        return _resolve_output_settings(self.outputs, self.manifests_repository)

    def _predict_outputs(
        self,
        source_checkout: Path,
        outputs: Sequence[OutputSettings],
        report: Callable[..., None],
    ) -> frozenset[str] | None:
        """Guess which outputs a system-mode commit affects from the paths it changed.

        The guess decides what each stage generates first, so a commit that touches
        one cluster's section has that cluster pushed without waiting for the rest
        of its stage to be generated. It is only ever an order: a guess that cannot
        be made, or that fails, leaves every stage in its configured order, and an
        output it misses is still generated and pushed before its stage is let go.
        """
        try:
            with span("predict outputs"):
                config_file = find_config_file(source_checkout)
                changes = _commit_changes(source_checkout, config_file.name)
                if changes is None:
                    return None
                predicted = _predicted_outputs(config_file, changes, outputs)
        except Exception:
            logger.warning(
                "could not tell which outputs the commit affects; generating each "
                "stage in its configured order",
                exc_info=True,
            )
            return None
        if predicted is None:
            return None
        report(
            "predicted-outputs",
            _predicted_message(predicted, outputs),
            outputs=[output.name for output in outputs if output.name in predicted],
        )
        return predicted

    def _validate(
        self,
        output: OutputSettings,
        manifests_checkout: Path,
        report: Callable[..., None],
    ) -> None:
        """Gate one output's generated tree on manifest-validator's verdict.

        This runs before the repository is pushed, so a failure leaves the
        manifests repository untouched. A rollout pushes its stages in order, so
        a dev output that fails also stops prod: the stages after this one are
        never reached.
        """
        if self.validator is None:
            return
        result = _validate_generated_output(
            self.validator, output, manifests_checkout, report
        )
        if result.failed:
            raise ManifestValidationError(_validation_failure_message([result]))

    def _clone_manifests(
        self,
        repository: str,
        manifests_checkout: Path,
        report: Callable[..., None],
    ) -> None:
        """Check out a manifests repository, once per change.

        The stages of a rollout generate into the same checkout, each committing
        on top of what the stage before it committed, and push what they added.
        """
        logger.info(
            "change step 4/7: checking out manifests repo %s into %s",
            repository,
            manifests_checkout,
        )
        report(
            "manifests-checkout",
            f"checking out {short_repo(repository)}",
            repository=repository,
        )
        with span("clone manifests", **{"relcoord.repository": repository}):
            _clone_repository(
                repository,
                manifests_checkout,
                self.idcat,
                purpose=f"cloning manifests repo {repository}",
                depth="1",
            )

    def _generate_repository(
        self,
        repository: str,
        outputs: Sequence[OutputSettings],
        stage: ChangeStage,
        *,
        clone: bool,
        deploy_config: Path,
        manifests_checkout: Path,
        declares_targets: bool,
        image: str | None,
        namespace: str | None,
        plugins: ExternalPlugins | None,
        raw_iam_kms_allowed: bool,
        report: Callable[..., None],
    ) -> list[tuple[OutputResult, GenerationResult]]:
        """Generate one stage's outputs of one manifests repository.

        The outputs share the checkout and each commits on top of the one before
        it, in configured order; with output workers they generate side by side
        first, see :func:`relcoord.output_workers.generate_batch`. Repositories
        are independent of one another and run concurrently.
        """
        if clone:
            self._clone_manifests(repository, manifests_checkout, report)

        def generate_one(
            output: OutputSettings, generation: Generation
        ) -> tuple[OutputResult, GenerationResult]:
            return self._generate_output(
                output,
                stage,
                deploy_config=deploy_config,
                manifests_checkout=manifests_checkout,
                declares_targets=declares_targets,
                image=image,
                namespace=namespace,
                plugins=plugins,
                raw_iam_kms_allowed=raw_iam_kms_allowed,
                report=report,
                generation=generation,
            )

        results = generate_batch(
            outputs,
            manifests_checkout,
            generate_one,
            workers=self.output_workers,
            config=deploy_config,
            local_generate=_generate_locally,
            repository=repository,
        )
        # Validation on a change is disabled for now: nothing is gated on the
        # verdict yet, so calling out here only adds latency and a way for a
        # change to fail. The diffcomment path still validates. Restore this
        # (and validator= in make_change_processor) to bring it back, per output
        # once the batch is committed.
        # for output, _ in results:
        #     self._validate(output, manifests_checkout, report)
        return [result for _, result in results]

    def _generate_output(
        self,
        output: OutputSettings,
        stage: ChangeStage,
        *,
        deploy_config: Path,
        manifests_checkout: Path,
        declares_targets: bool,
        image: str | None,
        namespace: str | None,
        plugins: ExternalPlugins | None,
        raw_iam_kms_allowed: bool,
        report: Callable[..., None],
        generation: Generation | None = None,
    ) -> tuple[OutputResult, GenerationResult]:
        """Let manifest-builder write one output into the manifests checkout.

        What it wrote is checked for raw AWS and Crossplane resources here, rather than where the
        stage pushes, so the one check covers a stage generated whole and one
        generated while the stage before it waits: either way an output that
        fails it raises before anything it generated is pushed.

        ``generation`` says where the output is generated, which is the checkout
        itself unless output workers generate it in a scratch repository of its
        own; the result names the checkout either way.
        """
        if generation is None:
            generation = Generation(root=manifests_checkout, generate=_generate_locally)
        repo_root = Path("/")
        create_commit = True
        output_path = generation.root / output.directory
        output_path.mkdir(parents=True, exist_ok=True)
        selection = _generate_selection(output, declares_targets)
        logger.info(
            "change step 5/7: invoking manifest-builder generate("
            "output=%s, deploy_config=%s, manifests_checkout=%s, "
            "repo_root=%s, create_commit=%s, image=%s, namespace=%s, "
            "plugins=%s, %s)",
            output.name,
            deploy_config,
            output_path,
            repo_root,
            create_commit,
            image,
            namespace,
            _plugins_log_summary(plugins),
            _selection_log_summary(selection),
        )
        report(
            "generate",
            _generating_message(output, declares_targets),
            output=output.name,
            repository=output.repository,
            directory=str(output.directory),
            **_selection_detail(selection),
        )
        with span(
            f"generate manifests {output.name}", **{"relcoord.output": output.name}
        ):
            generation_result = generation.generate(
                deploy_config,
                output_path,
                repo_root=repo_root,
                create_commit=create_commit,
                image=image,
                namespace=namespace,
                plugins=plugins,
                **selection,
            )
        _check_generated_namespace(
            output, output_path, namespace, _written_paths(generation_result)
        )
        generation_result = _discount_moved_objects(generation_result)
        generated = _written_paths(generation_result)
        created_or_modified = _sorted_refs(generation_result.created_or_modified)
        removed_refs = _sorted_refs(generation_result.removed)
        logger.info(
            "change step 5/7: manifest-builder generated %d file(s) for output %s",
            len(generated),
            output.name,
        )
        report(
            "generated",
            _generated_message(
                output, len(generated), created_or_modified, removed_refs
            ),
            output=output.name,
            repository=output.repository,
            generated=len(generated),
            changed=len(created_or_modified),
            removed=len(removed_refs),
        )
        if created_or_modified or removed_refs:
            logger.info(
                "change step 5/7: output %s in cluster %s changed %s",
                output.name,
                _cluster_name(output) or "<none>",
                ", ".join(
                    _format_ref(ref) for ref in (*created_or_modified, *removed_refs)
                ),
            )
            report(
                "changed-objects",
                _changed_objects_message(output, created_or_modified, removed_refs),
                output=output.name,
                repository=output.repository,
                cluster=_cluster_name(output),
                created_or_modified=object_ref_payloads(created_or_modified),
                removed=object_ref_payloads(removed_refs),
            )
        if not raw_iam_kms_allowed:
            refused = _raw_iam_kms(output, output_path, namespace, report)
            if refused:
                raise RawIamKmsError(
                    refusal_message(output.name, refused, self.system_repository)
                    + f" Nothing generated for {output.name} was pushed."
                )
        return (
            OutputResult(
                name=output.name,
                repository=output.repository,
                directory=output.directory,
                manifests_checkout=manifests_checkout,
                generated_count=len(generated),
                cluster=_cluster_name(output),
                created_or_modified=created_or_modified,
                removed=removed_refs,
                rollout=stage.rollout,
                stage=stage.index if stage.rollout is not None else None,
            ),
            generation_result,
        )

    def _push_manifests(
        self,
        repository: str,
        manifests_checkout: Path,
        repo: str,
        commit: str,
        report: Callable[..., None],
    ) -> None:
        """Push what manifest-builder committed for one stage of one repository.

        The checkout was cloned when the change started, and other config
        repositories push to the same manifests repository without waiting for
        this change, so its branch can have moved on by the time a stage pushes.
        A push the remote refuses is then rebased onto the branch as it now
        stands and tried again. Every writer generates into directories of its
        own, so the rebase has nothing to merge; one that conflicts all the same
        fails the change, as does a refusal while the branch has not moved, which
        a rebase cannot help.
        """
        manifest_commit = _head_commit(manifests_checkout)
        # The commit is named by the push lines either side of it, so it is logged
        # rather than reported: one action is worth one line in the stream.
        logger.info(
            "change step 6/7: manifest-builder created manifests commit %s",
            manifest_commit,
        )
        target = short_repo(repository)
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            logger.info(
                "change step 7/7: pushing manifests commit %s to %s",
                manifest_commit,
                repository,
            )
            report(
                "push",
                f"pushing {short_commit(manifest_commit)} to {target}",
                repository=repository,
                manifest_commit=manifest_commit,
            )
            try:
                with span(
                    "push manifests",
                    **{
                        "relcoord.repository": repository,
                        "relcoord.manifest_commit": manifest_commit,
                    },
                ):
                    _push_repository(
                        manifests_checkout,
                        repository,
                        self.idcat,
                    )
            except PushRefusedError as exc:
                with span("rebase manifests", **{"relcoord.repository": repository}):
                    # The commits after the one the remote is known to have are
                    # this change's own, and are all a rebase has to replay.
                    base = _pushed_commit(manifests_checkout)
                    upstream = _fetch_branch(manifests_checkout, repository, self.idcat)
                    if upstream == base:
                        raise
                    if attempt == PUSH_ATTEMPTS:
                        raise PushRefusedError(
                            f"{exc}; {target} moved again on each of "
                            f"{PUSH_ATTEMPTS} attempts to push"
                        ) from exc
                    try:
                        rebased = _rebase_onto(manifests_checkout, upstream, base=base)
                    except RebaseConflictError as conflict:
                        raise PushRefusedError(
                            f"{target} moved to {short_commit(upstream)} since it "
                            f"was checked out, and this change's commits do not "
                            f"rebase onto it: {conflict}"
                        ) from conflict
                    except KeyError as missing:
                        raise PushRefusedError(
                            f"{target} moved to {short_commit(upstream)} since it "
                            f"was checked out, and rebasing onto it needed a commit "
                            f"the checkout does not have: {missing}"
                        ) from missing
                    _record_pushed_commit(manifests_checkout, upstream)
                manifest_commit = _head_commit(manifests_checkout)
                logger.info(
                    "manifests repo %s moved to %s since it was checked out; "
                    "rebased %d commit(s) onto it as %s",
                    repository,
                    upstream,
                    rebased,
                    manifest_commit,
                )
                report(
                    "rebased",
                    f"{target} moved to {short_commit(upstream)} since it was "
                    f"checked out; rebased onto it and pushing again",
                    repository=repository,
                    upstream=upstream,
                    manifest_commit=manifest_commit,
                )
                continue
            break
        short = short_commit(manifest_commit)
        logger.info(
            "change complete: pushed manifests commit %s for source repo %s "
            "at commit %s",
            manifest_commit,
            repo,
            commit,
        )
        report(
            "pushed",
            f"pushed {short} to {target}",
            repository=repository,
            manifest_commit=manifest_commit,
        )

    def _detect_stage_deployments(
        self,
        stage: ChangeStage,
        results: Sequence[tuple[OutputSettings, GenerationResult]],
        report: Callable[..., None],
    ) -> None:
        """Follow a stage's pushes into the clusters they were pushed to.

        A rollout waits here, because the stages after this one are gated on what
        it observes: a deployment that never materialises has to stop the change
        rather than only reach the log. Without a rollout there is nothing to
        gate, so detection runs in the background as it always has and the change
        answers as soon as the manifests are pushed.

        An output the commit did not affect generated nothing, so there is no
        deployment of it to wait for and its cluster is left alone.
        """
        deployed = [(output, result) for output, result in results if _changed(result)]
        if stage.rollout is not None:
            observed = self._await_deployments(stage, deployed, report)
            _report_stage_verified(stage, observed, report)
            return
        for output, generation_result in deployed:
            connection = self._connection_for(output)
            report(
                "deployment-detection",
                f"waiting for {output.name} to pick up the change",
                output=output.name,
                cluster=output.name,
            )
            with span("start deployment detection", **{"relcoord.output": output.name}):
                _start_deployment_detection(
                    generation_result,
                    output.name,
                    connection,
                    self.deployment_detector,
                )

    def _await_deployments(
        self,
        stage: ChangeStage,
        deployed: Sequence[tuple[OutputSettings, GenerationResult]],
        report: Callable[..., None],
    ) -> list[tuple[str, float]]:
        """Wait for each of a stage's deployments in turn, timing each one."""
        observed: list[tuple[str, float]] = []
        for output, generation_result in deployed:
            connection = self._connection_for(output)
            report(
                "deployment-detection",
                f"waiting for {output.name} to pick up the change",
                output=output.name,
                cluster=output.name,
            )
            started = time.monotonic()
            with span(
                "await deployment",
                **{
                    "relcoord.output": output.name,
                    "relcoord.rollout": stage.rollout,
                    "relcoord.stage": stage.index,
                },
            ):
                _await_deployment_detection(
                    generation_result,
                    output.name,
                    connection,
                    self.deployment_detector,
                )
            observed.append((output.name, time.monotonic() - started))
        return observed

    def _deploy_generating_while_waiting(
        self,
        stages: Sequence[ChangeStage],
        predicted: frozenset[str] | None,
        *,
        generate_output: GenerateOutput,
        checkout_by_repository: Mapping[str, Path],
        deploy_config: Path,
        repo: str,
        commit: str,
        report: Callable[..., None],
    ) -> list[OutputResult]:
        """Deploy a rollout's stages, generating while each one is waited for.

        A stage is deployed in up to two parts. Its predicted outputs are generated
        and pushed first, and their deployments are waited for while the rest of
        the stage is generated; any of the rest that changed after all, because
        the prediction missed it, is pushed as soon as it has been generated. The
        stage is let go only once every one of its outputs has been generated and
        every deployment it pushed has been observed, so a prediction that misses
        costs time and never reorders a deployment.

        While a stage's deployments are waited for, the next stage is generated
        as well, predicted outputs first, until the wait is over. Its commits sit
        on top of everything this stage pushed and are pushed only once this stage
        has been verified, so they reach no cluster any earlier. A failure while
        generating ahead is held until this stage is verified and raised as the
        next one starts, which is where generating that stage would have raised
        it, and nothing of the next stage has been pushed by then.

        Without a prediction, or with one naming every output of a stage, the
        stage is one part, and generating the next stage is all that overlaps
        the wait.
        """
        generated: dict[str, tuple[OutputResult, GenerationResult]] = {}
        considered: set[str] = set()
        cloned: set[str] = set()
        held: Exception | None = None
        results: list[OutputResult] = []
        for index, stage in enumerate(stages):
            _report_stage(stage, report)
            if held is not None:
                raise held
            waits: list[Future[list[tuple[str, float]]]] = []
            pushed: set[str] = set()
            pool = ThreadPoolExecutor(thread_name_prefix="relcoord-stage-wait")
            try:
                for part in _stage_parts(stage.outputs, predicted):
                    self._generate_missing(
                        part,
                        stage,
                        generated,
                        cloned,
                        generate_output=generate_output,
                        checkout_by_repository=checkout_by_repository,
                        deploy_config=deploy_config,
                        report=report,
                    )
                    # A deployment already found missing has failed the stage, so
                    # nothing more of it is pushed after that.
                    _raise_failed_wait(waits)
                    deployed = self._push_generated(
                        stage,
                        generated,
                        considered,
                        pushed,
                        checkout_by_repository=checkout_by_repository,
                        repo=repo,
                        commit=commit,
                        report=report,
                    )
                    if deployed:
                        waits.append(
                            _submit(
                                pool,
                                partial(
                                    self._await_deployments, stage, deployed, report
                                ),
                            )
                        )
                _report_unchanged_repositories(stage, pushed, report)
                if waits and index + 1 < len(stages):
                    held = self._generate_ahead(
                        stages[index + 1],
                        stage,
                        predicted,
                        generated,
                        cloned,
                        waits=waits,
                        generate_output=generate_output,
                        checkout_by_repository=checkout_by_repository,
                        deploy_config=deploy_config,
                        report=report,
                    )
                observed = [entry for wait in waits for entry in wait.result()]
            finally:
                # A wait that is still running when the stage fails is left to
                # finish on its own: it only reads the cluster, and holding the
                # failure back for it would only delay the answer.
                pool.shutdown(wait=False)
            _report_stage_verified(stage, _in_stage_order(stage, observed), report)
            results.extend(generated[output.name][0] for output in stage.outputs)
        return results

    def _generate_missing(
        self,
        outputs: Sequence[OutputSettings],
        stage: ChangeStage,
        generated: dict[str, tuple[OutputResult, GenerationResult]],
        cloned: set[str],
        *,
        generate_output: GenerateOutput,
        checkout_by_repository: Mapping[str, Path],
        deploy_config: Path,
        report: Callable[..., None],
        until: Callable[[], bool] | None = None,
    ) -> None:
        """Generate those of ``outputs`` not generated yet, a repository per task.

        A repository's outputs are committed in turn into its one checkout, and
        repositories run concurrently, as they do for a stage generated whole.
        ``until`` is asked before each output and stops a repository's generation
        once it answers true; what was generated by then is kept.
        """
        repositories = _outputs_by_repository(
            [output for output in outputs if output.name not in generated]
        )

        def generate_repository(
            repository: str, repository_outputs: Sequence[OutputSettings]
        ) -> list[tuple[str, tuple[OutputResult, GenerationResult]]]:
            checkout = checkout_by_repository[repository]
            if repository not in cloned:
                self._clone_manifests(repository, checkout, report)
            done = generate_batch(
                repository_outputs,
                checkout,
                lambda output, generation: generate_output(
                    output, stage, manifests_checkout=checkout, generation=generation
                ),
                workers=self.output_workers,
                config=deploy_config,
                local_generate=_generate_locally,
                repository=repository,
                until=until,
            )
            return [(output.name, result) for output, result in done]

        finished = _run_concurrently(
            [
                partial(generate_repository, repository, repository_outputs)
                for repository, repository_outputs in repositories
            ],
            self.max_concurrency,
        )
        cloned.update(repository for repository, _ in repositories)
        for done in finished:
            generated.update(done)

    def _push_generated(
        self,
        stage: ChangeStage,
        generated: Mapping[str, tuple[OutputResult, GenerationResult]],
        considered: set[str],
        pushed: set[str],
        *,
        checkout_by_repository: Mapping[str, Path],
        repo: str,
        commit: str,
        report: Callable[..., None],
    ) -> list[tuple[OutputSettings, GenerationResult]]:
        """Push every repository holding changes of the stage not pushed yet.

        A push sends a repository's checkout as it stands, which holds every
        output of the stage generated so far, including any generated ahead, so
        all of them are pushed and waited for together. Nothing of a later stage
        is in it yet: the next stage is generated only once this one has pushed.
        Repositories are pushed in configured order and named in ``pushed``.
        """
        deployed: list[tuple[OutputSettings, GenerationResult]] = []
        for repository, outputs in _outputs_by_repository(stage.outputs):
            fresh = [
                output
                for output in outputs
                if output.name in generated and output.name not in considered
            ]
            considered.update(output.name for output in fresh)
            changed = [
                (output, generated[output.name][1])
                for output in fresh
                if _changed(generated[output.name][1])
            ]
            if not changed:
                continue
            self._push_manifests(
                repository, checkout_by_repository[repository], repo, commit, report
            )
            pushed.add(repository)
            deployed.extend(changed)
        return deployed

    def _generate_ahead(
        self,
        stage: ChangeStage,
        waiting: ChangeStage,
        predicted: frozenset[str] | None,
        generated: dict[str, tuple[OutputResult, GenerationResult]],
        cloned: set[str],
        *,
        waits: Sequence[Future[list[tuple[str, float]]]],
        generate_output: GenerateOutput,
        checkout_by_repository: Mapping[str, Path],
        deploy_config: Path,
        report: Callable[..., None],
    ) -> Exception | None:
        """Generate ``stage`` while ``waiting``'s deployments are waited for.

        Generation stops once the wait is over, after the output in hand, and the
        stage picks up from there when it starts. A failure is returned rather
        than raised, because the stage being waited for has yet to be verified
        and is reported first.
        """

        def waited() -> bool:
            # Over once every deployment has been observed, or as soon as one has
            # failed, since a stage that fails is not followed by the next.
            return all(wait.done() for wait in waits) or any(
                wait.done() and wait.exception() is not None for wait in waits
            )

        if not stage.outputs or waited():
            return None
        report(
            "generate-ahead",
            f"generating {stage.label} while {waiting.label} is verified",
            rollout=stage.rollout,
            stage=stage.index,
            stages=stage.count,
        )
        try:
            for part in _stage_parts(stage.outputs, predicted):
                self._generate_missing(
                    part,
                    stage,
                    generated,
                    cloned,
                    generate_output=generate_output,
                    checkout_by_repository=checkout_by_repository,
                    deploy_config=deploy_config,
                    report=report,
                    until=waited,
                )
        except Exception as exc:
            # Logged as it happens, since the failure surfaces only once the
            # stage being waited for has been verified, which can be minutes on.
            logger.info(
                "generating %s ahead failed; raising it once %s is verified",
                stage.label,
                waiting.label,
                exc_info=True,
            )
            return exc
        return None

    def _connection_for(self, output: OutputSettings) -> OutputSettings | None:
        """Return the connection for an output's deployment destination.

        None where an injected detector stands in for a real cluster, which is
        how tests and callers that supply their own connection work; a
        configuration reaching detection without either is a bug rather than
        something a change request can cause, since config loading rejects it.
        """
        if output.connection_type is None:
            if self.deployment_detector is not None:
                return None
            raise DeploymentDetectionError(
                f"output {output.name} has no connection-type for deployment detection"
            )
        return output


@dataclass(frozen=True)
class OutputDiff:
    """What one configured output contributed to a manifest diff."""

    name: str
    repository: str
    directory: Path
    generated_count: int


@dataclass(frozen=True)
class RepositoryDiff:
    repository: str
    manifest_diff: ManifestDiff


@dataclass(frozen=True)
class DiffComment:
    body: str
    posted: bool
    url: str | None = None
    updated: bool = False


@dataclass(frozen=True)
class DiffResult:
    repo: str
    commit: str
    pull_request: int | None
    generated_count: int
    outputs: tuple[OutputDiff, ...]
    diffs: tuple[RepositoryDiff, ...]
    comment: DiffComment
    validations: tuple[OutputValidation, ...] = ()


@dataclass(frozen=True)
class _RepositoryDiffRun:
    """What diffing one manifests repository produced.

    The validations may still be running when the repository is done with; the
    caller waits for them once every repository is.
    """

    outputs: tuple[OutputDiff, ...]
    diff: RepositoryDiff
    validations: tuple[Future[OutputValidation], ...]
    refused: tuple[tuple[str, tuple[RawResource, ...]], ...] = ()
    """Each output that generated raw AWS or Crossplane resources, with what it generated."""


@dataclass(frozen=True)
class DiffCommentProcessor:
    """Reports what a config commit would do to the manifests repositories.

    The work is the same as :class:`ChangeProcessor` up to and including the
    manifest commit, and then stops: nothing is pushed. The commit is still made,
    in the throwaway checkout, because that is what makes the diff the one a
    change would produce, cleanups and manifest-id annotations included.

    Every configured output is generated, because which of them a commit affects
    is not something the commit says: it is what generating shows. The comment
    then reports the manifests repositories that changed, so a diff of a section
    only one cluster is built from reads as that cluster's diff rather than as a
    wall of unchanged clusters.
    """

    manifests_repository: str | None = None
    system_repository: str | None = None
    """Shared repository whose ``plugins`` directory parses non-system config."""
    outputs: Sequence[OutputSettings] = ()
    idcat: IdcatSettings | None = None
    commenter: IssueCommenter | None = None
    validator: TreeValidator | None = None
    """Validator each generated tree is reported on, absent without [validator].

    A diff gates nothing, so a failed verdict goes into the comment rather than
    into an error: what a reviewer needs is to see it before the merge that
    would be refused by :class:`ChangeProcessor`.
    """
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    """How many manifests repositories are diffed, and trees validated, at once."""
    output_workers: OutputWorkers | None = None
    """Worker processes the outputs of one repository generate on side by side."""

    def diff(
        self,
        repo: str,
        commit: str,
        config_path: str = ".deploy",
        system: bool = False,
        outputs: Sequence[str] = (),
        *,
        section: str | None = None,
        pull_request: int | None = None,
        source_repository: str | None = None,
        namespace: str | None = None,
        progress: ProgressSink = ignore_progress,
    ) -> DiffResult:
        """Generate one config commit and report its diff.

        ``source_repository`` decides, with ``system``, whether the commit may
        generate raw AWS and Crossplane resources, as it does for a change. A diff that
        generates them comments why and then fails, so the check that asked for
        it fails as the change would.
        """
        with span(
            "diff.process",
            **{
                "relcoord.repo": repo,
                "relcoord.commit": commit,
                "relcoord.pull_request": pull_request,
            },
        ):
            return self._diff(
                repo,
                commit,
                config_path,
                system,
                outputs,
                section,
                pull_request,
                namespace,
                may_generate_raw_iam_kms(
                    system=system,
                    source_repository=source_repository,
                    config_repo=repo,
                    system_repository=self.system_repository,
                ),
                progress,
            )

    def _diff(
        self,
        repo: str,
        commit: str,
        config_path: str,
        system: bool,
        outputs: Sequence[str],
        section: str | None,
        pull_request: int | None,
        role_namespace: str | None,
        raw_iam_kms_allowed: bool,
        progress: ProgressSink,
    ) -> DiffResult:
        def report(phase: str, message: str, **detail: Any) -> None:
            progress(ChangeProgress(phase=phase, message=message, detail=detail))

        workdir = Path(tempfile.mkdtemp(prefix="relcoord-diff-"))
        try:
            source_checkout = workdir / "source"
            output_settings = _resolve_output_settings(
                self.outputs, self.manifests_repository
            )
            permitted = _permitted_outputs(output_settings, outputs)
            checkout_by_repository = _checkout_paths_by_repository(workdir, permitted)
            logger.info(
                "diff step 1/6: created temporary workspace %s for repo %s "
                "at commit %s",
                workdir,
                repo,
                commit,
            )
            logger.info(
                "diff step 2/6: checking out source repo %s at commit %s "
                "(rebased onto the default branch)",
                repo,
                commit,
            )
            report(
                "source-checkout",
                f"checking out {short_repo(repo)} at {short_commit(commit)}",
                repo=repo,
                commit=commit,
            )
            try:
                with span("checkout source", **{"relcoord.repo": repo}):
                    _checkout_rebased_commit(repo, commit, source_checkout, self.idcat)
            except RebaseConflictError as exc:
                return self._rebase_required(repo, commit, pull_request, report, exc)
            with span("load deploy config"):
                deploy_config, namespace = _deploy_config_and_namespace(
                    source_checkout, repo, commit, config_path, system, role_namespace
                )
                declared = declared_targets(deploy_config)
                _check_section_selection(section, declared, self.system_repository)
                declares_targets = declared is not None
                selected_outputs = _selected_outputs(
                    permitted, declared, system, configured=output_settings
                )
            logger.info(
                "diff step 3/6: found deploy config at %s (system mode: %s, "
                "targets: %s)",
                deploy_config,
                system,
                declares_targets,
            )
            report(
                "deploy-config",
                _deploy_config_message(namespace, config_path, system),
                deploy_config=str(deploy_config),
                system=system,
                namespace=namespace,
                targets=declares_targets,
            )
            with span("use default branch plugins"):
                default_branch_plugins = _use_default_branch_plugins(
                    repo, source_checkout, deploy_config
                )
            if default_branch_plugins is not None:
                logger.info(
                    "diff step 3/6: %s changes %s; generating with the default "
                    "branch's at %s instead",
                    commit,
                    default_branch_plugins.directory,
                    default_branch_plugins.commit,
                )
                report(
                    "default-branch-plugins",
                    f"{default_branch_plugins.directory}/ differs from the default "
                    "branch; generating with the default branch's at "
                    f"{short_commit(default_branch_plugins.commit)}",
                    directory=default_branch_plugins.directory,
                    commit=default_branch_plugins.commit,
                )
            with span("fetch system plugins"):
                plugins = _system_plugins(
                    self.system_repository,
                    workdir,
                    system,
                    self.idcat,
                    report,
                    step="diff step 3/6",
                )
            if section is not None:
                selected_outputs = _section_outputs(
                    permitted,
                    section,
                    workdir / SYSTEM_CHECKOUT_DIRECTORY,
                    configured=output_settings,
                )

            # Validator requests go to a pool of their own, so a repository
            # goes on to its next output while the last one is being judged.
            with ThreadPoolExecutor(
                max_workers=self.max_concurrency
            ) as validation_pool:
                repository_runs = _run_concurrently(
                    [
                        partial(
                            self._diff_repository,
                            repository,
                            manifests_checkout,
                            _outputs_for_repository(selected_outputs, repository),
                            deploy_config=deploy_config,
                            declares_targets=declares_targets,
                            namespace=namespace,
                            plugins=plugins,
                            raw_iam_kms_allowed=raw_iam_kms_allowed,
                            validation_pool=validation_pool,
                            report=report,
                        )
                        for repository, manifests_checkout in (
                            checkout_by_repository.items()
                        )
                    ],
                    self.max_concurrency,
                )
                validations = [
                    validation.result()
                    for run in repository_runs
                    for validation in run.validations
                ]
            output_diffs = [diff for run in repository_runs for diff in run.outputs]
            repository_diffs = [run.diff for run in repository_runs]
            refused = [entry for run in repository_runs for entry in run.refused]
            total_generated = sum(diff.generated_count for diff in output_diffs)

            marker = comment_marker()
            comment_body = build_comment_body(
                _diff_sections(repository_diffs),
                full_diff_reference=FULL_DIFF_REFERENCE,
                marker=marker,
                notice=_default_branch_plugins_notice(default_branch_plugins),
                validation="\n\n".join(
                    part
                    for part in (
                        render_raw_iam_kms_refusal(refused, self.system_repository),
                        render_validation_summary(validations),
                    )
                    if part
                ),
            )
            refusal = " ".join(
                refusal_message(output, found, self.system_repository)
                for output, found in refused
            )
            try:
                with span(
                    "post diff comment", **{"relcoord.pull_request": pull_request}
                ):
                    comment = self._comment(
                        repo, pull_request, comment_body.body, marker, report
                    )
            except (CommentPostError, CredentialError) as exc:
                if not refused:
                    raise
                # A comment that could not be posted must not hide what the
                # change was refused for: the refusal is the answer either way.
                raise RawIamKmsError(
                    f"{refusal} The pull request comment saying so could not be "
                    f"posted: {exc}"
                ) from exc
            if refused:
                # The comment says why on the pull request; failing the request
                # is what fails the check that asked for it.
                raise RawIamKmsError(refusal)
            return DiffResult(
                repo=repo,
                commit=commit,
                pull_request=pull_request,
                generated_count=total_generated,
                outputs=tuple(output_diffs),
                diffs=tuple(repository_diffs),
                comment=comment,
                validations=tuple(validations),
            )
        except ChangeProcessingError:
            raise
        except Exception as exc:
            raise ChangeProcessingError(str(exc)) from exc
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _diff_repository(
        self,
        repository: str,
        manifests_checkout: Path,
        outputs: Iterable[OutputSettings],
        *,
        deploy_config: Path,
        declares_targets: bool,
        namespace: str | None,
        plugins: ExternalPlugins | None,
        raw_iam_kms_allowed: bool,
        validation_pool: ThreadPoolExecutor,
        report: Callable[..., None],
    ) -> _RepositoryDiffRun:
        """Clone one manifests repository, generate its outputs and diff it.

        The outputs share the checkout and each commits on top of the one before
        it, in configured order; with output workers they generate side by side
        first, see :func:`relcoord.output_workers.generate_batch`. Repositories
        are independent of one another and run concurrently.
        """
        output_diffs: list[OutputDiff] = []
        validations: list[Future[OutputValidation]] = []
        refused: list[tuple[str, tuple[RawResource, ...]]] = []
        logger.info(
            "diff step 4/6: checking out manifests repo %s into %s",
            repository,
            manifests_checkout,
        )
        report(
            "manifests-checkout",
            f"checking out {short_repo(repository)}",
            repository=repository,
        )
        with span("clone manifests", **{"relcoord.repository": repository}):
            _clone_repository(
                repository,
                manifests_checkout,
                self.idcat,
                purpose=f"cloning manifests repo {repository}",
                depth="1",
            )
        base_commit = _head_commit(manifests_checkout)

        generated = generate_batch(
            tuple(outputs),
            manifests_checkout,
            partial(
                self._diff_output,
                base_commit=base_commit,
                deploy_config=deploy_config,
                declares_targets=declares_targets,
                namespace=namespace,
                plugins=plugins,
                raw_iam_kms_allowed=raw_iam_kms_allowed,
                validation_pool=validation_pool,
                report=report,
            ),
            workers=self.output_workers,
            config=deploy_config,
            local_generate=_generate_locally,
            repository=repository,
        )
        for _, (output_diff, found, validation) in generated:
            output_diffs.append(output_diff)
            if found is not None:
                refused.append(found)
            if validation is not None:
                validations.append(validation)

        repository_diff = _manifests_diff(manifests_checkout, base_commit)
        if repository_diff.diff.strip():
            changed_files = _changed_file_count(repository_diff)
            files = "file" if changed_files == 1 else "files"
            logger.info(
                "diff step 6/6: manifest-builder changed %d file(s) in repo %s",
                changed_files,
                repository,
            )
            report(
                "diff",
                f"{short_repo(repository)}: {changed_files} {files} changed",
                repository=repository,
                changed=changed_files,
            )
        else:
            logger.info(
                "diff step 6/6: manifest-builder produced no changes for repo %s",
                repository,
            )
            report(
                "no-changes",
                f"no changes for {short_repo(repository)}",
                repository=repository,
            )
        return _RepositoryDiffRun(
            outputs=tuple(output_diffs),
            diff=RepositoryDiff(repository=repository, manifest_diff=repository_diff),
            validations=tuple(validations),
            refused=tuple(refused),
        )

    def _diff_output(
        self,
        output: OutputSettings,
        generation: Generation,
        *,
        base_commit: str,
        deploy_config: Path,
        declares_targets: bool,
        namespace: str | None,
        plugins: ExternalPlugins | None,
        raw_iam_kms_allowed: bool,
        validation_pool: ThreadPoolExecutor,
        report: Callable[..., None],
    ) -> tuple[
        OutputDiff,
        tuple[str, tuple[RawResource, ...]] | None,
        Future[OutputValidation] | None,
    ]:
        """Generate one output of a diff and read what it generated.

        ``generation.root`` is where the output is generated: the repository's
        checkout, or with output workers a scratch repository of the output's
        own that is gone once the batch is committed. Either way the generated
        tree is read here, before anything else commits into it, and only the
        validator request is left to the pool.
        """
        repository = output.repository
        output_path = generation.root / output.directory
        output_path.mkdir(parents=True, exist_ok=True)
        selection = _generate_selection(output, declares_targets)
        logger.info(
            "diff step 5/6: invoking manifest-builder generate("
            "output=%s, deploy_config=%s, manifests_checkout=%s, "
            "namespace=%s, plugins=%s, %s)",
            output.name,
            deploy_config,
            output_path,
            namespace,
            _plugins_log_summary(plugins),
            _selection_log_summary(selection),
        )
        report(
            "generate",
            _generating_message(output, declares_targets),
            output=output.name,
            repository=repository,
            directory=str(output.directory),
            **_selection_detail(selection),
        )
        with span(
            f"generate manifests {output.name}",
            **{"relcoord.output": output.name},
        ):
            generation_result = generation.generate(
                deploy_config,
                output_path,
                repo_root=Path("/"),
                create_commit=True,
                image=None,
                namespace=namespace,
                plugins=plugins,
                **selection,
            )
        _check_generated_namespace(
            output, output_path, namespace, _written_paths(generation_result)
        )
        generation_result = _discount_moved_objects(generation_result)
        generated = _written_paths(generation_result)
        logger.info(
            "diff step 5/6: manifest-builder generated %d file(s) for output %s",
            len(generated),
            output.name,
        )
        report(
            "generated",
            _generated_message(
                output,
                len(generated),
                _sorted_refs(generation_result.created_or_modified),
                _sorted_refs(generation_result.removed),
            ),
            output=output.name,
            repository=repository,
            generated=len(generated),
        )
        output_diff = OutputDiff(
            name=output.name,
            repository=output.repository,
            directory=output.directory,
            generated_count=len(generated),
        )
        refused: tuple[str, tuple[RawResource, ...]] | None = None
        if not raw_iam_kms_allowed:
            found = _raw_iam_kms(output, output_path, namespace, report)
            if found:
                refused = (output.name, found)
        validation: Future[OutputValidation] | None = None
        if self.validator is not None:
            validation = _submit(
                validation_pool,
                partial(
                    _validate_output_tree,
                    self.validator,
                    output,
                    read_tree(output_path),
                    report,
                    _source_files(output, generation.root, base_commit),
                ),
            )
        return output_diff, refused, validation

    def _comment(
        self,
        repo: str,
        pull_request: int | None,
        body: str,
        marker: str,
        report: Callable[..., None],
    ) -> DiffComment:
        if pull_request is None:
            logger.info(
                "diff complete: no pull request requested; not posting a manifest "
                "diff comment for repo %s",
                repo,
            )
            report(
                "no-comment",
                "no pull request to comment on; returning the diff instead",
                repo=repo,
            )
            return DiffComment(body=body, posted=False)

        commenter = (
            self.commenter
            if self.commenter is not None
            else GithubIssueCommenter(idcat=self.idcat)
        )
        logger.info(
            "diff step 6/6: posting manifest diff comment to %s pull request #%s",
            repo,
            pull_request,
        )
        report(
            "comment",
            f"commenting on {short_repo(repo)} pull request #{pull_request}",
            repo=repo,
            pull_request=pull_request,
        )
        try:
            posted = commenter.post_comment(repo, pull_request, body, marker=marker)
        except GitCredentialError as exc:
            raise CredentialError(
                "failed to obtain git credentials while posting a manifest diff "
                f"comment to {repo} pull request #{pull_request}: {exc}"
            ) from exc
        except GithubCommentError as exc:
            raise CommentPostError(str(exc)) from exc

        verb = "updated" if posted.updated else "posted"
        logger.info(
            "diff complete: %s manifest diff comment on %s pull request #%s",
            verb,
            repo,
            pull_request,
        )
        report(
            "commented",
            f"commented on {short_repo(repo)} pull request #{pull_request}",
            repo=repo,
            pull_request=pull_request,
            url=posted.url,
            updated=posted.updated,
        )
        return DiffComment(
            body=body, posted=True, url=posted.url, updated=posted.updated
        )

    def _rebase_required(
        self,
        repo: str,
        commit: str,
        pull_request: int | None,
        report: Callable[..., None],
        exc: RebaseConflictError,
    ) -> DiffResult:
        """Ask for a manual rebase instead of publishing a misleading diff.

        The comment carries the same marker an ordinary diff would, so it
        replaces any earlier diff comment on the pull request rather than
        leaving a stale, wrong diff standing next to it.
        """
        logger.info(
            "diff: %s at %s does not rebase onto its default branch: %s",
            repo,
            commit,
            exc,
        )
        report(
            "rebase-conflict",
            f"{short_repo(repo)} does not rebase cleanly onto its default branch; "
            "requesting a manual rebase",
            repo=repo,
            commit=commit,
        )
        marker = comment_marker()
        body = build_rebase_required_comment(marker=marker)
        comment = self._comment(repo, pull_request, body, marker, report)
        return DiffResult(
            repo=repo,
            commit=commit,
            pull_request=pull_request,
            generated_count=0,
            outputs=(),
            diffs=(),
            comment=comment,
        )


_submit = submit_in_context


def _generate_locally(*args: Any, **kwargs: Any) -> GenerationResult:
    """manifest-builder's generate, in relcoord's own process.

    Looked up when called rather than bound once, so that what ``generate``
    names here is what runs.
    """
    return generate(*args, **kwargs)


def _run_concurrently[T](tasks: Sequence[Callable[[], T]], max_workers: int) -> list[T]:
    """Run tasks at most ``max_workers`` at a time, returning results in order.

    Every task is let finish even when one fails, since a running generation
    cannot be interrupted, and the failure raised is then the first in task
    order rather than the first to happen, so the same failing request reports
    the same error each time. With a single task or a single worker, the tasks
    run in turn on the calling thread and stop at the first failure.
    """
    if len(tasks) <= 1 or max_workers <= 1:
        return [task() for task in tasks]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(tasks))) as pool:
        futures = [_submit(pool, task) for task in tasks]
    return [future.result() for future in futures]


def _raw_iam_kms(
    output: OutputSettings,
    output_path: Path,
    namespace: str | None,
    report: Callable[..., None],
) -> tuple[RawResource, ...]:
    """Find the raw AWS and Crossplane resources one generation published.

    Only the generation's own directories are read, so resources another owner
    already has in the output never stop this one, and a resource this change
    removes is not there to be found.
    """
    with span("check raw iam kms", **{"relcoord.output": output.name}):
        refused = find_raw_resources(generated_tree(output_path, namespace))
    if refused:
        described = ", ".join(resource.describe() for resource in refused)
        logger.warning(
            "output %s generates raw AWS or Crossplane resources: %s",
            output.name,
            described,
        )
        report(
            "raw-iam-kms-refused",
            f"{output.name}: refused raw AWS or Crossplane resources: {described}",
            output=output.name,
            resources=[
                {
                    "file": resource.file,
                    "api_version": resource.api_version,
                    "kind": resource.kind,
                    "namespace": resource.namespace,
                    "name": resource.name,
                    "unreadable": resource.unreadable,
                }
                for resource in refused
            ],
        )
    return refused


def _validate_generated_output(
    validator: TreeValidator,
    output: OutputSettings,
    manifests_checkout: Path,
    report: Callable[..., None],
) -> OutputValidation:
    """Have manifest-validator judge what one output generated.

    The tree is the output's directory as it now stands, not the files this
    commit happened to touch: the checks are about the manifests that will be
    deployed, so an output a commit left alone is validated too. Repeating that
    scan costs nothing beyond a request, because the validator keys its cache on
    the content digest of exactly this tree.

    A failure to reach a verdict is returned rather than raised, so that the
    caller decides what it means: a change refuses to push, a diff says the scan
    did not run and still reports the diff it came for.
    """
    return _validate_output_tree(
        validator, output, read_tree(manifests_checkout / output.directory), report
    )


def _validate_output_tree(
    validator: TreeValidator,
    output: OutputSettings,
    tree: Mapping[str, bytes],
    report: Callable[..., None],
    files: SourceFiles | None = None,
) -> OutputValidation:
    """Have manifest-validator judge a tree already read from an output.

    Separate from reading it so that a diff can read the tree on the thread
    generating into the checkout and wait for the verdict on another.
    """
    if not tree:
        logger.info(
            "validation: output %s generated no files; nothing to validate",
            output.name,
        )
        report(
            "no-validation",
            f"{output.name}: nothing to validate",
            output=output.name,
        )
        return OutputValidation(output=output.name, checks=output.checks)

    report(
        "validate",
        _validating_message(output, len(tree)),
        output=output.name,
        files=len(tree),
        checks=list(output.checks),
    )

    def forward(phase: str, message: str) -> None:
        report(phase, f"{output.name}: {message}", output=output.name)

    try:
        with span("validate manifests", **{"relcoord.output": output.name}):
            validation = validator.validate(tree, output.checks, progress=forward)
    except ValidationError as exc:
        logger.warning("validation of output %s did not happen: %s", output.name, exc)
        report(
            "validation-error",
            f"{output.name}: {exc}",
            output=output.name,
            error=str(exc),
        )
        return OutputValidation(
            output=output.name, checks=output.checks, error=str(exc)
        )

    logger.info(
        "validation: output %s %s (%s, %d finding(s), cached: %s)",
        output.name,
        "passed" if validation.passed else "failed",
        validation.digest,
        len(validation.failing_findings),
        validation.cached,
    )
    report(
        "validated" if validation.passed else "validation-failed",
        _validated_message(output, validation.passed, validation),
        output=output.name,
        passed=validation.passed,
        digest=validation.digest,
        cached=validation.cached,
        verdicts=validation_payloads(validation),
    )
    return OutputValidation(
        output=output.name, checks=output.checks, validation=validation, files=files
    )


def validation_payloads(validation: Validation) -> list[dict[str, Any]]:
    """Describe a validation for a progress event or an API response."""
    return [
        {
            "passed": verdict.passed,
            "tool": verdict.tool,
            "tool_version": verdict.tool_version,
            "ruleset_digest": verdict.ruleset_digest,
            "findings": [
                {
                    "rule_id": finding.rule_id,
                    "severity": finding.severity,
                    "file": finding.file,
                    "resource": finding.resource,
                    "message": finding.message,
                    "similarity_id": finding.similarity_id,
                    "accepted": finding.accepted,
                }
                for finding in verdict.findings
            ],
        }
        for verdict in validation.verdicts
    ]


def output_validation_payloads(
    validations: Sequence[OutputValidation],
) -> list[dict[str, Any]]:
    """Describe every output's validation for an API response."""
    return [
        {
            "output": result.output,
            "checks": list(result.checks),
            "error": result.error,
            "passed": (
                result.validation.passed if result.validation is not None else None
            ),
            "digest": (
                result.validation.digest if result.validation is not None else None
            ),
            "cached": (
                result.validation.cached if result.validation is not None else None
            ),
            "verdicts": (
                validation_payloads(result.validation)
                if result.validation is not None
                else []
            ),
        }
        for result in validations
    ]


def _validating_message(output: OutputSettings, files: int) -> str:
    checks = ", ".join(output.checks) if output.checks else "default checks"
    return f"validating {output.name}: {files} manifests, {checks}"


def _validated_message(
    output: OutputSettings, passed: bool, validation: Validation
) -> str:
    """Say what the verdict was, in the terms someone fixing it needs."""
    if passed:
        parts = []
        if validation.accepted_count:
            parts.append(f"{validation.accepted_count} accepted")
        reported = f", {', '.join(parts)}" if parts else ""
        cached = " (cached)" if validation.cached else ""
        return f"{output.name}: passed{reported}{cached}"
    findings = validation.failing_findings
    if not findings:
        tools = join_names(
            [verdict.tool for verdict in validation.failed_verdicts] or ["validation"]
        )
        return f"{output.name}: {tools} failed"
    shown = "; ".join(_describe_finding(f) for f in findings[:MAX_REPORTED_FINDINGS])
    remaining = len(findings) - MAX_REPORTED_FINDINGS
    listed = shown if remaining <= 0 else f"{shown} and {remaining} more"
    return f"{output.name}: failed, {listed}"


def _describe_finding(finding: Finding) -> str:
    where = f" in {finding.file}" if finding.file else ""
    return f"{finding.severity} {finding.rule_id}{where}"


def _validation_failure_message(validations: Sequence[OutputValidation]) -> str:
    """Say why a change stopped, naming the output that stopped it.

    What an earlier rollout stage already pushed stays pushed, so this reports on
    the manifests that were not pushed rather than on the change as a whole.
    """
    failed = [result for result in validations if result.failed]
    parts: list[str] = []
    for result in failed:
        if result.error is not None:
            parts.append(f"{result.output}: no verdict, {result.error}")
            continue
        validation = result.validation
        assert validation is not None
        findings = validation.failing_findings
        listed = "; ".join(
            _describe_finding(f) for f in findings[:MAX_REPORTED_FINDINGS]
        )
        remaining = len(findings) - MAX_REPORTED_FINDINGS
        if remaining > 0:
            listed = f"{listed} and {remaining} more"
        parts.append(f"{result.output}: {listed or 'failed, no findings reported'}")
    return "manifest validation failed, nothing pushed: " + "; ".join(parts)


def _resolve_output_settings(
    outputs: Sequence[OutputSettings], manifests_repository: str | None
) -> tuple[OutputSettings, ...]:
    if outputs:
        return tuple(outputs)
    if manifests_repository is None:
        raise ChangeProcessingError("at least one output must be configured")
    return (
        OutputSettings(
            name="manifests",
            repository=manifests_repository,
            directory=Path("."),
        ),
    )


def _deploy_config_and_namespace(
    source_checkout: Path,
    repo: str,
    commit: str,
    config_path: str,
    system: bool,
    role_namespace: str | None = None,
) -> tuple[Path, str | None]:
    if system:
        # System mode: config lives at the repository root and manifest-builder
        # runs as the 'system' owner (namespace=None), generating into every
        # namespace not claimed by another owner as well as cluster-scoped
        # directories.
        return source_checkout, None

    deploy_config = source_checkout / config_path
    if not deploy_config.is_dir():
        raise DeployConfigError(
            f"commit {commit} in {repo} does not contain a {config_path} directory"
        )
    return deploy_config, role_namespace or _namespace_from_repo(repo)


def _manifests_diff(manifests_checkout: Path, base_commit: str) -> ManifestDiff:
    """Diff what manifest-builder committed against the cloned commit.

    manifest-builder creates no commit when it changed nothing, in which case
    both sides of the diff are the commit the checkout was cloned at.
    """
    repo = Repo(manifests_checkout)
    try:
        base = _commit_tree(repo, ObjectID(base_commit.encode("ascii")))
        return manifest_diff(repo, base, _commit_tree(repo, repo.head()))
    finally:
        repo.close()


def _commit_tree(repo: Repo, commit: ObjectID) -> ObjectID:
    obj = repo.object_store[commit]
    if not isinstance(obj, Commit):
        raise ChangeProcessingError(f"{commit.decode()} is not a commit")
    return ObjectID(obj.tree)


def _changed_file_count(diff: ManifestDiff) -> int:
    return sum(1 for line in diff.diff.splitlines() if line.startswith("diff --git "))


def _diff_sections(diffs: Sequence[RepositoryDiff]) -> tuple[DiffSection, ...]:
    """Pair each affected repository's diff with the heading to render it under.

    A repository the commit generates no change for has nothing to show, so it
    is left out rather than headed by a line saying so: what a reviewer wants is
    the sections the change actually reaches. A comment left with a single
    repository renders without a heading at all, which is what a deployment with
    one manifests repository — the usual configuration — always gets.
    """
    changed = [entry for entry in diffs if entry.manifest_diff.diff.strip()]
    if not changed:
        return ()
    if len(changed) == 1:
        return (DiffSection(heading=None, diff=changed[0].manifest_diff),)
    return tuple(
        DiffSection(heading=entry.repository, diff=entry.manifest_diff)
        for entry in changed
    )


def _discount_moved_objects(generation_result: GenerationResult) -> GenerationResult:
    """Stop treating an object that changed file as one that was removed.

    manifest-builder reads removals from deleted files and creations from added
    ones, so an object whose definition moved between files appears as both.
    The object still exists, so waiting for it to disappear can only time out;
    it is a creation or modification and nothing else.
    """
    return replace(
        generation_result,
        removed=set(generation_result.removed)
        - set(generation_result.created_or_modified),
    )


def _written_paths(generation_result: object) -> set[Path]:
    written_paths = getattr(generation_result, "written_paths", None)
    if written_paths is None:
        return set(cast(Iterable[Path], generation_result))
    return cast(set[Path], written_paths)


def _checkout_paths_by_repository(
    workdir: Path, outputs: Sequence[OutputSettings]
) -> dict[str, Path]:
    repositories = list(dict.fromkeys(output.repository for output in outputs))
    if len(repositories) == 1:
        return {repositories[0]: workdir / "manifests"}
    return {
        repository: workdir / f"manifests-{index}"
        for index, repository in enumerate(repositories, start=1)
    }


def _outputs_for_repository(
    outputs: Sequence[OutputSettings], repository: str
) -> tuple[OutputSettings, ...]:
    return tuple(output for output in outputs if output.repository == repository)


def _outputs_by_repository(
    outputs: Sequence[OutputSettings],
) -> tuple[tuple[str, tuple[OutputSettings, ...]], ...]:
    """Group outputs by the manifests repository they are generated into.

    One checkout serves every output of a repository, and one push sends what
    they generated, so a change works a repository at a time within each stage.
    """
    repositories = list(dict.fromkeys(output.repository for output in outputs))
    return tuple(
        (repository, _outputs_for_repository(outputs, repository))
        for repository in repositories
    )


def _report_stage(stage: ChangeStage, report: Callable[..., None]) -> None:
    """Announce a rollout stage, where there is a rollout to announce it for."""
    if stage.rollout is None:
        return
    names = join_names([output.name for output in stage.outputs])
    message = f"rollout {stage.rollout}, {stage.label}: {names}"
    logger.info("change step 4/7: %s", message)
    report(
        "rollout-stage",
        message,
        rollout=stage.rollout,
        stage=stage.index,
        stages=stage.count,
        outputs=[output.name for output in stage.outputs],
    )


def _report_stage_verified(
    stage: ChangeStage,
    observed: Sequence[tuple[str, float]],
    report: Callable[..., None],
) -> None:
    message = _stage_verified_message(stage, observed)
    logger.info("change step 7/7: %s", message)
    report(
        "rollout-stage-verified",
        message,
        rollout=stage.rollout,
        stage=stage.index,
        stages=stage.count,
        outputs=[name for name, _ in observed],
    )


def _report_unchanged_repositories(
    stage: ChangeStage, pushed: set[str], report: Callable[..., None]
) -> None:
    """Say which of a stage's repositories it had nothing to push to."""
    for repository, _ in _outputs_by_repository(stage.outputs):
        if repository in pushed:
            continue
        logger.info(
            "change step 6/7: manifest-builder produced no changes for repo %s; "
            "nothing to commit or push",
            repository,
        )
        report(
            "no-changes",
            f"no changes for {short_repo(repository)}",
            repository=repository,
        )


def _changed(result: GenerationResult) -> bool:
    return bool(result.created_or_modified or result.removed)


def _stage_parts(
    outputs: Sequence[OutputSettings], predicted: frozenset[str] | None
) -> tuple[tuple[OutputSettings, ...], ...]:
    """Split a stage's outputs into what is pushed first and what follows.

    The predicted outputs come first and the others after, each in the order
    the stage configures. Without a prediction, or where it names all of a
    stage's outputs or none, the stage is one part.
    """
    if predicted is None:
        parts = (tuple(outputs),)
    else:
        parts = (
            tuple(output for output in outputs if output.name in predicted),
            tuple(output for output in outputs if output.name not in predicted),
        )
    return tuple(part for part in parts if part)


def _in_stage_order(
    stage: ChangeStage, observed: Sequence[tuple[str, float]]
) -> list[tuple[str, float]]:
    """Order a stage's observed deployments as the stage configures its outputs."""
    position = {output.name: index for index, output in enumerate(stage.outputs)}
    return sorted(observed, key=lambda entry: position[entry[0]])


def _raise_failed_wait(waits: Sequence[Future[Any]]) -> None:
    """Raise the failure of the first wait, in order, that has failed already."""
    for wait in waits:
        if wait.done() and wait.exception() is not None:
            wait.result()


def _change_stages(
    outputs: Sequence[OutputSettings],
    rollouts: Sequence[RolloutSettings],
    selected: Sequence[OutputSettings] | None = None,
) -> tuple[ChangeStage, ...]:
    """Order the outputs into the stages a change deploys them in.

    Rollouts are walked in the order they are configured, one at a time, so that
    a change deploys and verifies in an order the configuration states rather
    than one that depends on how the work happens to interleave.

    ``selected`` narrows the outputs a stage carries to the ones this change
    generates into, while a rollout's own outputs are still validated against
    everything configured: a stage naming a cluster this change does not deploy
    to is correct configuration, and leaves that stage with nothing to do.
    """
    if selected is None:
        selected = outputs
    selected_by_name = {output.name: output for output in selected}
    if not rollouts:
        return (ChangeStage(outputs=tuple(selected)),)
    by_name = {output.name: output for output in outputs}
    stages: list[ChangeStage] = []
    for rollout in rollouts:
        for index, stage in enumerate(rollout.stages, start=1):
            missing = [name for name in stage.outputs if name not in by_name]
            if missing:
                raise ChangeProcessingError(
                    f"rollout '{rollout.name}' stage {index} names unconfigured "
                    f"output(s) {', '.join(missing)}"
                )
            stages.append(
                ChangeStage(
                    # The selected output, not the configured one: a section
                    # change carries its target's variables on the former only.
                    outputs=tuple(
                        selected_by_name[name]
                        for name in stage.outputs
                        if name in selected_by_name
                    ),
                    rollout=rollout.name,
                    index=index,
                    count=len(rollout.stages),
                )
            )
    return tuple(stages)


def _permitted_outputs(
    configured: Sequence[OutputSettings], permitted: Sequence[str]
) -> tuple[OutputSettings, ...]:
    """Narrow the configured outputs to the ones this change may deploy to.

    This is the authenticated role's restriction, so it is a ceiling rather than
    a selection: a change from a restricted role cannot reach an output outside
    it however its config is written, and what the config then declares is
    selected from what is left. An empty restriction is every configured output,
    which is what a role that names none gets.
    """
    if not permitted:
        return tuple(configured)
    by_name = {output.name: output for output in configured}
    unknown = [name for name in permitted if name not in by_name]
    if unknown:
        raise ChangeProcessingError(
            f"output(s) {', '.join(unknown)} are not configured; expected one of "
            f"{', '.join(sorted(by_name))}"
        )
    return tuple(by_name[name] for name in dict.fromkeys(permitted))


def _selected_outputs(
    outputs: Sequence[OutputSettings],
    declared: tuple[str, ...] | None,
    system: bool,
    configured: Sequence[OutputSettings] | None = None,
) -> tuple[OutputSettings, ...]:
    """Return the outputs a config commit asks to be generated into.

    A config repository that declares targets names the outputs it deploys to,
    one target per output name, so relcoord generates the targets it declares
    rather than asking it for a target per configured output. An output nothing
    declares is then not work to skip: it is not work at all, and an output
    added to this service's configuration cannot break a repository that has
    never heard of it.

    A directory that declares config blocks directly has no targets to select
    with and is generated into every output, as is the system repository, which
    is where the outputs are declared in the first place.

    ``outputs`` are the ones this change may reach, which a role restricted to
    an output has already narrowed; ``configured`` is every output there is, and
    is what tells a target withheld from this caller apart from one naming no
    output at all.
    """
    if declared is None or system:
        return tuple(outputs)
    by_target = {output.target_name: output for output in outputs}
    unmatched = sorted(set(declared) - set(by_target))
    if unmatched:
        # A target matching an output the role was restricted away from is a
        # refusal, not a misconfiguration, and reads as one: the config is
        # right and this caller is not allowed to deploy it.
        withheld = sorted(
            set(unmatched) & {output.target_name for output in configured or ()}
        )
        if withheld:
            raise ChangeProcessingError(
                f"config declares target(s) {', '.join(withheld)}, which the "
                f"authenticated role is not permitted to deploy to"
            )
        raise ChangeProcessingError(
            f"config declares target(s) {', '.join(unmatched)}, which match no "
            f"configured output"
        )
    return tuple(by_target[name] for name in declared)


def _check_section_selection(
    section: str | None,
    declared: tuple[str, ...] | None,
    system_repository: str | None,
) -> None:
    """Refuse a section the request cannot be resolved with."""
    if section is None:
        return
    if system_repository is None:
        raise ChangeProcessingError(
            f"section '{section}' was requested, but no system-repository is "
            f"configured to say which outputs it is deployed to"
        )
    if declared is not None:
        # Two answers to which outputs to deploy to is one too many, and
        # picking between them would hide whichever one lost.
        raise DeployConfigError(
            f"section '{section}' was requested, but the config declares targets "
            f"of its own ({', '.join(declared)}); drop one of the two"
        )


def _section_outputs(
    outputs: Sequence[OutputSettings],
    section: str,
    system_checkout: Path,
    configured: Sequence[OutputSettings],
) -> tuple[OutputSettings, ...]:
    """Return the outputs a system repository says a section is deployed to.

    The system repository's top-level config declares the targets, one per
    output, and the sections each is built from. A repository that names the
    section it holds is therefore deployed to every target built from it, and a
    target added to the system repository later reaches it without the
    repository being told.
    """
    targets = _section_targets(system_checkout, section)
    selected = _selected_outputs(
        outputs, tuple(target.name for target in targets), False, configured=configured
    )
    # The system repository's targets carry the variables their sections are
    # rendered with, and the section's repository has none of its own, so each
    # output starts from its target's variables. What the output configures
    # itself still wins.
    variables = {target.name: target.variables for target in targets}
    return tuple(
        replace(output, vars={**variables[output.target_name], **output.vars})
        for output in selected
    )


def _section_targets(system_checkout: Path, section: str) -> tuple[Target, ...]:
    try:
        config_file = find_config_file(system_checkout)
        data = load_toml_file(config_file)
        if config_version(data, config_file) != TARGETS_VERSION:
            raise SystemRepositoryError(
                f"{config_file.name} of the system repo does not declare targets "
                f"(version = {TARGETS_VERSION}), so it cannot say which targets "
                f"section '{section}' is built into"
            )
        targets = parse_targets(data, config_file)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemRepositoryError(
            f"cannot read the targets of the system repo: {exc}"
        ) from exc
    built = tuple(target for target in targets if section in target.sections)
    if not built:
        known = sorted({name for target in targets for name in target.sections})
        raise ChangeProcessingError(
            f"no target of the system repo is built from section '{section}'; "
            f"known sections: {', '.join(known)}"
        )
    return built


@dataclass(frozen=True)
class CommitChanges:
    """What a config commit changed against its first parent.

    This is what the commit's own diff says, which is enough to order a stage's
    generation and no more: whether an output's manifests change is only known
    by generating it.
    """

    paths: frozenset[str]
    """Paths the commit added, modified or removed, relative to the repository."""
    parent_config: bytes | None
    """The top-level config file as the parent had it, or None where it had none."""


def _commit_changes(checkout: Path, config_name: str) -> CommitChanges | None:
    """Read what the checked-out commit changed against its first parent.

    None for a root commit, or one whose parent the checkout does not hold, since
    neither has anything to be compared with.
    """
    repo = Repo(checkout)
    try:
        head = repo.object_store[repo.head()]
        if not isinstance(head, Commit) or not head.parents:
            return None
        try:
            parent = repo.object_store[head.parents[0]]
        except KeyError:
            return None
        if not isinstance(parent, Commit):
            return None
        paths = frozenset(
            entry.path.decode("utf-8")
            for change in tree_changes(repo.object_store, parent.tree, head.tree)
            for entry in (change.old, change.new)
            if entry is not None and entry.path is not None
        )
        try:
            _mode, sha = tree_lookup_path(
                repo.object_store.__getitem__,
                parent.tree,
                config_name.encode("utf-8"),
            )
        except KeyError:
            return CommitChanges(paths=paths, parent_config=None)
        blob = repo.object_store[ObjectID(sha)]
        if not isinstance(blob, Blob):
            return CommitChanges(paths=paths, parent_config=None)
        return CommitChanges(paths=paths, parent_config=blob.data)
    finally:
        repo.close()


def _predicted_outputs(
    config_file: Path, changes: CommitChanges, outputs: Sequence[OutputSettings]
) -> frozenset[str] | None:
    """Name the outputs a commit's changed paths can affect, erring towards more.

    ``config_file`` is the top-level config file of a config directory at the
    root of the repository, which is where a system-mode change reads it from,
    so the changed paths are relative to the config directory too.

    A section is a directory at the top of the config directory, so a path inside
    one can only reach the targets built from it. A config file that declares
    targets declares nothing else, so a change to it reaches the targets whose
    entries changed, or every target where its version did. Any other path may
    be read by any target, and reaches them all.

    None where the config declares no targets, which leaves nothing to map the
    paths onto. The answer only orders generation: every output is still
    generated, so a path this misjudges costs time and never a deployment.
    """
    data = load_toml_file(config_file)
    if config_version(data, config_file) != TARGETS_VERSION:
        return None
    by_section: dict[str, set[str]] = {}
    for target in parse_targets(data, config_file):
        for section in target.sections:
            by_section.setdefault(section, set()).add(target.name)
    every = frozenset(output.name for output in outputs)
    affected: set[str] = set()
    for path in changes.paths:
        if path == config_file.name:
            changed = _changed_targets(changes.parent_config, data)
            if changed is None:
                return every
            affected |= changed
            continue
        section, separator, _ = path.partition("/")
        if not separator or section not in by_section:
            return every
        affected |= by_section[section]
    return frozenset(
        output.name for output in outputs if output.target_name in affected
    )


def _changed_targets(
    parent_config: bytes | None, data: dict[str, Any]
) -> set[str] | None:
    """Name the targets whose ``[[target]]`` entries differ from the parent's.

    None where anything besides the targets changed, which for a config that
    declares targets is its version, or where the parent's file cannot be read:
    either way every target may be affected.
    """
    if parent_config is None:
        return None
    try:
        parent = tomllib.loads(parent_config.decode("utf-8"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    if _without_targets(parent) != _without_targets(data):
        return None
    before = _target_tables(parent)
    after = _target_tables(data)
    if before is None or after is None:
        return None
    return {
        name
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name)
    }


def _without_targets(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key != "target"}


def _target_tables(data: dict[str, Any]) -> dict[str, Any] | None:
    """A config file's ``[[target]]`` tables by name, or None if any is malformed."""
    tables = data.get("target", [])
    if not isinstance(tables, list):
        return None
    by_name: dict[str, Any] = {}
    for table in tables:
        if not isinstance(table, dict) or not isinstance(table.get("name"), str):
            return None
        by_name[table["name"]] = table
    return by_name


def _predicted_message(
    predicted: frozenset[str], outputs: Sequence[OutputSettings]
) -> str:
    """Say what a stage's generation order will be, now the commit's paths are read."""
    if predicted == {output.name for output in outputs}:
        return (
            "this commit can affect every output, so each stage generates in its "
            "configured order"
        )
    if not predicted:
        return (
            "this commit's paths reach no output, so each stage generates in its "
            "configured order"
        )
    names = join_names([output.name for output in outputs if output.name in predicted])
    return f"expecting changes in {names}, so their stages generate them first"


def _generate_selection(
    output: OutputSettings, declares_targets: bool
) -> dict[str, Any]:
    """Return the generate() argument that picks what an output generates."""
    if declares_targets:
        return {"target": output.target_name}
    return {"vars": output.vars}


def _plugins_log_summary(plugins: ExternalPlugins | None) -> str:
    return "none" if plugins is None else plugins.source


def _selection_log_summary(selection: dict[str, Any]) -> str:
    target = selection.get("target")
    if target is not None:
        return f"target={target}"
    vars = selection["vars"]
    return f"vars={', '.join(sorted(vars)) if vars else 'none'}"


def _selection_detail(selection: dict[str, Any]) -> dict[str, Any]:
    """Report the chosen target in progress, where vars would be too much."""
    target = selection.get("target")
    return {} if target is None else {"target": target}


def _sorted_refs(
    refs: Iterable[KubernetesObjectRef],
) -> tuple[KubernetesObjectRef, ...]:
    return tuple(sorted(refs, key=_object_ref_sort_key))


def _object_ref_sort_key(ref: KubernetesObjectRef) -> tuple[str, str, str]:
    return (ref.kind, ref.namespace or "", ref.name)


def _format_ref(ref: KubernetesObjectRef) -> str:
    if ref.namespace is None:
        return f"{ref.kind}/{ref.name}"
    return f"{ref.kind}/{ref.namespace}/{ref.name}"


def object_ref_payloads(
    refs: Iterable[KubernetesObjectRef],
) -> list[dict[str, str | None]]:
    """Describe Kubernetes objects for a progress event or an API response.

    Namespace is null for cluster-scoped objects, which is how manifest-builder
    reports them and what tells the two kinds of object apart.
    """
    return [
        {"kind": ref.kind, "namespace": ref.namespace, "name": ref.name} for ref in refs
    ]


def short_repo(repo: str) -> str:
    """Name a repository the way someone talking about it would: owner/name.

    The scheme and host are the same for every repository relcoord touches, so
    they are noise in a line meant to be read. The full URL stays in the detail
    of the event and in the log.
    """
    trimmed = repo.rstrip("/").removesuffix(".git")
    path = trimmed.rpartition("://")[2]
    parts = path.split("/")
    return "/".join(parts[-2:]) if len(parts) > 1 else path


def short_commit(commit: str) -> str:
    """Abbreviate a commit to the length git itself shows."""
    return commit[:SHORT_COMMIT_LENGTH]


def join_names(names: Sequence[str]) -> str:
    """Join names as a sentence does, so a list of two reads as a pair."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _describe_ref(ref: KubernetesObjectRef) -> str:
    """Name a Kubernetes object as kubectl would talk about it."""
    if ref.namespace is None:
        return f"{ref.kind} {ref.name}"
    return f"{ref.kind} {ref.namespace}/{ref.name}"


def _describe_refs(refs: Sequence[KubernetesObjectRef]) -> str:
    """List objects, cut short where a change touched more than a reader wants.

    Every object is in the detail of the event, so the cut costs nothing but the
    line's length.
    """
    shown = ", ".join(_describe_ref(ref) for ref in refs[:MAX_REPORTED_OBJECTS])
    remaining = len(refs) - MAX_REPORTED_OBJECTS
    return shown if remaining <= 0 else f"{shown} and {remaining} more"


def _deploy_config_message(
    namespace: str | None, config_path: str, system: bool
) -> str:
    """Say what the config commit is being generated as, rather than from where.

    The directory it was found in is a path inside a temporary workspace, so what
    is worth reading is the owner the manifests are generated as: the whole
    repository as system, or one namespace from its own config directory.
    """
    if system:
        return "generating as system from the repository root"
    return f"generating for namespace {namespace} from {config_path}"


def _stage_verified_message(
    stage: ChangeStage, observed: Sequence[tuple[str, float]]
) -> str:
    """Report what a stage's gate observed, or that it had nothing to wait for."""
    if not observed:
        names = join_names([output.name for output in stage.outputs])
        return f"{stage.label} skipped: {names} unaffected"
    if len(observed) == 1:
        name, seconds = observed[0]
        return f"{stage.label} verified: {name} picked it up after {seconds:.1f}s"
    picked_up = join_names(
        [f"{name} after {seconds:.1f}s" for name, seconds in observed]
    )
    return f"{stage.label} verified: picked up by {picked_up}"


def _generating_message(output: OutputSettings, declares_targets: bool) -> str:
    """Say what is being generated, in the terms the config repository uses."""
    if not declares_targets:
        return f"generating manifests for output {output.name}"
    target = output.target_name
    if target == output.name:
        return f"generating manifests for target {target}"
    return f"generating manifests for target {target} into {output.name}"


def _generated_message(
    output: OutputSettings,
    generated: int,
    created_or_modified: Sequence[KubernetesObjectRef],
    removed: Sequence[KubernetesObjectRef],
) -> str:
    """Report what a generation changed, rather than how much it wrote.

    An output is generated in full every time, so the count of files written says
    how large the target is and not what the commit did to it. The count that
    answers the second question leads, with the first one behind it as the
    reassurance that the whole target was rendered.
    """
    if not created_or_modified and not removed:
        return f"{output.name}: none of {generated} manifests changed"
    parts = [f"{len(created_or_modified)} of {generated} manifests changed"]
    if removed:
        parts.append(f"{len(removed)} removed")
    return f"{output.name}: {', '.join(parts)}"


def _changed_objects_message(
    output: OutputSettings,
    created_or_modified: Sequence[KubernetesObjectRef],
    removed: Sequence[KubernetesObjectRef],
) -> str:
    parts = []
    if created_or_modified:
        parts.append(f"updated {_describe_refs(created_or_modified)}")
    if removed:
        parts.append(f"removed {_describe_refs(removed)}")
    return f"{output.name}: {'; '.join(parts)}"


def _cluster_name(output: OutputSettings) -> str | None:
    return output.name if output.connection_type is not None else None


def _start_deployment_detection(
    generation_result: GenerationResult,
    cluster: str,
    connection: OutputSettings | None,
    detector: DeploymentDetector | None,
) -> None:
    logger.info("starting deployment detection in cluster %s", cluster)
    thread = threading.Thread(
        target=_run_deployment_detection,
        name=f"relcoord-deployment-detection-{cluster}",
        kwargs={
            "created_or_modified": dict(generation_result.manifest_ids),
            "removed": set(generation_result.removed),
            "cluster": cluster,
            "connection": connection,
            "detector": detector,
        },
        daemon=True,
    )
    thread.start()


def _await_deployment_detection(
    generation_result: GenerationResult,
    cluster: str,
    connection: OutputSettings | None,
    detector: DeploymentDetector | None,
) -> None:
    """Wait for a deployment, raising when it does not arrive.

    This is the gate between the stages of a rollout, so unlike the background
    detection of a change without one, a failure is reported to the caller: it
    is what stops the stages after this one from being pushed.
    """
    owned_detector: KubernetesDeploymentDetector | None = None
    active_detector: DeploymentDetector
    if detector is not None:
        active_detector = detector
    else:
        if connection is None:
            raise DeploymentDetectionError(
                f"deployment detection for {cluster} has no cluster connection "
                "and no detector to observe it with"
            )
        try:
            owned_detector = KubernetesDeploymentDetector.for_output(connection)
        except Exception as exc:
            raise RolloutStageError(
                f"could not connect to cluster {connection.name} to detect the "
                f"deployment: {exc}"
            ) from exc
        active_detector = owned_detector
    logger.info("waiting for deployment in cluster %s", cluster)
    try:
        active_detector.wait_for_success(
            created_or_modified=dict(generation_result.manifest_ids),
            removed=set(generation_result.removed),
        )
    except Exception as exc:
        raise RolloutStageError(
            f"deployment in cluster {cluster} was not observed: {exc}"
        ) from exc
    else:
        logger.info("deployment detected in cluster %s", cluster)
    finally:
        if owned_detector is not None:
            owned_detector.close()


def _run_deployment_detection(
    *,
    created_or_modified: Mapping[Any, str],
    removed: set[Any],
    cluster: str,
    connection: OutputSettings | None,
    detector: DeploymentDetector | None,
) -> None:
    owned_detector: KubernetesDeploymentDetector | None = None
    if detector is None:
        if connection is None:
            logger.error(
                "deployment detection failed for %s: no cluster connection and "
                "no detector to observe it with",
                cluster,
            )
            return
        try:
            owned_detector = KubernetesDeploymentDetector.for_output(connection)
        except Exception:
            logger.exception(
                "deployment detection failed: could not connect to cluster %s",
                cluster,
            )
            return
    active_detector: DeploymentDetector | None = (
        owned_detector if owned_detector is not None else detector
    )
    if active_detector is None:
        logger.error("deployment detection failed in cluster %s: no detector", cluster)
        return
    try:
        active_detector.wait_for_success(
            created_or_modified=created_or_modified,
            removed=removed,
        )
    except Exception:
        logger.exception("deployment detection failed in cluster %s", cluster)
    else:
        logger.info("deployment detected in cluster %s", cluster)
    finally:
        if owned_detector is not None:
            owned_detector.close()


def _checkout_commit(
    source: str, commit: str, target: Path, idcat: IdcatSettings | None
) -> None:
    """Check out ``commit`` of ``source`` for a change, if it has been merged.

    A change deploys what it checks out, so only the default branch's tip or one
    of its ancestors is checked out. Anything else, including a commit only a
    pull request or another branch has, raises
    :class:`CommitNotOnDefaultBranchError` before any of it is written out.
    """
    _clone_repository(
        source,
        target,
        idcat,
        purpose=f"checking out source repo {source}",
        no_checkout=True,
    )
    _dulwich_checkout(target, _default_branch_commit(source, commit, target))


def _default_branch_commit(source: str, commit: str, checkout: Path) -> str:
    """Resolve ``commit`` in ``checkout``, refusing one off its default branch."""
    repo = Repo(checkout)
    try:
        tip = _default_branch_tip(repo, source)
        try:
            resolved = parse_commit(repo, commit).id
        except (KeyError, ValueError, AmbiguousShortId) as exc:
            raise CommitNotOnDefaultBranchError(
                f"{commit} is not a commit of {source}'s default branch: "
                "a change deploys only merged commits"
            ) from exc
        if not _is_ancestor(repo, resolved, tip):
            raise CommitNotOnDefaultBranchError(
                f"commit {resolved.decode('ascii')} is not on {source}'s default "
                "branch: a change deploys only merged commits"
            )
        return resolved.decode("ascii")
    finally:
        repo.close()


def _default_branch_tip(repo: Repo, source: str) -> ObjectID:
    """The commit the clone's remote default branch pointed at when cloned."""
    try:
        return ObjectID(repo.refs[DEFAULT_BRANCH_REF])
    except KeyError as exc:
        raise ChangeProcessingError(
            f"the clone of {source} does not say which branch is its default"
        ) from exc


def _is_ancestor(repo: Repo, ancestor: ObjectID, descendant: ObjectID) -> bool:
    """Whether ``ancestor`` is ``descendant`` or reachable from it by parents.

    A plain breadth-first walk of the history, nearest commits first, rather
    than dulwich's merge-base search, which prunes on commit timestamps: those
    are whatever a commit's author wrote, so they must not decide this.
    """
    seen: set[ObjectID] = set()
    pending: deque[ObjectID] = deque([descendant])
    while pending:
        current = pending.popleft()
        if current == ancestor:
            return True
        if current in seen:
            continue
        seen.add(current)
        obj = repo.object_store[current]
        if not isinstance(obj, Commit):
            raise ChangeProcessingError(f"{current.decode('ascii')} is not a commit")
        pending.extend(ObjectID(parent) for parent in obj.parents)
    return False


@dataclass(frozen=True)
class DefaultBranchPlugins:
    """A diff's plugins directory, replaced with the default branch's."""

    directory: str
    """The plugins directory, relative to the config repository's root."""
    commit: str
    """The default branch commit the plugins were taken from."""


def _use_default_branch_plugins(
    source: str, checkout: Path, deploy_config: Path
) -> DefaultBranchPlugins | None:
    """Generate a diff with the default branch's plugins rather than its own.

    manifest-builder imports a config directory's ``plugins`` into relcoord's
    process, and a diff renders a commit that has not been merged. So the
    commit's ``plugins`` directory beside ``deploy_config`` is replaced with the
    default branch's (removed where the default branch has none), committed on
    top of the checkout so that it stays clean for manifest-builder.
    Everything else the commit changes is still generated as it stands.

    Returns what was replaced, or None where the commit leaves the plugins as
    the default branch has them and the checkout is left alone.
    """
    try:
        relative = deploy_config.resolve().relative_to(checkout.resolve())
    except ValueError as exc:
        raise DeployConfigError(
            f"the config directory of {source} resolves outside its checkout"
        ) from exc
    directory = (relative / PLUGINS_DIRECTORY).as_posix()
    path = directory.encode("utf-8")
    repo = Repo(checkout)
    try:
        tip = _default_branch_tip(repo, source)
        head = ObjectID(repo.head())
        head_tree = _commit_tree(repo, head)
        wanted = _tree_entry(repo, _commit_tree(repo, tip), path)
        if wanted == _tree_entry(repo, head_tree, path):
            return None
        tree = commit_tree_changes(
            repo.object_store,
            head_tree,
            [(path, None, None) if wanted is None else (path, *wanted)],
        )
        pinned = Commit()
        pinned.tree = tree
        pinned.parents = [head]
        pinned.author = pinned.committer = PLUGINS_COMMIT_IDENTITY
        pinned.author_time = pinned.commit_time = int(time.time())
        pinned.author_timezone = pinned.commit_timezone = 0
        pinned.message = (
            f"Use {directory}/ from the default branch at {tip.decode('ascii')}\n"
        ).encode()
        repo.object_store.add_object(pinned)
    finally:
        repo.close()
    # Whatever the commit put there goes first: checking out writes nothing
    # through a symlink, so one in its place would stop the checkout rather
    # than be replaced.
    _remove_path(checkout / directory)
    _dulwich_checkout(checkout, pinned.id.decode("ascii"))
    return DefaultBranchPlugins(directory=directory, commit=tip.decode("ascii"))


def _remove_path(path: Path) -> None:
    """Remove ``path`` from the working tree, whether a directory, file or link."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _tree_entry(repo: Repo, tree: ObjectID, path: bytes) -> tuple[int, ObjectID] | None:
    """The mode and object at ``path`` in ``tree``, None where there is none."""
    try:
        mode, sha = tree_lookup_path(repo.object_store.__getitem__, tree, path)
    except KeyError, NotTreeError:
        return None
    return mode, ObjectID(sha)


def _default_branch_plugins_notice(plugins: DefaultBranchPlugins | None) -> str:
    """What a diff comment says when it was generated with the default branch's plugins."""
    if plugins is None:
        return ""
    return (
        f"> [!NOTE]\n"
        f"> This pull request changes `{plugins.directory}/`. Diffs are generated "
        f"with the plugins on the default branch (`{short_commit(plugins.commit)}`), "
        "so this diff does not include what the changed plugins generate. Review "
        "the plugin change itself: its effect on the manifests is first generated "
        "when it merges."
    )


def _checkout_rebased_commit(
    source: str, commit: str, target: Path, idcat: IdcatSettings | None
) -> None:
    """Check out ``commit`` rebased onto the source repo's default branch.

    GitHub rebases a pull request onto the default branch as it merges, so a
    diff is only faithful to what a merge would deploy if it is generated from
    the same rebased tree. A branch cut before a later change to the default
    branch would otherwise generate manifests missing that change, and the diff
    would read as a spurious revert of it (see PLAT-707).

    The clone keeps its full history so the rebase has a merge base to work
    from, and its ``HEAD`` still points at the default branch, so its tip is the
    rebase upstream. A rebase that does not apply cleanly raises
    :class:`RebaseConflictError`.
    """
    _clone_repository(
        source,
        target,
        idcat,
        purpose=f"checking out source repo {source}",
        no_checkout=True,
    )
    default_branch_tip = _head_commit(target)
    _dulwich_checkout(target, commit)
    _rebase_onto(target, default_branch_tip)


def _rebase_onto(target: Path, upstream: str, base: str | None = None) -> int:
    """Rebase the checkout's current branch onto ``upstream``.

    ``porcelain.rebase`` updates the branch ref but not the working tree, so the
    rebased tip is checked out afterwards. An empty result means the branch was
    already up to date and the working tree already holds the right thing.

    With ``base``, only the commits after it are replayed, onto ``upstream``.
    That is what an ``upstream`` fetched shallow needs: the checkout has none of
    its history, so where the branch left it cannot be worked out, only told.
    Returns how many commits were rebased.
    """
    try:
        if base is None:
            rebased = porcelain.rebase(str(target), upstream=upstream)
        else:
            rebased = porcelain.rebase(str(target), upstream=base, onto=upstream)
    except porcelain.Error as exc:
        raise RebaseConflictError(f"failed to rebase onto {upstream}: {exc}") from exc
    if rebased:
        _dulwich_checkout(target, rebased[-1].decode("ascii"))
    return len(rebased)


def _system_plugins(
    system_repository: str | None,
    workdir: Path,
    system: bool,
    idcat: IdcatSettings | None,
    report: Callable[..., None],
    *,
    step: str,
) -> ExternalPlugins | None:
    """Check out plugins from the system repository for a non-system request.

    System-mode config comes from a repository that carries its own plugins, so
    the configured repository is only consulted for the ordinary case where it
    does not.
    """
    if system_repository is None or system:
        return None
    plugins = _checkout_system_plugins(
        system_repository, workdir / SYSTEM_CHECKOUT_DIRECTORY, idcat
    )
    logger.info("%s: checked out plugins from %s", step, plugins.source)
    _, _, plugins_commit = plugins.source.rpartition("@")
    report(
        "system-checkout",
        f"using plugins from {short_repo(system_repository)} "
        f"at {short_commit(plugins_commit)}",
        repository=system_repository,
        source=plugins.source,
    )
    return plugins


def _checkout_system_plugins(
    repository: str, target: Path, idcat: IdcatSettings | None
) -> ExternalPlugins:
    """Check out the system repository and describe its manifest-builder plugins.

    The latest commit on the main branch is what gets used, and its hash goes
    into ``source`` so the ``Plugins from:`` line of a generated commit records
    exactly which plugins produced those manifests.
    """
    _clone_repository(
        repository,
        target,
        idcat,
        purpose=f"cloning system repo {repository}",
        depth="1",
        branch="main",
    )
    commit = _head_commit(target)
    path = target / PLUGINS_DIRECTORY
    if not path.is_dir():
        raise SystemRepositoryError(
            f"system repo {repository} at commit {commit} has no "
            f"{PLUGINS_DIRECTORY}/ directory"
        )
    return ExternalPlugins(path=path, source=f"{repository}@{commit}")


def _check_generated_namespace(
    output: OutputSettings,
    output_path: Path,
    namespace: str | None,
    written: Iterable[Path],
) -> None:
    """Refuse an output that wrote into another namespace than it was generated as.

    manifest-builder writes each file under the directory of its namespace, and
    only that namespace's directory and its owner file are diffed and committed,
    so a file under any other would be silently dropped. System mode generates
    every namespace and is not checked.
    """
    if namespace is None:
        return
    owner_file = Path("owners") / f"{namespace}.toml"
    stray: dict[str, list[str]] = {}
    for path in sorted(written):
        relative = path.relative_to(output_path)
        if (
            len(relative.parts) < 2
            or relative.parts[0] == namespace
            or relative == owner_file
        ):
            continue
        stray.setdefault(relative.parts[0], []).append(str(relative))
    if not stray:
        return
    elsewhere = "; ".join(
        f"namespace '{root}' ({', '.join(paths)})" for root, paths in stray.items()
    )
    raise NamespaceMismatchError(
        f"{output.name}: the deploy config generates into {elsewhere}, but this "
        f"change generates into namespace '{namespace}', so only files there are "
        f'deployed. Set namespace = "{namespace}" in the deploy config, or give '
        "the relcoord role this change authenticates as the namespace it should "
        "generate into."
    )


def _namespace_from_repo(repo: str) -> str:
    namespace = repo.rsplit("/", maxsplit=1)[-1]
    return namespace.removesuffix(".git")


def _credentials_for(
    source: str, idcat: IdcatSettings | None, purpose: str
) -> GitCredentials:
    try:
        return github_https_credentials(source, idcat)
    except GitCredentialError as exc:
        raise CredentialError(
            f"failed to obtain git credentials while {purpose}: {exc}"
        ) from exc


def _clone_repository(
    source: str,
    target: Path,
    idcat: IdcatSettings | None,
    *,
    purpose: str,
    depth: str | None = None,
    no_checkout: bool = False,
    branch: str | None = None,
) -> None:
    clone_output = BytesIO()

    def clone(credentials: GitCredentials) -> Repo:
        nonlocal clone_output
        # A retry reuses the same target and errstream; reset both so a failed
        # first attempt neither blocks the clone nor pollutes the error detail.
        clone_output = BytesIO()
        shutil.rmtree(target, ignore_errors=True)
        if credentials.username is None:
            return porcelain.clone(
                source,
                target,
                checkout=not no_checkout,
                depth=int(depth) if depth is not None else None,
                branch=branch,
                errstream=clone_output,
            )
        return porcelain.clone(
            source,
            target,
            checkout=not no_checkout,
            depth=int(depth) if depth is not None else None,
            branch=branch,
            errstream=clone_output,
            username=credentials.username,
            password=credentials.password or "",
        )

    repo: Repo | None = None
    try:
        repo = with_fresh_token_on_unauthorized(
            source,
            idcat,
            clone,
            credentials=lambda: _credentials_for(source, idcat, purpose),
        )
    except Exception as exc:
        _log_dulwich_output("clone", clone_output)
        raise GitTransportError(
            _dulwich_error_message(
                "clone",
                {"remote": source, "target": str(target)},
                exc,
                clone_output,
            )
        ) from exc
    else:
        _log_dulwich_output("clone", clone_output)
    finally:
        if repo is not None:
            repo.close()


def _dulwich_checkout(target: Path, commit: str) -> None:
    try:
        porcelain.reset(target, "hard", commit)
    except Exception as exc:
        raise GitTransportError(
            _dulwich_error_message(
                "checkout",
                {"target": str(target), "commit": commit},
                exc,
            )
        ) from exc


def _head_commit(repo_path: Path) -> str:
    repo = Repo(repo_path)
    try:
        return repo.head().decode("ascii")
    finally:
        repo.close()


def _source_files(
    output: OutputSettings, checkout: Path, base_commit: str
) -> SourceFiles | None:
    """Which of an output's generated files a change leaves as they were.

    The output has just been generated and committed in the checkout, on top of
    ``base_commit``, so comparing its directory between the two commits says
    which files this change wrote. Every other file reads at ``base_commit``
    exactly as generated, and a finding in it can link to its line there. Only a
    GitHub repository has such a page.

    The links are a convenience: if working them out fails, the diff goes on
    without them rather than failing over it.
    """
    web = output.repository.removesuffix(".git")
    if not web.startswith("https://github.com/"):
        return None
    directory = output.directory.as_posix().strip("/")
    if directory == ".":
        directory = ""
    try:
        repo = Repo(checkout)
        try:
            generated_tree = _directory_tree(repo, repo.head(), directory)
            if generated_tree is None:
                return None
            base_tree = _directory_tree(
                repo, ObjectID(base_commit.encode("ascii")), directory
            )
            written = {
                entry.path
                for change in tree_changes(repo.object_store, base_tree, generated_tree)
                for entry in (change.old, change.new)
                if entry is not None and entry.path is not None
            }
            generated = {
                entry.path
                for entry in iter_tree_contents(repo.object_store, generated_tree)
            }
        finally:
            repo.close()
    except Exception:
        logger.warning(
            "could not tell which files output %s left unchanged; "
            "its findings will not link to them",
            output.name,
            exc_info=True,
        )
        return None
    location = f"/{quote(directory)}" if directory else ""
    return SourceFiles(
        base_url=f"{web}/blob/{base_commit}{location}",
        unchanged=frozenset(
            path.decode("utf-8") for path in generated - written if path is not None
        ),
    )


def _directory_tree(repo: Repo, commit: ObjectID, directory: str) -> ObjectID | None:
    """The tree of ``directory`` at ``commit``, or None where it does not exist."""
    root = _commit_tree(repo, commit)
    if not directory:
        return root
    try:
        _mode, sha = tree_lookup_path(
            repo.object_store.__getitem__, root, directory.encode("utf-8")
        )
    except KeyError:
        return None
    return ObjectID(sha)


def _push_repository(
    repo_path: Path,
    remote: str,
    idcat: IdcatSettings | None,
) -> None:
    purpose = f"pushing to manifests repo {remote}"
    push_output = BytesIO()

    def push(credentials: GitCredentials) -> None:
        nonlocal push_output
        # A retry reuses the errstream; reset it so a failed first attempt does
        # not pollute the error detail of the second.
        push_output = BytesIO()
        if credentials.username is None:
            result = porcelain.push(
                repo_path,
                remote,
                errstream=push_output,
            )
        else:
            result = porcelain.push(
                repo_path,
                remote,
                errstream=push_output,
                username=credentials.username,
                password=credentials.password or "",
            )
        # dulwich writes a ref update the remote refused to its errstream and
        # returns as though the push had succeeded, so the refusal is read
        # here. Missed, the change would go on to wait for a deployment of a
        # commit the remote never took, and fail minutes later as a timeout.
        refused = {
            ref.decode("utf-8", "replace"): error
            for ref, error in (result.ref_status or {}).items()
            if error is not None
        }
        if refused:
            raise PushRefusedError(
                _dulwich_error_message(
                    "push",
                    {"source": str(repo_path), "remote": remote},
                    RuntimeError(
                        ", ".join(f"{ref}: {error}" for ref, error in refused.items())
                    ),
                )
            )

    try:
        with_fresh_token_on_unauthorized(
            remote,
            idcat,
            push,
            credentials=lambda: _credentials_for(remote, idcat, purpose),
        )
    except PushRefusedError:
        _log_dulwich_output("push", push_output)
        raise
    except porcelain.DivergedBranches as exc:
        # The branch moved since the checkout last saw it, which dulwich finds
        # before sending anything.
        _log_dulwich_output("push", push_output)
        raise PushRefusedError(
            _dulwich_error_message(
                "push",
                {"source": str(repo_path), "remote": remote},
                RuntimeError(
                    f"{remote} has moved to a commit this checkout does not have"
                ),
            )
        ) from exc
    except Exception as exc:
        _log_dulwich_output("push", push_output)
        raise GitTransportError(
            _dulwich_error_message(
                "push",
                {"source": str(repo_path), "remote": remote},
                exc,
                push_output,
            )
        ) from exc
    else:
        _log_dulwich_output("push", push_output)
        _record_pushed_commit(repo_path)


def _fetch_branch(checkout: Path, remote: str, idcat: IdcatSettings | None) -> str:
    """Fetch the tip of the checkout's branch from ``remote``, and return it.

    The tip lands in the checkout's object store, which is all a rebase onto it
    needs: nothing is checked out or merged here.

    The fetch is shallow, as the clone was. Fetched without a depth into a
    shallow repository, GitHub's response gave dulwich the refs but no commits,
    so the rebase then found no such commit (system#809, 3 Nov). The tip's
    history is not needed either: a rebase onto it replays only this change's
    own commits, and is told where they start rather than walking back to it.
    """
    purpose = f"fetching manifests repo {remote}"
    branch = _branch_ref(checkout)
    fetch_output = BytesIO()

    def fetch(credentials: GitCredentials) -> FetchPackResult:
        nonlocal fetch_output
        fetch_output = BytesIO()
        if credentials.username is None:
            return porcelain.fetch(
                str(checkout), remote, errstream=fetch_output, depth=1
            )
        return porcelain.fetch(
            str(checkout),
            remote,
            errstream=fetch_output,
            depth=1,
            username=credentials.username,
            password=credentials.password or "",
        )

    try:
        result = with_fresh_token_on_unauthorized(
            remote,
            idcat,
            fetch,
            credentials=lambda: _credentials_for(remote, idcat, purpose),
        )
    except Exception as exc:
        _log_dulwich_output("fetch", fetch_output)
        raise GitTransportError(
            _dulwich_error_message(
                "fetch",
                {"remote": remote, "target": str(checkout)},
                exc,
                fetch_output,
            )
        ) from exc
    _log_dulwich_output("fetch", fetch_output)
    upstream = (result.refs or {}).get(branch)
    if upstream is None:
        raise GitTransportError(
            f"{remote} has no {branch.decode('utf-8', 'replace')} to push onto"
        )
    return upstream.decode("ascii")


def _branch_ref(checkout: Path) -> bytes:
    """The ref the checkout's HEAD points at, which is what a push updates."""
    repo = Repo(checkout)
    try:
        refs, _ = repo.refs.follow(HEADREF)
    finally:
        repo.close()
    return refs[-1]


def _tracking_ref(repo: Repo) -> Ref:
    """The remote-tracking ref of the checkout's branch, as a clone sets it up."""
    refs, _ = repo.refs.follow(HEADREF)
    return Ref(b"refs/remotes/origin/" + refs[-1].removeprefix(b"refs/heads/"))


def _pushed_commit(checkout: Path) -> str:
    """The commit the remote's branch is known to point at.

    The clone sets the remote-tracking ref to the commit it cloned, and each
    push, and each rebase onto a branch that moved, moves it on. The commits
    after it are therefore the ones this change has yet to get onto the remote.
    """
    repo = Repo(checkout)
    try:
        return repo.refs[_tracking_ref(repo)].decode("ascii")
    finally:
        repo.close()


def _record_pushed_commit(checkout: Path, commit: str | None = None) -> None:
    """Note that the remote's branch now points at ``commit``, by default HEAD."""
    repo = Repo(checkout)
    try:
        repo.refs[_tracking_ref(repo)] = (
            repo.head() if commit is None else ObjectID(commit.encode("ascii"))
        )
    finally:
        repo.close()


def _dulwich_error_message(
    action: str,
    params: dict[str, str],
    exc: Exception,
    errstream: BytesIO | None = None,
) -> str:
    stderr = ""
    if errstream is not None:
        stderr = errstream.getvalue().decode(errors="replace").strip()
    detail = stderr or str(exc).strip() or _exception_label(exc)
    described = ", ".join(f"{key}={value}" for key, value in params.items())
    return f"dulwich {action} failed ({described}): {detail}"


def _exception_label(exc: Exception) -> str:
    """Return a readable name for an exception that carries no message.

    Some dulwich errors (for example NotGitRepository, raised when a repository
    is missing, private, or otherwise inaccessible) have an empty string
    representation, which would otherwise produce a blank error detail.
    """
    module = type(exc).__module__
    qualname = type(exc).__qualname__
    if module and module != "builtins":
        return f"{module}.{qualname}"
    return qualname


def _log_dulwich_output(operation: str, errstream: BytesIO) -> None:
    stderr = errstream.getvalue().decode(errors="replace").strip()
    if stderr:
        logger.debug("dulwich %s stderr: %s", operation, stderr)
