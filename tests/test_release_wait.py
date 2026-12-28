"""Tests for waiting on a service's newest commit (rdeploy.release_wait)."""
import base64
import subprocess

import pytest

from rdeploy import release, release_wait
from rdeploy.gitops import GitopsSettings
from rdeploy.release import GithubError, ReleaseError

HEAD = 'a' * 40
OLD = 'b' * 40
NEWER = 'c' * 40
DIGEST = '@sha256:' + 'd' * 64


def settings():
    return GitopsSettings('production', {'project_name': 'example-service',
                                         'gitops_repo': 'my-org/gitops-production'})


def values(tag):
    text = 'image:\n  repository: registry.example/example-service\n  tag: "{0}"\n'.format(tag)
    return {'content': base64.b64encode(text.encode()).decode()}


class FakeGithub:
    """Answers the REST paths release_wait reads; each attribute can change between polls."""

    def __init__(self, tag, head=HEAD, runs=(), pr=None, checks=(), compare=None):
        self.tag = tag
        self.heads = [head]
        self.runs = runs if callable(runs) else list(runs)
        self.pr = pr
        self.checks = list(checks)
        self.compare = compare or {}
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if path == 'repos/my-org/example-service':
            return {'default_branch': 'main'}
        if path == 'repos/my-org/example-service/commits/main':
            return {'sha': self.heads[0] if len(self.heads) == 1 else self.heads.pop(0)}
        if path.startswith('repos/my-org/gitops-production/contents/apps/example-service/values.yaml'):
            tag = self.tag() if callable(self.tag) else self.tag
            return values(tag)
        if path.startswith('repos/my-org/example-service/compare/'):
            base, _, head = path.rsplit('/', 1)[1].partition('...')
            status = self.compare.get((base, head))
            if status is None:
                raise GithubError('gh: Not Found (HTTP 404)')
            return {'status': status}
        if path.startswith('repos/my-org/example-service/actions/runs'):
            runs = self.runs() if callable(self.runs) else self.runs
            return {'workflow_runs': [
                {'name': name, 'status': status, 'conclusion': conclusion,
                 'html_url': 'https://github.com/my-org/example-service/actions/runs/1'}
                for name, status, conclusion in runs]}
        if path.startswith('repos/my-org/gitops-production/pulls'):
            pr = self.pr() if callable(self.pr) else self.pr
            return [pr] if pr else []
        if '/check-runs' in path:
            return {'check_runs': [{'name': name, 'status': 'completed', 'conclusion': conclusion}
                                   for name, conclusion in self.checks]}
        raise AssertionError('unexpected path ' + path)


def source(api):
    return release_wait.Source(settings(), 'my-org/example-service', api=api)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps += 1

    def __call__(self):
        return self.now


def run_wait(api, timeout=60, clock=None):
    clock = clock or Clock()
    lines = []
    waited = release_wait.wait_for_source(source(api), timeout, sleep=clock.sleep, clock=clock,
                                          out=lines.append)
    return waited, lines, clock


PR = {'number': 21, 'html_url': 'https://github.com/my-org/gitops-production/pull/21',
      'head': {'sha': 'e' * 40}}


class TestReleasedCommit:
    @pytest.mark.parametrize('tag, commit', [
        (HEAD[:12] + DIGEST, HEAD[:12]),
        (HEAD[:12], HEAD[:12]),
        (HEAD, HEAD),
        ('abc1234-amd64', 'abc1234'),
    ])
    def test_commit_tags(self, tag, commit):
        assert release_wait.released_commit(tag) == commit

    @pytest.mark.parametrize('tag', ['latest', 'v1.2.3', 'abc12', None, '', 'ABCDEF1234'])
    def test_other_tags(self, tag):
        assert release_wait.released_commit(tag) is None


class TestSourceRepo:
    def test_configured(self):
        assert release_wait.source_repo({'release_source_repo': 'o/r'}) == 'o/r'

    @pytest.mark.parametrize('url', [
        'git@github.com:my-org/example-service.git',
        'https://github.com/my-org/example-service.git',
        'https://github.com/my-org/example-service',
        'ssh://git@github.com/my-org/example-service.git',
    ])
    def test_from_origin(self, tmp_path, url):
        subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
        subprocess.run(['git', 'remote', 'add', 'origin', url], cwd=tmp_path, check=True)
        assert release_wait.source_repo({}, cwd=tmp_path) == 'my-org/example-service'

    def test_not_github(self, tmp_path):
        subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
        subprocess.run(['git', 'remote', 'add', 'origin', 'git@gitlab.com:o/r.git'], cwd=tmp_path,
                       check=True)
        with pytest.raises(release_wait.Unknown):
            release_wait.source_repo({}, cwd=tmp_path)


