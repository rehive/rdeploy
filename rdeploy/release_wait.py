"""
`rdeploy release` waits for the merge you just made.

A merge to a service's main branch reaches the config repo a while later: CI
builds and pushes the image, opens (or updates) a release pull request that
points `apps/<service>/values.yaml` at it, and that pull request is merged.
Tagging before then releases the previous image. So before it tags,
`rdeploy release` checks that the newest commit on the service's main branch
is in the config repo, and if it isn't yet, waits for it:

- the service repo is the GitHub repo you run rdeploy in (its `origin`
  remote), or `release_source_repo` in the config; its branch is the repo's
  default branch, or `release_source_branch`
- it's in the config repo once the image tag there (`image.tag` in
  `apps/<service>/values.yaml`) starts with that commit or a newer one, the
  way CI tags images (`<commit>` or `<commit>@sha256:...`)
- while waiting it stops, without tagging, when a CI run for the commit fails,
  when the release pull request (`release/<service>`) has a failed check (a
  person has to review it), or when nothing is left running but the image
  still hasn't arrived

When it has to wait, it asks first: it shows what is on the config repo's
branch now plus the commit it's waiting for, and you approve that before it
waits. Once the commit arrives it pushes the tag without asking again, unless
something you didn't see has landed in the meantime (rdeploy/release.py,
`unexpected`). Nothing is tagged until the end, so stopping it (or the laptop
sleeping) loses nothing: run it again. `--no-wait` releases what's there now.
"""
import base64
import json
import os
import re
import subprocess
import sys
import time

import yaml

from rdeploy.release import GithubError, ReleaseError, _clean

POLL_SECONDS = 15
DEFAULT_TIMEOUT_MINUTES = 60
# How long there can be neither a CI run nor a release pull request before
# deciding nothing is on its way.
GRACE_SECONDS = 180
FAILED = ('failure', 'cancelled', 'timed_out', 'startup_failure', 'action_required')
COMMIT_PREFIX = re.compile(r'^([0-9a-f]{7,40})(?:$|[@:_.-])')
REMOTE_RE = re.compile(r'github\.com[:/](?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$')


class Unknown(Exception):
    """Can't tell what to wait for: release what's there, with a note."""


# GitHub
########
def gh_api(path):
    """GET a GitHub REST path with `gh api` (gh's own login): the parsed JSON."""
    try:
        result = subprocess.run(['gh', 'api', '-H', 'Accept: application/vnd.github+json', path],
                                text=True, capture_output=True, timeout=60)
    except FileNotFoundError:
        raise GithubError("gh isn't installed")
    except subprocess.TimeoutExpired:
        raise GithubError('gh api timed out')
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip().splitlines()
        raise GithubError(detail[-1] if detail else 'gh api failed (exit {0})'.format(result.returncode))
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise GithubError("gh api didn't return JSON")


def _not_found(err):
    return 'HTTP 404' in str(err) or 'Not Found' in str(err)


# What to wait for
##################
def source_repo(config_dict, cwd=None):
    """The service's GitHub repo, owner/name: `release_source_repo`, else the origin remote's."""
    configured = config_dict.get('release_source_repo')
    if configured:
        return str(configured)
    result = subprocess.run(['git', 'remote', 'get-url', 'origin'], cwd=cwd, text=True,
                            capture_output=True)
    match = REMOTE_RE.search(result.stdout.strip()) if result.returncode == 0 else None
    if not match:
        raise Unknown("this directory's origin isn't a GitHub repo (set release_source_repo)")
    return match['repo']


def released_commit(tag):
    """The commit an image tag names (`<commit>` or `<commit>@sha256:...`), else None."""
    match = COMMIT_PREFIX.match(str(tag or ''))
    return match.group(1) if match else None


def _dig(data, dotted):
    for key in dotted.split('.'):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


