"""Tests for `rdeploy release` (rdeploy.release)."""
import os
import re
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


class FakeGithub:
    """Stands in for `gh api graphql`: the pull requests GitHub links to each commit."""

    def __init__(self):
        self.prs = {}   # sha -> [pull request]
        self.error = None
        self.calls = []

    def __call__(self, query, variables):
        self.calls.append((query, variables))
        if self.error:
            raise release.GithubError(self.error)
        return {'repository': {
            key: {'associatedPullRequests': {'nodes': self.prs.get(sha, [])}}
            for key, sha in variables.items() if re.fullmatch(r'c[0-9]+', key)}}

    def merged(self, sha, number, title, **kwargs):
        self.prs.setdefault(sha, []).append(pull_request(number, title, sha, **kwargs))


HEAD = 'f' * 40      # the pull request's last commit, the one that was merged
EARLIER = 'e' * 40   # an earlier commit on it


def review(login, state='APPROVED', commit=HEAD, kind='User'):
    return {'state': state, 'author': {'__typename': kind, 'login': login}, 'commit': {'oid': commit}}


def pull_request(number, title, merge_commit, approved_by=(), reviews=None, base='main',
                 merged_by=('User', 'dev'), author='dev'):
    return {
        'number': number, 'title': title, 'mergedAt': '2026-12-02T10:00:00Z',
        'baseRefName': base, 'headRefOid': HEAD, 'author': {'login': author},
        'mergedBy': {'__typename': merged_by[0], 'login': merged_by[1]},
        'mergeCommit': {'oid': merge_commit},
        'reviews': {'nodes': reviews if reviews is not None else [review(a) for a in approved_by]},
    }


BOT = ('Bot', 'release-bot')


@pytest.fixture
def github(monkeypatch):
    fake = FakeGithub()
    monkeypatch.setattr(release, '_gh_graphql', fake)
    return fake


@pytest.fixture
def origin(tmp_path, monkeypatch, github):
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


def commit(work, message, files=None):
    for path, text in (files or {}).items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text)
        _git(work, 'add', path)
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
        assert plan['commits'] == [(second, 'second change')]
        assert remote_tags(origin)['v1.20261203.0'] == second

    def test_first_release(self, origin, settings, github):
        head = commit(origin, 'only')
        github.merged(head, 1, 'First', approved_by=['alice'])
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
        assert plan['commits'][0][1] == 'bad change'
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


# The review check
##################
VALUES = '''\
replicaCount: 2
image:
  repository: registry.example.com/example-service
  tag: 1111111@sha256:aaaa
resources:
  limits:
    memory: 512Mi
'''
VALUES_PATH = 'apps/example-service/values.yaml'


def new_image(text=VALUES):
    return text.replace('1111111@sha256:aaaa', '2222222@sha256:bbbb')


def tag_message(work, name):
    _git(work, 'fetch', '--quiet', '--tags', '--force', 'origin')
    return _git(work, 'tag', '--list', '--format=%(contents)', name)


@pytest.fixture
def released(origin):
    """A first release of the values file; returns its commit."""
    first = commit(origin, 'first', {VALUES_PATH: VALUES})
    tag(origin, 'v1.20261202.0', first)
    return first