class TestWait:
    def test_already_there(self):
        api = FakeGithub(HEAD[:12] + DIGEST)
        waited, lines, clock = run_wait(api)
        assert not waited and lines == [] and clock.sleeps == 0

    def test_a_newer_commit_counts(self):
        api = FakeGithub(NEWER[:12] + DIGEST, compare={(HEAD, NEWER[:12]): 'ahead'})
        waited, _, _ = run_wait(api)
        assert not waited

    def test_waits_for_ci_then_the_pr(self):
        polls = {'n': 0}

        def tag():
            polls['n'] += 1
            return (HEAD[:12] if polls['n'] > 3 else OLD[:12]) + DIGEST

        def runs():
            return [('Build', 'in_progress', None)] if polls['n'] <= 2 else [('Build', 'completed', 'success')]

        api = FakeGithub(tag, runs=runs, pr=lambda: PR if polls['n'] == 3 else None)
        waited, lines, clock = run_wait(api)
        assert waited
        assert 'isn\'t in my-org/gitops-production yet' in lines[0]
        assert lines[1] == '  Waiting for CI on {0}: Build'.format(HEAD[:12])
        assert lines[2].startswith('  Waiting for release PR #21 to merge')
        assert lines[-1] == 'example-service {0} is in my-org/gitops-production.'.format(HEAD[:12])
        assert clock.sleeps == 3

    def test_failed_build_stops(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'completed', 'failure')])
        with pytest.raises(ReleaseError, match='Build failure for aaaaaaaaaaaa'):
            run_wait(api)

    def test_pr_with_failed_check_stops(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'completed', 'success')], pr=PR,
                         checks=[('Release check', 'failure'), ('lint', 'success')])
        with pytest.raises(ReleaseError, match=r'release PR #21 has failed checks \(Release check\)'):
            run_wait(api)

    def test_skipped_checks_are_fine(self):
        api = FakeGithub(OLD[:12] + DIGEST, pr=PR, checks=[('Release check', 'skipped')])
        state = release_wait.look(source(api), HEAD)
        assert not state.ready and not state.problem

    def test_nothing_on_its_way_stops_after_the_grace(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'completed', 'success')])
        with pytest.raises(ReleaseError, match='nothing is on its way'):
            run_wait(api)

    def test_timeout(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'in_progress', None)])
        with pytest.raises(ReleaseError, match='gave up after 1 minutes'):
            run_wait(api, timeout=1)

    def test_follows_main_when_it_moves_on(self):
        # The target stays the commit it started with; CI is checked on main's newest.
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'completed', 'failure')])
        api.heads = [HEAD, NEWER]
        with pytest.raises(ReleaseError, match='for cccccccccccc'):
            run_wait(api)


class TestGrace:
    """The grace period runs from when nothing was first on its way, not from the start."""
    LONG = release_wait.GRACE_SECONDS // release_wait.POLL_SECONDS + 5  # polls, past the grace

    def api(self, *stages):
        """Goes through (stage, polls) in order and stays on the last: 'ci', 'nothing' or 'arrived'."""
        polls = [stage for stage, count in stages for _ in range(count)]
        now = {}

        def tag():
            now['stage'] = polls.pop(0) if len(polls) > 1 else polls[0]
            return (HEAD[:12] if now['stage'] == 'arrived' else OLD[:12]) + DIGEST

        def runs():
            return [('Build', 'in_progress', None) if now['stage'] == 'ci'
                    else ('Build', 'completed', 'success')]

        return FakeGithub(tag, runs=runs)

    def test_a_gap_after_a_long_ci_run_is_fine(self):
        api = self.api(('ci', self.LONG), ('nothing', 1), ('arrived', 1))
        waited, lines, clock = run_wait(api)
        assert waited and clock.sleeps == self.LONG + 1
        assert lines[-2:] == ['  Waiting for the release PR for {0}'.format(HEAD[:12]),
                              'example-service {0} is in my-org/gitops-production.'.format(HEAD[:12])]

    @pytest.mark.parametrize('ci_polls', [0, LONG])
    def test_nothing_on_its_way_stops_once_the_grace_is_over(self, ci_polls):
        clock = Clock()
        with pytest.raises(ReleaseError, match='nothing is on its way'):
            run_wait(self.api(('ci', ci_polls), ('nothing', 1)), clock=clock)
        nothing_for = clock.now - ci_polls * release_wait.POLL_SECONDS
        assert 0 < nothing_for - release_wait.GRACE_SECONDS <= release_wait.POLL_SECONDS

    def test_starts_again_when_ci_does(self):
        almost = release_wait.GRACE_SECONDS // release_wait.POLL_SECONDS
        api = self.api(('nothing', almost), ('ci', 1), ('nothing', almost), ('arrived', 1))
        waited, _, clock = run_wait(api)
        assert waited and clock.sleeps == 2 * almost + 1


