# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2026 PortSwigger Ltd
"""A change deploys only merged commits, and a diff runs only merged plugins.

These run against git repositories on disk, cloned the way relcoord clones
GitHub, and the plugin tests run manifest-builder for real: a plugin a pull
request brings fails the generation outright if it is ever imported.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path
from stat import S_IFLNK

import pytest
from dulwich import porcelain
from dulwich.object_store import commit_tree_changes
from dulwich.objects import Blob, Commit, ObjectID, Tree
from dulwich.refs import HEADREF
from dulwich.refs import Ref as GitRef
from dulwich.repo import Repo
from starlette.testclient import TestClient

from relcoord import change
from relcoord.app import NoopTokenValidator, create_app
from relcoord.change import (
    ChangeProcessor,
    ChangeProgress,
    CommitNotOnDefaultBranchError,
    DeployConfigError,
    DiffCommentProcessor,
)
from relcoord.config import OutputSettings
from relcoord.in_memory_store import InMemoryImageInfoStore

AUTHOR = b"Test <test@example.com>"
MAIN = GitRef(b"refs/heads/main")

SYSTEM_CONFIG = '[[copy]]\nname = "app"\nnamespace = "app"\nsource = "manifests"\n'
CONFIG_MAP = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: settings\n"
    "data:\n  colour: {colour}\n"
)
# A plugin module that contributes nothing, as the default branch's stand-in.
MERGED_PLUGIN = '"""A plugin already on the default branch."""\n'
# What a pull request's plugin must never get to do inside relcoord.
UNMERGED_PLUGIN = 'raise RuntimeError("an unmerged plugin was imported")\n'


def _commit_all(
    path: Path,
    files: Mapping[str, str],
    message: bytes,
    *,
    remove: Sequence[str] = (),
) -> bytes:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    repo = Repo(str(path))
    try:
        if remove:
            porcelain.remove(repo, [str(path / name) for name in remove])
        if files:
            porcelain.add(repo, [str(path / name) for name in files])
        return porcelain.commit(repo, message=message, author=AUTHOR, committer=AUTHOR)
    finally:
        repo.close()


def _branch_off(path: Path, files: Mapping[str, str]) -> str:
    """Commit ``files`` on a branch of their own, leaving the default branch checked out.

    Returns the branch's commit, which the default branch does not have.
    """
    repo = Repo(str(path))
    try:
        (_, default_ref), _ = repo.refs.follow(HEADREF)
        default_tip = repo.refs[default_ref]
        porcelain.branch_create(repo, b"feature")
        porcelain.update_head(repo, b"refs/heads/feature")
    finally:
        repo.close()
    feature = _commit_all(path, files, b"feature change")
    repo = Repo(str(path))
    try:
        porcelain.update_head(repo, default_ref)
        porcelain.reset(repo, "hard", default_tip)
    finally:
        repo.close()
    return feature.decode("ascii")


def _branch_with_symlink(path: Path, name: str, link_target: str) -> str:
    """Commit, on a branch of its own, ``name`` replaced by a symlink to ``link_target``.

    Written as git objects, since adding a symlink to a directory from the
    working tree adds what it points at instead.
    """
    repo = Repo(str(path))
    try:
        head = repo.head()
        parent = repo[head]
        assert isinstance(parent, Commit)
        link = Blob.from_string(link_target.encode())
        repo.object_store.add_object(link)
        tree = commit_tree_changes(
            repo.object_store, parent.tree, [(name.encode(), S_IFLNK, link.id)]
        )
        commit = Commit()
        commit.tree = tree
        commit.parents = [head]
        commit.author = commit.committer = AUTHOR
        commit.author_time = commit.commit_time = int(time.time())
        commit.author_timezone = commit.commit_timezone = 0
        commit.message = b"plugins become a symlink"
        repo.object_store.add_object(commit)
        repo.refs[GitRef(b"refs/heads/feature")] = commit.id
        return commit.id.decode("ascii")
    finally:
        repo.close()


def _source(tmp_path: Path, files: Mapping[str, str]) -> Path:
    path = tmp_path / "source"
    porcelain.init(str(path)).close()
    _commit_all(path, files, b"base")
    return path


def _system_source(tmp_path: Path) -> Path:
    return _source(
        tmp_path,
        {
            "config.toml": SYSTEM_CONFIG,
            "manifests/settings.yaml": CONFIG_MAP.format(colour="blue"),
            "plugins/merged.py": MERGED_PLUGIN,
        },
    )


def _tip(path: Path) -> str:
    repo = Repo(str(path))
    try:
        return repo.head().decode("ascii")
    finally:
        repo.close()


def _manifests_remote(tmp_path: Path) -> Path:
    """A bare manifests repository standing in for GitHub, with main checked out."""
    remote = tmp_path / "manifests.git"
    porcelain.init(str(remote), bare=True).close()
    seed = tmp_path / "seed"
    porcelain.init(str(seed)).close()
    _commit_all(seed, {"README.md": "manifests\n"}, b"seed")
    repo = Repo(str(seed))
    try:
        (_, branch), _ = repo.refs.follow(HEADREF)
    finally:
        repo.close()
    porcelain.push(
        str(seed), str(remote), branch + b":refs/heads/main", errstream=BytesIO()
    )
    repo = Repo(str(remote))
    try:
        repo.refs.set_symbolic_ref(HEADREF, MAIN)
    finally:
        repo.close()
    return remote


def _clean(checkout: Path) -> bool:
    status = porcelain.status(str(checkout))
    return (
        not status.untracked
        and not status.unstaged
        and all(not paths for paths in status.staged.values())
    )


# A change deploys only what its default branch has


def test_a_change_checks_out_the_default_branch_tip(tmp_path: Path) -> None:
    source = _source(tmp_path, {"a.txt": "a\n"})
    checkout = tmp_path / "checkout"

    change._checkout_commit(str(source), _tip(source), checkout, None)

    assert (checkout / "a.txt").read_text() == "a\n"


def test_a_change_checks_out_an_earlier_default_branch_commit(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path, {"a.txt": "a\n"})
    earlier = _tip(source)
    _commit_all(source, {"b.txt": "b\n"}, b"later")
    checkout = tmp_path / "checkout"

    change._checkout_commit(str(source), earlier, checkout, None)

    assert (checkout / "a.txt").read_text() == "a\n"
    assert not (checkout / "b.txt").exists()


def test_a_change_refuses_a_commit_only_another_branch_has(tmp_path: Path) -> None:
    source = _source(tmp_path, {"a.txt": "a\n"})
    feature = _branch_off(source, {"feature-only.txt": "feature\n"})
    checkout = tmp_path / "checkout"

    with pytest.raises(CommitNotOnDefaultBranchError) as raised:
        change._checkout_commit(str(source), feature, checkout, None)

    assert feature in str(raised.value)
    assert "default branch" in str(raised.value)
    # Refused before any of it was written out.
    assert not (checkout / "feature-only.txt").exists()
    assert not (checkout / "a.txt").exists()


def test_a_change_refuses_a_commit_the_repository_does_not_have(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path, {"a.txt": "a\n"})

    with pytest.raises(CommitNotOnDefaultBranchError):
        change._checkout_commit(str(source), "0" * 40, tmp_path / "checkout", None)


def test_a_change_of_an_unmerged_commit_generates_and_pushes_nothing(
    tmp_path: Path,
) -> None:
    source = _system_source(tmp_path)
    feature = _branch_off(source, {"plugins/merged.py": UNMERGED_PLUGIN})
    remote = _manifests_remote(tmp_path)
    events: list[ChangeProgress] = []

    with pytest.raises(CommitNotOnDefaultBranchError):
        ChangeProcessor(
            outputs=[
                OutputSettings(
                    name="fe-dev", repository=str(remote), directory=Path("fe-dev")
                )
            ]
        ).process(str(source), feature, None, system=True, progress=events.append)

    assert [event.phase for event in events] == ["source-checkout"]


def _store_commit(
    repo: Repo, parents: Sequence[ObjectID], commit_time: int, message: bytes
) -> ObjectID:
    tree = Tree()
    repo.object_store.add_object(tree)
    commit = Commit()
    commit.tree = tree.id
    commit.parents = list(parents)
    commit.author = commit.committer = AUTHOR
    commit.author_time = commit.commit_time = commit_time
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = message
    repo.object_store.add_object(commit)
    return ObjectID(commit.id)


def test_ancestry_is_walked_rather_than_judged_by_commit_timestamps(
    tmp_path: Path,
) -> None:
    repo = Repo.init(str(tmp_path / "repo"), mkdir=True)
    try:
        now = int(time.time())
        # Timestamps are whatever a commit's author wrote: a commit may claim to
        # be older than its parent, or newer than everything else.
        base = _store_commit(repo, [], now, b"base")
        merged = _store_commit(repo, [base], now - 10_000, b"backdated")
        tip = _store_commit(repo, [merged], now + 10_000, b"tip")
        unmerged = _store_commit(repo, [base], now + 99_999, b"elsewhere")

        assert change._is_ancestor(repo, base, tip)
        assert change._is_ancestor(repo, merged, tip)
        assert change._is_ancestor(repo, tip, tip)
        assert not change._is_ancestor(repo, unmerged, tip)
        assert not change._is_ancestor(repo, tip, merged)
    finally:
        repo.close()


def test_a_change_refused_for_its_commit_answers_forbidden() -> None:
    class Refusing:
        def process(self, repo: str, commit: str, *args: object, **kwargs: object):
            raise CommitNotOnDefaultBranchError(
                f"commit {commit} is not on {repo}'s default branch"
            )

    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            token_validator=NoopTokenValidator(),
            change_processor=Refusing(),
        )
    )

    response = client.post(
        "/v1/change", json={"config_repo": "acme/api", "commit": "abc123"}
    )

    assert response.status_code == 403
    assert response.json()["error"] == "commit_not_on_default_branch"


# A diff runs only the default branch's plugins


def _rebased_checkout(tmp_path: Path, source: Path, commit: str) -> Path:
    checkout = tmp_path / "checkout"
    change._checkout_rebased_commit(str(source), commit, checkout, None)
    return checkout


def test_a_diff_replaces_the_plugins_a_pull_request_changes(tmp_path: Path) -> None:
    source = _system_source(tmp_path)
    default_tip = _tip(source)
    feature = _branch_off(
        source,
        {
            "plugins/merged.py": UNMERGED_PLUGIN,
            "plugins/added.py": UNMERGED_PLUGIN,
            "manifests/settings.yaml": CONFIG_MAP.format(colour="green"),
        },
    )
    checkout = _rebased_checkout(tmp_path, source, feature)

    used = change._use_default_branch_plugins(str(source), checkout, checkout)

    assert used == change.DefaultBranchPlugins(directory="plugins", commit=default_tip)
    assert sorted(path.name for path in (checkout / "plugins").iterdir()) == [
        "merged.py"
    ]
    assert (checkout / "plugins/merged.py").read_text() == MERGED_PLUGIN
    # Everything else the pull request changes is still what is generated.
    assert "green" in (checkout / "manifests/settings.yaml").read_text()
    # manifest-builder refuses to commit from a config checkout with changes.
    assert _clean(checkout)


def test_a_diff_removes_plugins_the_default_branch_does_not_have(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path, {".deploy/config.toml": SYSTEM_CONFIG})
    feature = _branch_off(source, {".deploy/plugins/added.py": UNMERGED_PLUGIN})
    checkout = _rebased_checkout(tmp_path, source, feature)

    used = change._use_default_branch_plugins(
        str(source), checkout, checkout / ".deploy"
    )

    assert used is not None
    assert used.directory == ".deploy/plugins"
    assert not (checkout / ".deploy/plugins").exists()
    assert (checkout / ".deploy/config.toml").exists()
    assert _clean(checkout)


def test_a_diff_replaces_plugins_a_pull_request_turns_into_a_symlink(
    tmp_path: Path,
) -> None:
    source = _source(
        tmp_path,
        {
            "config.toml": SYSTEM_CONFIG,
            "plugins/merged.py": MERGED_PLUGIN,
            "elsewhere/added.py": UNMERGED_PLUGIN,
        },
    )
    feature = _branch_with_symlink(source, "plugins", "elsewhere")
    # dulwich will not rebase a directory into a symlink, which a diff answers by
    # asking for a manual rebase; checked out as it stands, it is this.
    checkout = tmp_path / "checkout"
    change._clone_repository(
        str(source), checkout, None, purpose="test", no_checkout=True
    )
    change._dulwich_checkout(checkout, feature)
    assert (checkout / "plugins").is_symlink()

    used = change._use_default_branch_plugins(str(source), checkout, checkout)

    assert used is not None
    assert not (checkout / "plugins").is_symlink()
    assert sorted(path.name for path in (checkout / "plugins").iterdir()) == [
        "merged.py"
    ]
    assert _clean(checkout)


def test_a_diff_leaves_plugins_a_pull_request_does_not_change(
    tmp_path: Path,
) -> None:
    source = _system_source(tmp_path)
    feature = _branch_off(
        source, {"manifests/settings.yaml": CONFIG_MAP.format(colour="green")}
    )
    checkout = _rebased_checkout(tmp_path, source, feature)
    head = _tip(checkout)

    assert change._use_default_branch_plugins(str(source), checkout, checkout) is None
    assert _tip(checkout) == head


def test_a_config_directory_outside_its_checkout_is_refused(tmp_path: Path) -> None:
    source = _system_source(tmp_path)
    checkout = _rebased_checkout(tmp_path, source, _tip(source))
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(DeployConfigError):
        change._use_default_branch_plugins(str(source), checkout, outside)


def test_a_system_diff_generates_with_the_default_branchs_plugins(
    tmp_path: Path,
) -> None:
    source = _system_source(tmp_path)
    default_tip = _tip(source)
    feature = _branch_off(
        source,
        {
            "plugins/merged.py": UNMERGED_PLUGIN,
            "plugins/added.py": UNMERGED_PLUGIN,
            "manifests/settings.yaml": CONFIG_MAP.format(colour="green"),
        },
    )
    remote = _manifests_remote(tmp_path)
    events: list[ChangeProgress] = []

    result = DiffCommentProcessor(
        outputs=[
            OutputSettings(
                name="fe-dev", repository=str(remote), directory=Path("fe-dev")
            )
        ]
    ).diff(str(source), feature, system=True, progress=events.append)

    body = result.comment.body
    assert "colour: green" in body
    assert "changes `plugins/`" in body
    assert f"`{default_tip[:7]}`" in body
    assert body.index("changes `plugins/`") < body.index("diff --git")
    [used] = [event for event in events if event.phase == "default-branch-plugins"]
    assert used.detail == {"directory": "plugins", "commit": default_tip}


def test_a_diff_that_leaves_plugins_alone_says_nothing_about_them(
    tmp_path: Path,
) -> None:
    source = _system_source(tmp_path)
    feature = _branch_off(
        source, {"manifests/settings.yaml": CONFIG_MAP.format(colour="green")}
    )
    remote = _manifests_remote(tmp_path)
    events: list[ChangeProgress] = []

    result = DiffCommentProcessor(
        outputs=[
            OutputSettings(
                name="fe-dev", repository=str(remote), directory=Path("fe-dev")
            )
        ]
    ).diff(str(source), feature, system=True, progress=events.append)

    assert "colour: green" in result.comment.body
    assert "plugins/" not in result.comment.body
    assert "default-branch-plugins" not in [event.phase for event in events]