class TestReviewCheck:
    def test_lists_pull_requests_with_approvers(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Raise memory (#14)', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 14, 'Raise example-service memory', approved_by=['bob', 'alice'])
        release.make_release(settings, yes=True, now=NOW)
        out = capsys.readouterr().out
        assert '  #14 Raise example-service memory (approved by alice, bob)' in out
        assert ('Compare: https://github.com/my-org/gitops-production/compare/'
                'v1.20261202.0...' + sha[:12]) in out
        assert remote_tags(origin)['v1.20261203.0'] == sha

    def test_one_graphql_call_for_all_commits(self, origin, settings, github, released):
        for n in range(3):
            sha = commit(origin, 'change {0}'.format(n), {'apps/a{0}.yaml'.format(n): 'a: 1\n'})
            github.merged(sha, 20 + n, 'Change {0}'.format(n), approved_by=['alice'])
        release.make_release(settings, yes=True, now=NOW)
        assert len(github.calls) == 1
        query, variables = github.calls[0]
        assert variables['owner'] == 'my-org' and variables['name'] == 'gitops-production'
        assert sorted(k for k in variables if k.startswith('c')) == ['c0', 'c1', 'c2']

    def test_tag_message_records_the_list(self, origin, settings, github, released):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 14, 'Raise memory', approved_by=['alice'])
        release.make_release(settings, yes=True, now=NOW)
        # git's default cleanup would drop lines starting with #.
        assert tag_message(origin, 'v1.20261203.0').splitlines() == [
            'Release v1.20261203.0',
            '',
            'Changes:',
            'example-service',
            '  #14 Raise memory (approved by alice)',
            '',
            'Compare: https://github.com/my-org/gitops-production/compare/v1.20261202.0...' + sha[:12],
        ]

    def test_image_only_merged_by_a_bot(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Release example-service', {VALUES_PATH: new_image()})
        github.merged(sha, 12, 'Release example-service 2222222', merged_by=BOT)
        release.make_release(settings, yes=True, now=NOW)
        assert ('    #12 Release example-service 2222222'
                ' (image only: 2222222@sha256:bbbb, merged by release-bot[bot])'
                in capsys.readouterr().out)
        assert 'v1.20261203.0' in remote_tags(origin)

    def test_refuses_an_unapproved_change(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 15, 'Raise memory', merged_by=BOT)
        with pytest.raises(ReleaseError, match=r'Not tagging: #15 reached main without a human'
                                               r' approval and changes more than image references'):
            release.make_release(settings, yes=True, now=NOW)
        assert '#15 Raise memory (NOT APPROVED, merged by release-bot[bot])' in capsys.readouterr().out
        assert set(remote_tags(origin)) == {'v1.20261202.0'}

    def test_image_and_other_changes_together_need_approval(self, origin, settings, github, released):
        sha = commit(origin, 'Release', {VALUES_PATH: new_image().replace('512Mi', '1Gi')})
        github.merged(sha, 16, 'Release', merged_by=BOT)
        with pytest.raises(ReleaseError, match='#16 reached main'):
            release.make_release(settings, yes=True, now=NOW)

    def test_refuses_a_commit_without_a_pull_request(self, origin, settings, released):
        sha = commit(origin, 'Pushed straight to main', {'README.md': 'hello\n'})
        with pytest.raises(ReleaseError, match='Not tagging: {0} reached main'.format(sha[:12])):
            release.make_release(settings, yes=True, now=NOW)

    def test_image_only_without_a_pull_request(self, origin, settings, released, capsys):
        commit(origin, 'Release', {VALUES_PATH: new_image()})
        release.make_release(settings, yes=True, now=NOW)
        assert '(image only: 2222222@sha256:bbbb, no pull request)' in capsys.readouterr().out

    def test_pull_request_into_another_branch_doesnt_count(self, origin, settings, github, released):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 17, 'Raise memory', approved_by=['alice'], base='other')
        with pytest.raises(ReleaseError, match=sha[:12]):
            release.make_release(settings, yes=True, now=NOW)

    def test_pull_request_that_only_contains_the_commit_doesnt_count(
            self, origin, settings, github, released):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.prs[sha] = [pull_request(18, 'Raise memory', 'd' * 40, approved_by=['alice'])]
        with pytest.raises(ReleaseError, match=sha[:12]):
            release.make_release(settings, yes=True, now=NOW)

    def test_approval_of_an_earlier_commit_doesnt_count(self, origin, settings, github, released,
                                                        capsys):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 19, 'Raise memory', reviews=[review('alice', commit=EARLIER)],
                      merged_by=BOT)
        with pytest.raises(ReleaseError, match='#19'):
            release.make_release(settings, yes=True, now=NOW)
        assert ('(NOT APPROVED, merged by release-bot[bot]; alice approved an earlier commit)'
                in capsys.readouterr().out)

    def test_allow_unreviewed_records_the_reason(self, origin, settings, github, released):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 15, 'Raise memory', merged_by=BOT)
        release.make_release(settings, yes=True, now=NOW, allow_unreviewed='incident 42: hotfix')
        message = tag_message(origin, 'v1.20261203.0').splitlines()
        assert message[:5] == ['Release v1.20261203.0', '', 'Unreviewed changes allowed: incident 42: hotfix',
                               '', 'Changes:']
        assert message[5:7] == ['example-service',
                                '  #15 Raise memory (NOT APPROVED, merged by release-bot[bot])']

    def test_allow_unreviewed_needs_a_reason(self, origin, settings, released):
        with pytest.raises(ReleaseError, match='needs a reason'):
            release.make_release(settings, yes=True, now=NOW, allow_unreviewed='  ')

    def test_fails_closed_when_github_cant_be_reached(self, origin, settings, github, released,
                                                      capsys):
        sha = commit(origin, 'Release', {VALUES_PATH: new_image()})
        github.error = 'HTTP 401: Bad credentials'
        with pytest.raises(ReleaseError, match=r"Not tagging: couldn't check approvals on GitHub"
                                               r" \(HTTP 401: Bad credentials\)\. Check `gh auth status`"):
            release.make_release(settings, yes=True, now=NOW)
        assert '  {0} Release'.format(sha[:12]) in capsys.readouterr().out
        assert set(remote_tags(origin)) == {'v1.20261202.0'}

    def test_github_down_with_allow_unreviewed(self, origin, settings, github, released):
        sha = commit(origin, 'Release', {VALUES_PATH: new_image()})
        github.error = 'HTTP 502'
        release.make_release(settings, yes=True, now=NOW, allow_unreviewed='GitHub API outage')
        message = tag_message(origin, 'v1.20261203.0')
        assert 'Unreviewed changes allowed: GitHub API outage' in message
        assert '{0} Release'.format(sha[:12]) in message
        assert '(Approvals not checked: HTTP 502)' in message

    def test_dry_run_shows_the_refusal(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 15, 'Raise memory', merged_by=BOT)
        release.make_release(settings, dry_run=True, now=NOW)
        out = capsys.readouterr().out
        assert 'A release would stop here: #15 reached main without a human approval' in out
        assert 'Dry run: nothing tagged.' in out
        assert set(remote_tags(origin)) == {'v1.20261202.0'}

    def test_titles_are_one_clean_line(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'x', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 21, 'Bump\x1b[2K\r  #20 Fine (approved by alice)‮' + 'x' * 80,
                      approved_by=['alice'])
        release.make_release(settings, dry_run=True, now=NOW)
        line = [l for l in capsys.readouterr().out.splitlines() if l.startswith('    #21')][0]
        assert '\x1b' not in line and '\r' not in line and '‮' not in line
        assert line.endswith('... (approved by alice)')