class Source:
    """The service repo's side: its branch head, CI runs, and what the config repo holds."""

    def __init__(self, settings, repo, branch=None, api=gh_api, tag_key='image.tag'):
        self.settings = settings
        self.repo = repo
        self.api = api
        self.tag_key = tag_key
        self.branch = branch or api('repos/{0}'.format(repo))['default_branch']
        self.values_path = '{0}/values.yaml'.format(settings.app_dir)
        self.pr_branch = 'release/{0}'.format(settings.service)

    def head(self):
        return self.api('repos/{0}/commits/{1}'.format(self.repo, self.branch))['sha']

    def config_tag(self):
        """The image tag in the config repo's values, on its branch."""
        try:
            content = self.api('repos/{0}/contents/{1}?ref={2}'.format(
                self.settings.repo, self.values_path, self.settings.branch))
        except GithubError as err:
            if _not_found(err):
                raise Unknown('{0} has no {1}'.format(self.settings.repo, self.values_path))
            raise
        try:
            values = yaml.safe_load(base64.b64decode(content.get('content') or ''))
        except (yaml.YAMLError, ValueError):
            raise Unknown("can't read {0}".format(self.values_path))
        return _dig(values, self.tag_key)

    def includes(self, released, commit):
        """True if `released` is `commit` or a newer commit on top of it."""
        if commit.startswith(released) or released.startswith(commit):
            return True
        try:
            compare = self.api('repos/{0}/compare/{1}...{2}'.format(self.repo, commit, released))
        except GithubError as err:
            if _not_found(err):
                return False
            raise
        return compare.get('status') in ('identical', 'ahead')

    def runs(self, sha):
        """CI runs that a push of `sha` started: [(name, status, conclusion, url)]."""
        data = self.api('repos/{0}/actions/runs?head_sha={1}&event=push&per_page=100'.format(
            self.repo, sha))
        return [(_clean(run.get('name') or run.get('path') or 'workflow', 60), run.get('status'),
                 run.get('conclusion'), run.get('html_url')) for run in data.get('workflow_runs') or []]

    def release_pr(self):
        """The open release pull request in the config repo: (number, url, failed checks), or None."""
        owner = self.settings.repo.split('/')[0]
        pulls = self.api('repos/{0}/pulls?state=open&head={1}:{2}'.format(
            self.settings.repo, owner, self.pr_branch))
        if not pulls:
            return None
        pr = pulls[0]
        checks = self.api('repos/{0}/commits/{1}/check-runs?per_page=100'.format(
            self.settings.repo, pr['head']['sha']))
        failed = sorted({_clean(run.get('name'), 60) for run in checks.get('check_runs') or []
                         if run.get('status') == 'completed' and run.get('conclusion') in FAILED})
        return pr['number'], pr.get('html_url'), failed


# Waiting
#########
class Wait:
    """One look at where the newest commit is. `ready` once the config repo has it."""

    def __init__(self, ready, line, problem=None):
        self.ready = ready
        self.line = line
        self.problem = problem


def look(source, target):
    """Where `target` (a commit on the service's branch) is on its way to the config repo."""
    tag = source.config_tag()
    released = released_commit(tag)
    if released is None:
        raise Unknown("{0} in {1} doesn't start with a commit".format(source.tag_key, source.values_path))
    if source.includes(released, target):
        return Wait(True, '{0} {1} is in {2}.'.format(source.settings.service, target[:12],
                                                      source.settings.repo))
    head = source.head()
    runs = source.runs(head)
    failed = [run for run in runs if run[1] == 'completed' and run[2] in FAILED]
    if failed:
        name, _, conclusion, url = failed[0]
        return Wait(False, '', '{name} {conclusion} for {sha}: {url}'.format(
            name=name, conclusion=conclusion, sha=head[:12], url=url))
    pr = source.release_pr()
    if pr and pr[2]:
        number, url, checks = pr
        return Wait(False, '', 'release PR #{n} has failed checks ({checks}), so it needs a'
                    ' review before it merges: {url}'.format(n=number, checks=', '.join(checks), url=url))
    running = [run for run in runs if run[1] != 'completed']
    if running:
        line = 'Waiting for CI on {sha}: {names}'.format(
            sha=head[:12], names=', '.join(run[0] for run in running))
    elif pr:
        line = 'Waiting for release PR #{0} to merge: {1}'.format(pr[0], pr[1])
    else:
        line = 'Waiting for the release PR for {0}'.format(head[:12])
    return Wait(False, line)


