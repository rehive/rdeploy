"""Tests for `rdeploy release` (rdeploy.release)."""
import os
import subprocess
from datetime import datetime, timezone

import pytest
from invoke import Context

from rdeploy import release
from rdeploy.gitops import GitopsSettings
from rdeploy.main import build_namespace
from rdeploy.release import ReleaseError

NOW = datetime(2026, 12, 3, 9, 30, tzinfo=timezone.utc)


class TestTags:
    @pytest.mark.parametrize('tag, parsed', [
        ('v1.20261203.0', (1, 20261203, 0)),
        ('v1.20261203.12', (1, 20261203, 12)),
        ('v2.20270101.3', (2, 20270101, 3)),
    ])
    def test_parse(self, tag, parsed):
        assert release.parse_tag(tag) == parsed

    @pytest.mark.parametrize('tag', [
        'v1.2.3', 'v2026.0105.0', 'v1.20261203.01', '1.20261203.0', 'v1.20261203.0-rc.1',
        'v01.20261203.0', 'flux-v1',
    ])
    def test_other_tags_are_not_releases(self, tag):
        assert release.parse_tag(tag) is None

    def test_release_tags_sort_by_version(self):
        tags = ['v1.20261202.10', 'v0.2.3', 'v1.20261202.2', 'v1.20261130.0']
        assert release.release_tags(tags) == ['v1.20261130.0', 'v1.20261202.2', 'v1.20261202.10']

    def test_first_tag_of_the_day(self):
        assert release.next_tag(['v1.20261202.5'], now=NOW) == 'v1.20261203.0'

    def test_next_tag_same_day(self):
        assert release.next_tag(['v1.20261203.0', 'v1.20261203.1'], now=NOW) == 'v1.20261203.2'

    def test_no_tags_yet(self):
        assert release.next_tag([], now=NOW) == 'v1.20261203.0'

    def test_stays_above_a_tag_dated_later(self):
        # A tag made where it was already tomorrow in UTC terms.
        assert release.next_tag(['v1.20261204.0'], now=NOW) == 'v1.20261204.1'

    def test_major(self):
        assert release.next_tag(['v1.20261203.0'], major=2, now=NOW) == 'v2.20261203.0'

    def test_refuses_a_lower_major(self):
        with pytest.raises(ReleaseError):
            release.next_tag(['v2.20261203.0'], major=1, now=NOW)

    def test_higher_tags(self):
        tags = ['v1.20261202.0', 'v9.9.9', '99.0.0', '2', 'v2.0.0-rc.1', '0.5.0', 'v1.2.3', 'flux-v1', 'v01.0.0']
        assert release.higher_tags(tags, 'v1.20261203.0') == ['2', '99.0.0', 'v9.9.9']


# A real config repo: a bare origin and a clone of it.
######################################################
def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE).stdout.strip()


@pytest.fixture
def origin(tmp_path, monkeypatch):
    for key, value in {'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                       'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                       'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}.items():
        monkeypatch.setenv(key, value)
    bare = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '--quiet', '--bare', '--initial-branch=main', str(bare))
    work = tmp_path / 'work'
    _git(tmp_path, 'clone', '--quiet', str(bare), str(work))
    monkeypatch.setenv('RDEPLOY_GITOPS_REPO_URL', str(bare))
    monkeypatch.setattr(release, '_sign_args', lambda: [])
    return work


def commit(work, message):
    _git(work, 'commit', '--quiet', '--allow-empty', '-m', message)
    _git(work, 'push', '--quiet', 'origin', 'HEAD:main')
    return _git(work, 'rev-parse', 'HEAD')


def tag(work, name, sha):
    _git(work, 'tag', name, sha)
    _git(work, 'push', '--quiet', 'origin', 'refs/tags/' + name)


def remote_tags(work):
    _git(work, 'fetch', '--quiet', '--tags', '--force', 'origin')
    return {t: _git(work, 'rev-list', '-n', '1', t) for t in _git(work, 'tag').split()}


@pytest.fixture
def settings():
    return GitopsSettings('production', {
        'project_name': 'example-service', 'gitops_repo': 'my-org/gitops-production',
        'namespace': 'example-service'})