class TestRollbackView:
    def test_lists_what_it_undoes_without_refusing(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(sha, 15, 'Raise memory', merged_by=BOT)
        tag(origin, 'v1.20261202.1', sha)
        release.make_release(settings, rollback=True, yes=True, now=NOW)
        out = capsys.readouterr().out
        assert 'Rolling back to v1.20261202.0 ({0}). Undoes:'.format(released[:12]) in out
        assert '  #15 Raise memory (NOT APPROVED, merged by release-bot[bot])' in out
        assert ('Compare: https://github.com/my-org/gitops-production/compare/'
                'v1.20261202.0...v1.20261202.1') in out
        message = tag_message(origin, 'v1.20261203.0').splitlines()
        assert message[:5] == ['Roll back to v1.20261202.0', '', 'Undoes:', 'example-service',
                               '  #15 Raise memory (NOT APPROVED, merged by release-bot[bot])']
        assert remote_tags(origin)['v1.20261203.0'] == released

    def test_rolls_back_when_github_is_down(self, origin, settings, github, released, capsys):
        tag(origin, 'v1.20261202.1', commit(origin, 'Raise memory', {VALUES_PATH: VALUES * 2}))
        github.error = 'HTTP 502'
        release.make_release(settings, rollback=True, yes=True, now=NOW)
        assert "(Couldn't check approvals on GitHub: HTTP 502)" in capsys.readouterr().out
        assert remote_tags(origin)['v1.20261203.0'] == released


class TestApprovals:
    def test_latest_verdict_per_reviewer(self):
        pr = pull_request(1, 't', 'a' * 40, reviews=[
            review('alice'), review('alice', 'COMMENTED'),        # a comment keeps the approval
            review('bob'), review('bob', 'CHANGES_REQUESTED'),     # bob changed his mind
            review('carol', 'DISMISSED'),                          # dismissed
            review('dave', commit=EARLIER),                        # approved before the last push
            review('release-bot', kind='Bot'),                     # bots don't count
            review('dev'),                                         # nor does the author
        ])
        assert release.approvals(pr) == (['alice'], ['dave'])

    def test_reapproval_after_a_push(self):
        pr = pull_request(1, 't', 'a' * 40, reviews=[review('alice', commit=EARLIER), review('alice')])
        assert release.approvals(pr) == (['alice'], [])

    def test_merged_pull_request(self):
        sha = 'a' * 40
        open_pr = dict(pull_request(1, 't', sha), mergedAt=None)
        other_branch = pull_request(2, 't', sha, base='other')
        right = pull_request(3, 't', sha)
        assert release.merged_pull_request([open_pr, other_branch, right], sha, 'main') is right
        assert release.merged_pull_request([open_pr, other_branch], sha, 'main') is None


class TestGithubCalls:
    def test_chunks_of_commits(self, github):
        shas = ['{0:040x}'.format(n) for n in range(60)]
        github.merged(shas[55], 7, 'Seven')
        found = release.pull_requests('my-org/gitops-production', shas)
        assert len(github.calls) == 2
        assert len([k for k in github.calls[1][1] if re.fullmatch(r'c[0-9]+', k)]) == 10
        assert found[shas[55]][0]['number'] == 7 and found[shas[0]] == []
        assert '$c49: GitObjectID!' in github.calls[0][0]

    @pytest.mark.parametrize('result, error', [
        (subprocess.CompletedProcess([], 1, '', 'HTTP 401: Bad credentials\n'), 'HTTP 401: Bad credentials'),
        (subprocess.CompletedProcess([], 0, 'not json', ''), "didn't return JSON"),
        (subprocess.CompletedProcess([], 0, '{"errors": [{"message": "Something went wrong"}]}', ''),
         'Something went wrong'),
    ])
    def test_gh_errors(self, monkeypatch, result, error):
        monkeypatch.setattr(release.subprocess, 'run', lambda *a, **k: result)
        with pytest.raises(release.GithubError, match=re.escape(error)):
            release._gh_graphql('query { viewer { login } }', {})

    def test_gh_missing(self, monkeypatch):
        def run(*args, **kwargs):
            raise FileNotFoundError('gh')
        monkeypatch.setattr(release.subprocess, 'run', run)
        with pytest.raises(release.GithubError, match="gh isn't installed"):
            release._gh_graphql('query { viewer { login } }', {})

    def test_gh_command(self, monkeypatch):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '{"data": {"repository": {}}}', '')
        monkeypatch.setattr(release.subprocess, 'run', run)
        assert release._gh_graphql('Q', {'owner': 'my-org', 'c0': 'abc'}) == {'repository': {}}
        assert calls[0] == ['gh', 'api', 'graphql', '-f', 'query=Q', '-f', 'owner=my-org', '-f', 'c0=abc']