def notify(message, title='rdeploy release'):
    """A terminal bell, and a desktop notification on macOS. Best effort."""
    sys.stderr.write('\a')
    sys.stderr.flush()
    if sys.platform != 'darwin':
        return
    script = 'display notification {0} with title {1}'.format(
        json.dumps(_clean(message, 200)), json.dumps(title))
    try:
        subprocess.run(['osascript', '-e', script], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _keep_awake():
    """Keep a Mac from sleeping while this process runs (`caffeinate`), or None."""
    if sys.platform != 'darwin':
        return None
    try:
        return subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def wait_for_source(source, timeout_minutes=DEFAULT_TIMEOUT_MINUTES, sleep=time.sleep,
                    clock=time.monotonic, out=print, target=None):
    """
    Wait until the config repo holds `target`, by default the service branch's
    newest commit as it was when this started. True if it had to wait. Raises
    ReleaseError when something on the way failed, or on timeout.
    """
    target = target or source.head()
    start = clock()
    waited = False
    shown = None
    shown_at = 0
    awake = None
    try:
        while True:
            state = look(source, target)
            if state.ready:
                if waited:
                    out(state.line)
                return waited
            if state.problem:
                raise ReleaseError('Not tagging: {0}. Nothing was tagged; fix it and run'
                                   ' `rdeploy release` again, or release what is there now with'
                                   ' --no-wait.'.format(state.problem))
            elapsed = clock() - start
            if elapsed > timeout_minutes * 60:
                raise ReleaseError('Not tagging: gave up after {0} minutes. {1}. Run it again to'
                                   ' keep waiting, or --no-wait.'.format(timeout_minutes, state.line))
            if not waited:
                out('{service} {sha} (newest on {branch}) isn\'t in {repo} yet. Waiting for it;'
                    ' nothing is tagged until it arrives, so Ctrl-C is safe.'.format(
                        service=source.settings.service, sha=target[:12], branch=source.branch,
                        repo=source.settings.repo))
                awake = _keep_awake()
                waited = True
            if state.line != shown:
                out('  ' + state.line)
                shown = state.line
                shown_at = elapsed
            if (state.line.startswith('Waiting for the release PR')
                    and elapsed - shown_at > GRACE_SECONDS):
                raise ReleaseError('Not tagging: no CI run is going and there is no release PR'
                                   ' for {0}, so nothing is on its way. Check the service\'s CI,'
                                   ' or release what is there now with --no-wait.'.format(target[:12]))
            sleep(POLL_SECONDS)
    finally:
        if awake:
            awake.terminate()


def source_for(settings, cwd=None, api=gh_api):
    """The Source for a config, or raises Unknown when it can't tell."""
    config = settings.config_dict
    repo = source_repo(config, cwd)
    try:
        return Source(settings, repo, config.get('release_source_branch'), api=api)
    except GithubError as err:
        if _not_found(err):
            raise Unknown('no GitHub repo {0} (set release_source_repo)'.format(repo))
        raise


def _github_failed(settings, err):
    return ReleaseError("Couldn't check whether {service}'s newest commit is in {repo}"
                        ' ({err}). Check `gh auth status`, or release what is there now with'
                        ' --no-wait.'.format(service=settings.service, repo=settings.repo,
                                             err=_clean(str(err), 200)))


class Pending:
    """The service's newest commit, not in the config repo yet but on its way."""

    def __init__(self, source, target, line):
        self.source = source
        self.target = target
        self.line = line

    def text(self):
        return '{service} {sha} (newest on {branch}). {line}'.format(
            service=self.source.settings.service, sha=self.target[:12],
            branch=self.source.branch, line=self.line)


def pending(settings, out=print, **kwargs):
    """
    The service's newest commit as a Pending when it isn't in the config repo
    yet, else None (it's there, or there's nothing to wait for). Raises
    ReleaseError when something on its way already failed.
    """
    try:
        source = source_for(settings, **{k: v for k, v in kwargs.items() if k in ('cwd', 'api')})
        target = source.head()
        state = look(source, target)
    except Unknown as why:
        out("Not waiting for {0}: {1}.".format(settings.service, why))
        return None
    except GithubError as err:
        raise _github_failed(settings, err)
    if state.ready:
        return None
    if state.problem:
        raise ReleaseError('Not tagging: {0}. Nothing was tagged; fix it and run'
                           ' `rdeploy release` again, or release what is there now with'
                           ' --no-wait.'.format(state.problem))
    return Pending(source, target, state.line)


def wait_for(waiting, timeout_minutes, out=print, **kwargs):
    """Wait for a Pending to reach the config repo; ReleaseError if it can't."""
    try:
        return wait_for_source(waiting.source, timeout_minutes, out=out, target=waiting.target,
                               **{k: v for k, v in kwargs.items() if k in ('sleep', 'clock')})
    except Unknown as why:
        raise ReleaseError('Not tagging: {0}.'.format(why))
    except GithubError as err:
        raise _github_failed(settings=waiting.source.settings, err=err)


def check_source(settings, timeout_minutes, wait=True, out=print, **kwargs):
    """
    Before planning a release: wait for the service's newest commit (or, with
    wait=False, only say whether it's there). True if it waited.
    """
    try:
        source = source_for(settings, **{k: v for k, v in kwargs.items() if k in ('cwd', 'api')})
        if not wait:
            target = source.head()
            state = look(source, target)
            if not state.ready:
                out('Note: {service} {sha} (newest on {branch}) isn\'t in {repo} yet, so this'
                    ' release wouldn\'t include it. {why}'.format(
                        service=settings.service, sha=target[:12], branch=source.branch,
                        repo=settings.repo, why=state.problem or state.line))
            return False
        return wait_for_source(source, timeout_minutes, out=out,
                               **{k: v for k, v in kwargs.items() if k in ('sleep', 'clock')})
    except Unknown as why:
        out("Not waiting for {0}: {1}.".format(settings.service, why))
        return False
    except GithubError as err:
        raise _github_failed(settings, err)


# Other services on their way
#############################
RELEASE_PR_PREFIX = 'release/'


def in_flight(settings, api=gh_api, prefix=RELEASE_PR_PREFIX, exclude=None):
    """
    Open release pull requests in the config repo (branches `release/<service>`
    in the repo itself): [(service, number, state, url)]. They aren't in a tag
    made now; each goes out with the first release after it merges.
    """
    pulls = api('repos/{0}/pulls?state=open&per_page=100'.format(settings.repo))
    found = []
    for pr in pulls or []:
        head = pr.get('head') or {}
        ref = head.get('ref') or ''
        if not ref.startswith(prefix) or (head.get('repo') or {}).get('full_name') != settings.repo:
            continue
        checks = api('repos/{0}/commits/{1}/check-runs?per_page=100'.format(
            settings.repo, head.get('sha'))).get('check_runs') or []
        failed = sorted({_clean(run.get('name'), 60) for run in checks
                         if run.get('status') == 'completed' and run.get('conclusion') in FAILED})
        if failed:
            state = 'failed checks ({0}), needs a review'.format(', '.join(failed))
        elif any(run.get('status') != 'completed' for run in checks):
            state = 'checks running'
        else:
            state = 'waiting to merge'
        if ref[len(prefix):] == exclude:
            continue
        found.append((_clean(ref[len(prefix):], 60), pr.get('number'), state, pr.get('html_url')))
    return sorted(found)


def in_flight_lines(settings, api=gh_api, exclude=None):
    """
    What to print about release pull requests still open: [] when there are
    none. `exclude`: a service whose release this one waits for.
    """
    try:
        found = in_flight(settings, api, exclude=exclude)
    except GithubError as err:
        return ["(Couldn't check for releases still on their way: {0})".format(_clean(str(err), 200))]
    if not found:
        return []
    width = max(len(service) for service, _, _, _ in found)
    lines = ['Not in this release, still on their way (they go out with the next one):']
    lines += ['  {service}  release PR #{n}, {state}: {url}'.format(
        service=service.ljust(width), n=number, state=state, url=url)
        for service, number, state, url in found]
    return lines