class TestRelease:
    def test_tags_the_branch_head(self, origin, settings):
        first = commit(origin, 'first')
        tag(origin, 'v1.20261202.0', first)
        second = commit(origin, 'second change')
        plan = release.make_release(settings, yes=True, now=NOW)
        assert plan['tag'] == 'v1.20261203.0'
        assert plan['log'][0].endswith('second change')
        assert remote_tags(origin)['v1.20261203.0'] == second

    def test_first_release(self, origin, settings):
        head = commit(origin, 'only')
        release.make_release(settings, yes=True, now=NOW)
        assert remote_tags(origin)['v1.20261203.0'] == head

    def test_nothing_new(self, origin, settings):
        tag(origin, 'v1.20261202.0', commit(origin, 'first'))
        with pytest.raises(ReleaseError, match='Nothing new'):
            release.make_release(settings, yes=True, now=NOW)

    def test_dry_run_tags_nothing(self, origin, settings):
        tag(origin, 'v1.20261202.0', commit(origin, 'first'))
        commit(origin, 'second')
        release.make_release(settings, dry_run=True, now=NOW)
        assert set(remote_tags(origin)) == {'v1.20261202.0'}

    def test_ignores_other_tags_but_warns(self, origin, settings, capsys):
        first = commit(origin, 'first')
        tag(origin, 'v1.20261202.0', first)
        tag(origin, 'v9.9.9', commit(origin, 'second'))
        plan = release.make_release(settings, yes=True, now=NOW)
        assert plan['current'] == 'v1.20261202.0'
        assert plan['tag'] == 'v1.20261203.0'
        assert plan['higher'] == ['v9.9.9']
        assert 'Warning: v9.9.9 sort above v1.20261203.0' in capsys.readouterr().out


class TestRollback:
    def test_tags_the_previous_release(self, origin, settings):
        first = commit(origin, 'first')
        tag(origin, 'v1.20261202.0', first)
        tag(origin, 'v1.20261202.1', commit(origin, 'bad change'))
        plan = release.make_release(settings, rollback=True, yes=True, now=NOW)
        assert plan['back_to'] == 'v1.20261202.0'
        assert plan['log'][0].endswith('bad change')
        tags = remote_tags(origin)
        assert tags['v1.20261203.0'] == first
        assert tags['v1.20261202.1'] != first   # nothing moved

    def test_twice_goes_further_back(self, origin, settings):
        a = commit(origin, 'a')
        tag(origin, 'v1.20261202.0', a)
        b = commit(origin, 'b')
        tag(origin, 'v1.20261202.1', b)
        tag(origin, 'v1.20261202.2', commit(origin, 'c'))
        tag(origin, 'v1.20261202.3', b)   # first rollback, to b
        plan = release.make_release(settings, rollback=True, yes=True, now=NOW)
        assert plan['back_to'] == 'v1.20261202.0'
        assert remote_tags(origin)['v1.20261203.0'] == a

    def test_to(self, origin, settings):
        a = commit(origin, 'a')
        tag(origin, 'v1.20261202.0', a)
        tag(origin, 'v1.20261202.1', commit(origin, 'b'))
        tag(origin, 'v1.20261202.2', commit(origin, 'c'))
        release.make_release(settings, rollback=True, to='v1.20261202.0', yes=True, now=NOW)
        assert remote_tags(origin)['v1.20261203.0'] == a

    def test_to_must_be_older(self, origin, settings):
        a = commit(origin, 'a')
        tag(origin, 'v1.20261202.0', a)
        tag(origin, 'v1.20261202.1', commit(origin, 'b'))
        tag(origin, 'v1.20261202.2', a)   # rolled back to a
        with pytest.raises(ReleaseError, match="isn't older than the release running now"):
            release.make_release(settings, rollback=True, to='v1.20261202.1', yes=True, now=NOW)

    def test_to_must_be_a_release_tag(self, origin, settings):
        tag(origin, 'v1.20261202.0', commit(origin, 'a'))
        with pytest.raises(ReleaseError, match="isn't a release tag"):
            release.make_release(settings, rollback=True, to='v1.2.3', yes=True, now=NOW)

    def test_nothing_to_roll_back_to(self, origin, settings):
        tag(origin, 'v1.20261202.0', commit(origin, 'a'))
        with pytest.raises(ReleaseError, match='No earlier release'):
            release.make_release(settings, rollback=True, yes=True, now=NOW)

    def test_to_without_rollback(self, origin, settings):
        tag(origin, 'v1.20261202.0', commit(origin, 'a'))
        commit(origin, 'b')
        with pytest.raises(ReleaseError, match='--to only goes with --rollback'):
            release.make_release(settings, to='v1.20261202.0', yes=True, now=NOW)


class TestCli:
    def test_release_is_a_command(self):
        assert 'release' in build_namespace().collections

    def test_refuses_a_direct_push_config(self, tmp_path, monkeypatch):
        (tmp_path / 'rdeploy.yaml').write_text(
            "version: '3'\nconfigs:\n  staging:\n    project_name: s\n"
            "    gitops_repo: my-org/gitops-staging\n")
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit, match='no release tags'):
            release.release(Context(), 'staging')