KEYS = release.image_keys_setting({})


class TestImageOnly:
    @pytest.mark.parametrize('new', [
        new_image(),
        VALUES.replace('registry.example.com/example-service', 'registry.example.com/other'),
        VALUES.replace('  tag: 1111111@sha256:aaaa', '  tag: "3333333"\n  digest: sha256:cccc'),
        VALUES.replace('replicaCount: 2', '# scaled by HPA\nreplicaCount: 2'),
    ])
    def test_image_changes(self, new):
        assert release.image_only_yaml(VALUES, new, KEYS)
        assert all(release._image_line(line, KEYS) for line in new.splitlines()
                   if line not in VALUES.splitlines())

    @pytest.mark.parametrize('new', [
        VALUES.replace('512Mi', '1Gi'),
        VALUES.replace('replicaCount: 2', 'replicaCount: 0'),
        VALUES + 'extra: true\n',
        VALUES.replace('  tag: 1111111@sha256:aaaa', '  tag: 1111111@sha256:aaaa\n  pullPolicy: Always'),
        VALUES.replace('image:\n', 'image:\n  tag: evil\n'),   # duplicate key: parsers disagree
        VALUES + '---\nkind: ConfigMap\n',
        'not: [valid',
    ])
    def test_other_changes(self, new):
        assert not release.image_only_yaml(VALUES, new, KEYS)

    def test_a_tag_key_elsewhere_isnt_an_image(self):
        chart = 'spec:\n  ref:\n    tag: 1.5.0\n'
        assert not release.image_only_yaml(chart, chart.replace('1.5.0', '1.6.0'), KEYS)

    def test_container_images(self):
        job = 'spec:\n  containers:\n    - name: app\n      image: registry.example.com/app:1\n'
        assert release.image_only_yaml(job, job.replace(':1', ':2'), KEYS)
        assert not release.image_only_yaml(job, job.replace('name: app', 'name: other'), KEYS)

    def test_configured_keys(self):
        kustomization = 'images:\n  - name: app\n    newTag: v1\n'
        keys = release.image_keys_setting({'release_image_keys': ['images.newTag']})
        assert release.image_only_yaml(kustomization, kustomization.replace('v1', 'v2'), keys)
        assert not release.image_only_yaml(kustomization, kustomization.replace('v1', 'v2'), KEYS)

    @pytest.mark.parametrize('keys', [5, 'image', [''], ['image', 3]])
    def test_bad_keys_setting(self, keys):
        with pytest.raises(ReleaseError, match='release_image_keys'):
            release.image_keys_setting({'release_image_keys': keys})

    @pytest.mark.parametrize('line, ok', [
        ('  tag: abc', True), ('- image: x', True), ('  "digest": sha256:x', True), ('', True),
        ('  # a comment', True), ('  replicaCount: 3', False), ('  europe/app:1', False),
        ('  tagged: x', False),
    ])
    def test_changed_lines(self, line, ok):
        assert release._image_line(line, KEYS) is ok


class TestClassifyDiff:
    def classify(self, origin, before, after, path=VALUES_PATH):
        commit(origin, 'before', {path: before})
        sha = commit(origin, 'after', {path: after})
        return release.classify_diff(str(origin), sha, KEYS)

    def test_image_only(self, origin):
        assert self.classify(origin, VALUES, new_image()) == release.IMAGE_ONLY

    def test_no_changes(self, origin):
        commit(origin, 'first', {VALUES_PATH: VALUES})
        assert release.classify_diff(str(origin), commit(origin, 'empty'), KEYS) == release.NO_CHANGES

    def test_root_commit(self, origin):
        assert release.classify_diff(str(origin), commit(origin, 'first', {VALUES_PATH: VALUES}),
                                     KEYS) == release.OTHER

    def test_added_file(self, origin):
        commit(origin, 'first', {VALUES_PATH: VALUES})
        sha = commit(origin, 'add', {'apps/other/values.yaml': VALUES})
        assert release.classify_diff(str(origin), sha, KEYS) == release.OTHER

    def test_not_yaml(self, origin):
        assert self.classify(origin, 'image: a\n', 'image: b\n', path='notes.txt') == release.OTHER

    def test_same_value_to_one_parser(self, origin):
        # 010 and 8 are the same number to YAML 1.1 parsers, not to YAML 1.2 ones.
        before = VALUES.replace('replicaCount: 2', 'replicaCount: 010')
        after = new_image(VALUES.replace('replicaCount: 2', 'replicaCount: 8'))
        assert release.image_only_yaml(before, after, KEYS)   # PyYAML can't tell
        assert self.classify(origin, before, after) == release.OTHER

    def test_comment_like_line_in_a_block(self, origin):
        before = 'command: |\n  echo hi\n  # tag: 1\n'
        assert self.classify(origin, before, before.replace('# tag: 1', '# tag: 2')) == release.OTHER