class TestCheckSource:
    def test_tag_without_a_commit_releases_with_a_note(self, monkeypatch):
        lines = []
        monkeypatch.setattr(release_wait, 'source_repo', lambda config, cwd=None: 'my-org/example-service')
        assert release_wait.check_source(settings(), 60, out=lines.append, api=FakeGithub('latest')) is False
        assert lines == ["Not waiting for example-service: image.tag in apps/example-service/values.yaml"
                         " doesn't start with a commit."]

    def test_dry_run_only_reports(self, monkeypatch):
        lines = []
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'in_progress', None)])
        monkeypatch.setattr(release_wait, 'source_repo', lambda config, cwd=None: 'my-org/example-service')
        waited = release_wait.check_source(settings(), 60, wait=False, out=lines.append, api=api)
        assert not waited
        assert lines == ["Note: example-service {0} (newest on main) isn't in my-org/gitops-production"
                         " yet, so this release wouldn't include it. Waiting for CI on {0}: Build"
                         .format(HEAD[:12])]

    def test_unknown_repo_doesnt_block(self, monkeypatch):
        lines = []
        monkeypatch.setattr(release_wait, 'source_repo', lambda config, cwd=None: (_ for _ in ()).throw(
            release_wait.Unknown("this directory's origin isn't a GitHub repo")))
        assert release_wait.check_source(settings(), 60, out=lines.append) is False
        assert lines == ["Not waiting for example-service: this directory's origin isn't a GitHub repo."]

    def test_github_down_stops(self, monkeypatch):
        def api(path):
            raise GithubError('gh: could not connect')
        monkeypatch.setattr(release_wait, 'source_repo', lambda config, cwd=None: 'my-org/example-service')
        with pytest.raises(ReleaseError, match='--no-wait'):
            release_wait.check_source(settings(), 60, api=api)


class TestPushRetry:
    def fake_push(self, monkeypatch, outcomes):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            code, err = outcomes.pop(0)
            return subprocess.CompletedProcess(cmd, code, stdout='', stderr=err)
        monkeypatch.setattr(release.subprocess, 'run', run)
        return calls

    REFUSED = ('remote: error: GH013: Repository rule violations found for refs/tags/v1.20261204.0.\n'
               'remote: - Required status check "on-main" is expected.\n')

    def test_retries_a_missing_status(self, monkeypatch):
        calls = self.fake_push(monkeypatch, [(1, self.REFUSED), (1, self.REFUSED), (0, '')])
        clock = Clock()
        lines = []
        release.push_tag('/repo', 'v1.20261204.0', sleep=clock.sleep, clock=clock, out=lines.append)
        assert len(calls) == 3 and clock.sleeps == 2 and len(lines) == 1

    def test_other_failures_stop(self, monkeypatch):
        self.fake_push(monkeypatch, [(1, 'remote: Permission denied')])
        with pytest.raises(ReleaseError, match='Permission denied'):
            release.push_tag('/repo', 'v1.20261204.0', sleep=lambda s: None)

    def test_gives_up(self, monkeypatch):
        self.fake_push(monkeypatch, [(1, self.REFUSED)] * 100)
        clock = Clock()
        with pytest.raises(ReleaseError, match='on-main'):
            release.push_tag('/repo', 'v1.20261204.0', sleep=clock.sleep, clock=clock, out=lambda line: None)


def release_pr(number, ref, repo='my-org/gitops-production'):
    return {'number': number, 'html_url': 'https://github.com/my-org/gitops-production/pull/{0}'.format(number),
            'head': {'ref': ref, 'sha': 'f{0}'.format(number) * 5, 'repo': {'full_name': repo}}}