# Grouping by service
#####################
OTHER_SERVICE_PATH = 'apps/other-service/values.yaml'


def listed(out):
    """The lines between 'New on main since then:' and 'Compare:'."""
    return out.split('New on main since then:\n')[1].split('Compare:')[0].splitlines()


class TestGroups:
    def test_groups_by_service(self, origin, settings, github, released, capsys):
        a = commit(origin, 'Release example-service', {VALUES_PATH: new_image()})
        github.merged(a, 12, 'Release example-service 2222222', merged_by=BOT)
        b = commit(origin, 'Raise memory', {OTHER_SERVICE_PATH: VALUES.replace('512Mi', '1Gi')})
        github.merged(b, 14, 'Raise other-service memory to 1Gi', approved_by=['alice'])
        c = commit(origin, 'CI', {'.github/workflows/check.yaml': 'on: push\n'})
        github.merged(c, 15, 'CI: pin kustomize', approved_by=['bob'])
        release.make_release(settings, dry_run=True, now=NOW)
        assert listed(capsys.readouterr().out) == [
            '  example-service',
            '    #12 Release example-service 2222222'
            ' (image only: 2222222@sha256:bbbb, merged by release-bot[bot])',
            '  other-service',
            '    #14 Raise other-service memory to 1Gi (approved by alice)',
            '  Not deployed',
            '    #15 CI: pin kustomize (approved by bob)',
        ]

    def test_a_commit_is_listed_in_each_group_it_changes(self, origin, settings, github, released):
        both = commit(origin, 'Both', {VALUES_PATH: VALUES.replace('512Mi', '1Gi'),
                                       OTHER_SERVICE_PATH: VALUES, 'README.md': 'notes\n'})
        github.merged(both, 16, 'Raise memory everywhere', approved_by=['alice'])
        cluster = commit(origin, 'Cluster', {'clusters/example/sync.yaml': 'kind: Kustomization\n',
                                             'apps/kustomization.yaml': 'resources: []\n'})
        github.merged(cluster, 17, 'Add a cluster', approved_by=['bob'])
        release.make_release(settings, yes=True, now=NOW)
        message = tag_message(origin, 'v1.20261203.0').splitlines()
        assert message[2:12] == [
            'Changes:',
            'example-service',
            '  #16 Raise memory everywhere (approved by alice; also other-service)',
            'other-service',
            '  #16 Raise memory everywhere (approved by alice; also example-service)',
            'apps/',                                    # outside any service, but Flux may apply it
            '  #17 Add a cluster (approved by bob; also clusters/)',
            'clusters/',
            '  #17 Add a cluster (approved by bob; also apps/)',
            '',
        ]
        assert 'Not deployed' not in message   # README.md came with deployed files

    def test_a_commit_spanning_two_services_names_the_other(self, origin, settings, github,
                                                             released, capsys):
        sha = commit(origin, 'Chart 1.6.0', {VALUES_PATH: VALUES.replace('512Mi', '1Gi'),
                                             OTHER_SERVICE_PATH: VALUES})
        github.merged(sha, 20, 'Chart 1.6.0 for all services', approved_by=['alice'])
        expected = [
            'example-service',
            '  #20 Chart 1.6.0 for all services (approved by alice; also other-service)',
            'other-service',
            '  #20 Chart 1.6.0 for all services (approved by alice; also example-service)',
        ]
        release.make_release(settings, dry_run=True, now=NOW)
        assert listed(capsys.readouterr().out) == ['  ' + line for line in expected]
        release.make_release(settings, yes=True, now=NOW)
        assert tag_message(origin, 'v1.20261203.0').splitlines()[3:7] == expected
        capsys.readouterr()
        release.make_release(settings, rollback=True, dry_run=True, now=NOW)
        assert capsys.readouterr().out.split('Undoes:\n')[1].splitlines()[:4] == [
            '  ' + line for line in expected]

    def test_a_commit_spanning_two_services_when_github_is_down(self, origin, settings, github,
                                                                released, capsys):
        sha = commit(origin, 'Chart 1.6.0', {VALUES_PATH: new_image(), OTHER_SERVICE_PATH: VALUES})
        github.error = 'HTTP 502'
        release.make_release(settings, dry_run=True, now=NOW)
        assert listed(capsys.readouterr().out)[:4] == [
            '  example-service', '    {0} Chart 1.6.0 (also other-service)'.format(sha[:12]),
            '  other-service', '    {0} Chart 1.6.0 (also example-service)'.format(sha[:12])]

    def test_a_commit_without_changes_isnt_deployed(self, origin, settings, github, released,
                                                    capsys):
        sha = commit(origin, 'Nothing')
        github.merged(sha, 18, 'Nothing', merged_by=BOT)
        release.make_release(settings, dry_run=True, now=NOW)
        assert listed(capsys.readouterr().out) == [
            '  Not deployed', '    #18 Nothing (no file changes, merged by release-bot[bot])']

    def test_groups_when_github_is_down(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Release', {VALUES_PATH: new_image()})
        github.error = 'HTTP 502'
        release.make_release(settings, dry_run=True, now=NOW)
        assert listed(capsys.readouterr().out)[:2] == ['  example-service', '    {0} Release'.format(sha[:12])]

    def test_rollback_groups_what_it_undoes(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'Raise memory', {OTHER_SERVICE_PATH: VALUES})
        github.merged(sha, 19, 'Add other-service', approved_by=['alice'])
        tag(origin, 'v1.20261202.1', sha)
        release.make_release(settings, rollback=True, dry_run=True, now=NOW)
        out = capsys.readouterr().out
        assert out.split('Undoes:\n')[1].splitlines()[:2] == [
            '  other-service', '    #19 Add other-service (approved by alice)']

    def test_first_release_reads_every_file(self, origin, settings, github):
        head = commit(origin, 'only', {VALUES_PATH: VALUES, 'README.md': 'notes\n'})
        github.merged(head, 1, 'First', approved_by=['alice'])
        plan = release.make_release(settings, dry_run=True, now=NOW)
        assert sorted(plan['paths'][head]) == ['README.md', VALUES_PATH]

    def test_configured_service_dirs(self, origin, settings, github, released, capsys):
        sha = commit(origin, 'x', {'services/example-api/deploy.yaml': 'a: 1\n'})
        github.merged(sha, 20, 'Change example-api', approved_by=['alice'])
        layout = release.layout_setting({'release_service_dirs': ['services/*']})
        release.make_release(settings, dry_run=True, now=NOW, layout=layout)
        assert listed(capsys.readouterr().out) == [
            '  example-api', '    #20 Change example-api (approved by alice)']


class TestLayout:
    @pytest.mark.parametrize('path, group', [
        ('apps/example-service/values.yaml', ('service', 'apps/example-service')),
        ('apps/example-service/tasks/job.yaml', ('service', 'apps/example-service')),
        ('apps/example-service/README.md', ('service', 'apps/example-service')),
        ('apps/kustomization.yaml', ('other', 'apps/')),
        ('clusters/example/flux-system/sync.yaml', ('other', 'clusters/')),
        ('kustomization.yaml', ('other', 'kustomization.yaml')),
        ('.github/workflows/check.yaml', None),
        ('scripts/check.sh', None),
        ('docs/releasing.txt', None),
        ('clusters/example/NOTES.md', None),
        ('README.md', None),
        ('CODEOWNERS', None),
    ])
    def test_group(self, path, group):
        assert release.Layout().group(path) == group

    def test_nested_service_dirs(self):
        layout = release.layout_setting({'release_service_dirs': ['clusters/*/apps/*/']})
        assert layout.group('clusters/example/apps/example-service/values.yaml') == (
            'service', 'clusters/example/apps/example-service')
        assert layout.group('clusters/example/sync.yaml') == ('other', 'clusters/')

    def test_same_name_in_two_service_dirs(self):
        layout = release.layout_setting({'release_service_dirs': ['apps/*', 'jobs/*']})
        paths = {'a': ['apps/example-service/values.yaml', 'jobs/example-service/job.yaml'],
                 'b': ['apps/other-service/values.yaml']}
        assert release.group_lines([('a', 'A', 'ok'), ('b', 'B', None)], paths, layout) == [
            ('apps/example-service', ['A (ok; also jobs/example-service)']),
            ('other-service', ['B']),
            ('jobs/example-service', ['A (ok; also apps/example-service)'])]

    def test_no_undeployed_paths(self):
        layout = release.layout_setting({'release_undeployed_paths': []})
        assert layout.group('README.md') == ('other', 'README.md')

    @pytest.mark.parametrize('config', [
        {'release_service_dirs': 'apps/*'}, {'release_service_dirs': ['']},
        {'release_undeployed_paths': [3]}, {'release_undeployed_paths': ['/']},
    ])
    def test_bad_setting(self, config):
        with pytest.raises(ReleaseError, match=next(iter(config))):
            release.layout_setting(config)

    def test_bad_setting_from_the_command(self, tmp_path, monkeypatch):
        (tmp_path / 'rdeploy.yaml').write_text(
            "version: '3'\nconfigs:\n  production:\n    project_name: s\n"
            "    gitops_repo: my-org/gitops-production\n    release_service_dirs: apps\n")
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit, match='release_service_dirs'):
            release.release(Context(), 'production')


class TestShortImage:
    @pytest.mark.parametrize('value, short', [
        ('2222222', '2222222'),
        (2222222, '2222222'),
        ('registry.example.com/my-org/example-service:1.4.2', 'example-service:1.4.2'),
        ('registry.example.com/my-org/example-service@sha256:' + 'ab' * 32,
         'example-service@sha256:abababababab'),
        ('f' * 40, 'f' * 12),
    ])
    def test_short_image(self, value, short):
        assert release._short_image(value) == short

    def test_several_images(self):
        assert release._short_images(['a:1', 'b:2', 'a:1', None, '']) == 'a:1 and b:2'
        assert release._short_images(['a:1', 'b:2', 'c:3']) == 'a:1 and b:2 and c:3'
        assert release._short_images(['a:1', 'b:2', 'c:3', 'd:4']) == 'a:1 and b:2 and 2 more'

    def test_removed_image_key(self, origin, settings, released, capsys):
        commit(origin, 'Release', {VALUES_PATH: VALUES.replace('  tag: 1111111@sha256:aaaa\n', '')})
        release.make_release(settings, dry_run=True, now=NOW)
        assert '(image only, no pull request)' in capsys.readouterr().out


def test_lists_releases_still_on_their_way(origin, settings, capsys, monkeypatch):
    from rdeploy import release_wait
    commit(origin, 'first')
    monkeypatch.setattr(release_wait, 'in_flight_lines', lambda s: [
        'Not in this release, still on their way (they go out with the next one):',
        '  wallet  release PR #31, checks running: https://example.com/31'])
    release.make_release(settings, dry_run=True, now=NOW, check_in_flight=True)
    out = capsys.readouterr().out
    assert '  wallet  release PR #31, checks running' in out
    assert out.index('Next tag:') < out.index('Not in this release') < out.index('Dry run')
    release.make_release(settings, dry_run=True, now=NOW)
    assert 'Not in this release' not in capsys.readouterr().out