class TestInFlight:
    def api(self, pulls, checks):
        def answer(path):
            if path.startswith('repos/my-org/gitops-production/pulls'):
                return pulls
            for number, runs in checks.items():
                if '/commits/{0}/check-runs'.format('f{0}'.format(number) * 5) in path:
                    return {'check_runs': [{'name': name, 'status': status, 'conclusion': conclusion}
                                           for name, status, conclusion in runs]}
            raise AssertionError('unexpected path ' + path)
        return answer

    def test_lists_open_release_prs(self):
        api = self.api(
            [release_pr(31, 'release/wallet'), release_pr(32, 'release/dashboard'),
             release_pr(33, 'release/api'), release_pr(40, 'fix-readme'),
             release_pr(41, 'release/fork', repo='someone/gitops-production')],
            {31: [('Release check', 'in_progress', None)],
             32: [('Release check', 'completed', 'failure')],
             33: [('Release check', 'completed', 'success')]})
        assert release_wait.in_flight(settings(), api) == [
            ('api', 33, 'waiting to merge', 'https://github.com/my-org/gitops-production/pull/33'),
            ('dashboard', 32, 'failed checks (Release check), needs a review',
             'https://github.com/my-org/gitops-production/pull/32'),
            ('wallet', 31, 'checks running', 'https://github.com/my-org/gitops-production/pull/31'),
        ]

    def test_lines(self):
        api = self.api([release_pr(31, 'release/wallet'), release_pr(33, 'release/api')],
                       {31: [('Release check', 'in_progress', None)], 33: []})
        assert release_wait.in_flight_lines(settings(), api) == [
            'Not in this release, still on their way (they go out with the next one):',
            '  api     release PR #33, waiting to merge: https://github.com/my-org/gitops-production/pull/33',
            '  wallet  release PR #31, checks running: https://github.com/my-org/gitops-production/pull/31',
        ]

    def test_nothing_open(self):
        assert release_wait.in_flight_lines(settings(), self.api([], {})) == []

    def test_github_error_is_only_a_note(self):
        def api(path):
            raise GithubError('gh: could not connect')
        assert release_wait.in_flight_lines(settings(), api) == [
            "(Couldn't check for releases still on their way: gh: could not connect)"]


class TestPending:
    @pytest.fixture(autouse=True)
    def repo(self, monkeypatch):
        monkeypatch.setattr(release_wait, 'source_repo', lambda config, cwd=None: 'my-org/example-service')

    def test_already_there(self):
        assert release_wait.pending(settings(), api=FakeGithub(HEAD[:12] + DIGEST)) is None

    def test_on_its_way(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'in_progress', None)])
        waiting = release_wait.pending(settings(), api=api)
        assert waiting.target == HEAD
        assert waiting.text() == ('example-service {0} (newest on main). Waiting for CI on {0}:'
                                  ' Build'.format(HEAD[:12]))

    def test_already_failed(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'completed', 'failure')])
        with pytest.raises(ReleaseError, match='Build failure'):
            release_wait.pending(settings(), api=api)

    def test_unknown_doesnt_block(self):
        lines = []
        assert release_wait.pending(settings(), out=lines.append, api=FakeGithub('latest')) is None
        assert lines[0].startswith('Not waiting for example-service')

    def test_github_down_stops(self):
        def api(path):
            raise GithubError('gh: could not connect')
        with pytest.raises(ReleaseError, match='--no-wait'):
            release_wait.pending(settings(), api=api)

    def test_waits_for_the_commit_it_was_given(self):
        polls = {'n': 0}

        def tag():
            polls['n'] += 1
            return (HEAD[:12] if polls['n'] > 2 else OLD[:12]) + DIGEST

        api = FakeGithub(tag, runs=[('Build', 'in_progress', None)])
        waiting = release_wait.pending(settings(), api=api)
        api.heads = [NEWER]  # main moved on; the approved commit is still the one to wait for
        clock = Clock()
        assert release_wait.wait_for(waiting, 60, out=lambda line: None, sleep=clock.sleep,
                                     clock=clock) is True
        assert polls['n'] == 3

    def test_unknown_while_waiting_stops(self):
        api = FakeGithub(OLD[:12] + DIGEST, runs=[('Build', 'in_progress', None)])
        waiting = release_wait.pending(settings(), api=api)
        api.tag = 'latest'
        with pytest.raises(ReleaseError, match="doesn't start with a commit"):
            release_wait.wait_for(waiting, 60, out=lambda line: None, sleep=lambda s: None)


class TestInFlightExclude:
    def test_leaves_out_the_service_being_released(self):
        def api(path):
            if path.startswith('repos/my-org/gitops-production/pulls'):
                return [{'number': n, 'html_url': 'u', 'head': {
                    'ref': 'release/' + name, 'sha': 's',
                    'repo': {'full_name': 'my-org/gitops-production'}}}
                    for n, name in ((1, 'example-service'), (2, 'wallet'))]
            return {'check_runs': []}
        found = release_wait.in_flight(settings(), api, exclude='example-service')
        assert [service for service, _, _, _ in found] == ['wallet']