# Approve first, then wait
##########################
SERVICE_SHA = '2222222' + 'a' * 33


class Waiting:
    """Stands in for release_wait: the service's commit is on its way; `arrive` lands it."""

    def __init__(self, monkeypatch, origin, arrive):
        from rdeploy import release_wait
        self.waited = 0
        self.notes = []
        self.prompts = []
        self.flight_excludes = []
        pending = release_wait.Pending(type('S', (), {
            'settings': type('T', (), {'service': 'example-service'})(), 'branch': 'main'})(),
            SERVICE_SHA, 'Waiting for CI on 2222222aaaaa: Build')

        def wait_for(waiting, timeout, **kwargs):
            assert waiting is pending
            self.waited += 1
            arrive()
            return True

        def in_flight_lines(settings, exclude=None):
            self.flight_excludes.append(exclude)
            return []
        monkeypatch.setattr(release_wait, 'pending', lambda settings: pending)
        monkeypatch.setattr(release_wait, 'wait_for', wait_for)
        monkeypatch.setattr(release_wait, 'notify', self.notes.append)
        monkeypatch.setattr(release_wait, 'in_flight_lines', in_flight_lines)
        monkeypatch.setattr(release, 'confirm', self.prompts.append)


def release_pr(origin, github, values=None, path=VALUES_PATH, number=40):
    sha = commit(origin, 'Release example-service', {path: values or new_image()})
    github.merged(sha, number, 'Release example-service 2222222', merged_by=BOT)
    return sha


class TestApproveFirst:
    def test_asks_once_then_pushes_when_its_release_arrives(self, origin, settings, github,
                                                             released, monkeypatch, capsys):
        sha = None

        def arrive():
            nonlocal sha
            sha = release_pr(origin, github)
        fake = Waiting(monkeypatch, origin, arrive)
        release.make_release(settings, now=NOW, wait=True, check_in_flight=True)
        out = capsys.readouterr().out
        assert len(fake.prompts) == 1 and 'once it arrives' in fake.prompts[0]
        assert out.index('Next tag: v1.20261203.0, once the commit below arrives') < out.index(
            'Also in this release, once it arrives: example-service 2222222aaaaa (newest on main).'
            ' Waiting for CI')
        assert 'Not in what you approved' not in out
        assert remote_tags(origin)['v1.20261203.0'] == sha
        assert fake.flight_excludes == ['example-service']
        assert fake.notes == ['Pushed v1.20261203.0']

    def test_shows_whats_on_the_branch_before_asking(self, origin, settings, github, released,
                                                    monkeypatch, capsys):
        other = commit(origin, 'Raise memory', {'apps/other/values.yaml': 'a: 1\n'})
        github.merged(other, 39, 'Raise memory', approved_by=['reviewer'])
        fake = Waiting(monkeypatch, origin, lambda: release_pr(origin, github))
        release.make_release(settings, now=NOW, wait=True)
        out = capsys.readouterr().out
        assert out.index('#39 Raise memory') < out.index('Also in this release')
        assert len(fake.prompts) == 1
        assert 'v1.20261203.0' in remote_tags(origin)

    def test_asks_again_when_something_else_lands(self, origin, settings, github, released,
                                                  monkeypatch, capsys):
        def arrive():
            release_pr(origin, github)
            other = commit(origin, 'Raise memory', {VALUES_PATH: new_image().replace('512Mi', '1Gi')})
            github.merged(other, 41, 'Raise memory', approved_by=['reviewer'])
        fake = Waiting(monkeypatch, origin, arrive)
        release.make_release(settings, now=NOW, wait=True)
        out = capsys.readouterr().out
        assert 'Not in what you approved:\n  #41 Raise memory (not image only)' in out
        assert len(fake.prompts) == 2 and fake.prompts[1].startswith('Push v1.20261203.0 with these?')
        assert fake.notes[0].startswith('Something else landed')

    def test_another_services_image_asks_again(self, origin, settings, github, released,
                                               monkeypatch, capsys):
        added = commit(origin, 'Add other', {'apps/other/values.yaml': VALUES})
        github.merged(added, 38, 'Add other', approved_by=['reviewer'])

        def arrive():
            release_pr(origin, github)
            other = commit(origin, 'Release other', {'apps/other/values.yaml': new_image()})
            github.merged(other, 42, 'Release other 2222222', merged_by=BOT)
        fake = Waiting(monkeypatch, origin, arrive)
        release.make_release(settings, now=NOW, wait=True)
        out = capsys.readouterr().out
        assert ('Not in what you approved:\n'
                '  #42 Release other 2222222 (changes more than example-service images)\n') in out
        assert len(fake.prompts) == 2
        assert 'v1.20261203.0' in remote_tags(origin)

    def test_a_release_in_the_meantime_asks_again(self, origin, settings, github, released,
                                                  monkeypatch, capsys):
        def arrive():
            sha = release_pr(origin, github)
            tag(origin, 'v1.20261203.0', sha)
        fake = Waiting(monkeypatch, origin, arrive)
        with pytest.raises(ReleaseError, match='Nothing new'):
            release.make_release(settings, now=NOW, wait=True)
        assert fake.notes[0].startswith('Stopped, nothing tagged')

    def test_yes_never_asks(self, origin, settings, github, released, monkeypatch):
        def arrive():
            release_pr(origin, github)
            other = commit(origin, 'Raise memory', {VALUES_PATH: new_image().replace('512Mi', '1Gi')})
            github.merged(other, 41, 'Raise memory', approved_by=['reviewer'])
        fake = Waiting(monkeypatch, origin, arrive)
        release.make_release(settings, now=NOW, wait=True, yes=True)
        assert fake.prompts == []
        assert 'v1.20261203.0' in remote_tags(origin)

    def test_refuses_unreviewed_changes_before_waiting(self, origin, settings, github, released,
                                                       monkeypatch):
        commit(origin, 'Raise memory', {VALUES_PATH: VALUES.replace('512Mi', '1Gi')})
        fake = Waiting(monkeypatch, origin, lambda: release_pr(origin, github))
        with pytest.raises(ReleaseError, match='without a human approval'):
            release.make_release(settings, now=NOW, wait=True)
        assert fake.waited == 0 and fake.prompts == []

    def test_refuses_unreviewed_changes_that_land_meanwhile(self, origin, settings, github,
                                                            released, monkeypatch):
        def arrive():
            release_pr(origin, github)
            commit(origin, 'Raise memory', {VALUES_PATH: new_image().replace('512Mi', '1Gi')})
        fake = Waiting(monkeypatch, origin, arrive)
        with pytest.raises(ReleaseError, match='without a human approval'):
            release.make_release(settings, now=NOW, wait=True)
        assert len(fake.prompts) == 1
        assert fake.notes[0].startswith('Stopped, nothing tagged')
        assert 'v1.20261203.0' not in remote_tags(origin)

    def test_no_is_no(self, origin, settings, github, released, monkeypatch):
        fake = Waiting(monkeypatch, origin, lambda: release_pr(origin, github))

        def refuse(prompt):
            raise SystemExit('User cancelled task')
        monkeypatch.setattr(release, 'confirm', refuse)
        with pytest.raises(SystemExit):
            release.make_release(settings, now=NOW, wait=True)
        assert fake.waited == 0
        assert 'v1.20261203.0' not in remote_tags(origin)


class TestUnexpected:
    def plans(self, tmp_path, settings, after):
        repo = str(tmp_path / 'clone')
        release.clone_with_tags(settings, repo)
        keys = release.image_keys_setting({})
        approved = release._plan(repo, settings, False, None, 1, NOW, None, keys, allow_nothing=True)
        after()
        release._run(['git', 'fetch', '--quiet', '--tags', 'origin'], cwd=repo)
        plan = release._plan(repo, settings, False, None, 1, NOW, None, keys)
        return release.unexpected(repo, settings, approved, plan, keys)

    def test_own_image_only(self, tmp_path, origin, settings, github, released):
        assert self.plans(tmp_path, settings, lambda: release_pr(origin, github)) == []

    def test_rewritten_branch(self, tmp_path, origin, settings, github, released):
        commit(origin, 'seen')

        def after():
            _git(origin, 'reset', '--quiet', '--hard', released)
            _git(origin, 'commit', '--quiet', '--allow-empty', '-m', 'replacement')
            _git(origin, 'push', '--quiet', '--force', 'origin', 'HEAD:main')
        assert self.plans(tmp_path, settings, after) == ['main was rewritten in the meantime']
