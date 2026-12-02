"""
`rdeploy release <config>`: release tags for a config repo Flux follows by tag.

Some configs (production, typically) don't deploy every merge: Flux's
GitRepository follows the newest semver tag (`ref.semver`) of the config's
`gitops_repo`, so a merged pull request waits there until someone tags it.
Release tags look like `v<major>.<YYYYMMDD>.<N>` (`v1.20261203.0`): Flux's
semver library refuses a leading zero, so the date is one number, and N
counts that day's releases from 0. `release_tag_major` in rdeploy.yaml sets
the major (default 1).

`rdeploy release <config>` shows what has merged on the branch since the
newest release tag and, after confirmation, pushes the next tag on the
branch's head. `--rollback` tags the previous release's commit instead (or
`--to <tag>`'s): Flux deploys the highest tag, so a new tag on an older commit
rolls back without moving or deleting any tag. Tags are signed (`git tag -s`)
with your own git signing setup.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from invoke import task

from rdeploy import gitops
from rdeploy.gitops import GitopsError, _run
from rdeploy.utils import confirm

TAG_RE = re.compile(r'^v(?P<major>0|[1-9][0-9]*)\.(?P<date>[1-9][0-9]{7})\.(?P<n>0|[1-9][0-9]*)$')
# Any tag Flux's semver library reads as a version: optional v, one to three
# numbers without leading zeros, optional pre-release and build metadata.
SEMVER_RE = re.compile(r'^v?(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?(?:\.(0|[1-9][0-9]*))?'
                       r'(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$')
DEFAULT_MAJOR = 1


class ReleaseError(Exception):
    pass


# Tags
######
def parse_tag(tag):
    """(major, date, n) for a release tag, or None for any other tag."""
    match = TAG_RE.match(tag)
    if not match:
        return None
    return int(match['major']), int(match['date']), int(match['n'])


def release_tags(tags):
    """The release tags among `tags`, oldest first (by version, not date made)."""
    return sorted((t for t in tags if parse_tag(t)), key=parse_tag)


def next_tag(tags, major=DEFAULT_MAJOR, now=None):
    """
    The next release tag: today's date (UTC) and the next N for it, and
    always higher than every existing release tag.
    """
    now = now or datetime.now(timezone.utc)
    today = int(now.strftime('%Y%m%d'))
    candidate = (major, today, 0)
    existing = [parse_tag(t) for t in release_tags(tags)]
    if existing and max(existing) >= candidate:
        top = max(existing)
        if top[0] > major:
            raise ReleaseError(
                'The newest release tag v{0}.{1}.{2} has a higher major than'
                ' release_tag_major ({major}).'.format(*top, major=major))
        candidate = (major, top[1], top[2] + 1) if top[1] >= today else candidate
    return 'v{0}.{1}.{2}'.format(*candidate)


def higher_tags(tags, tag):
    """
    Other tags that Flux's semver ordering puts above release tag `tag`
    (pre-releases aside, as Flux skips them). If the GitRepository's semver
    range includes one, Flux follows it instead of `tag`.
    """
    planned = parse_tag(tag)
    higher = []
    for other in tags:
        match = SEMVER_RE.match(other)
        if parse_tag(other) or not match or match.group(4):
            continue
        if tuple(int(part or 0) for part in match.group(1, 2, 3)) > planned:
            higher.append(other)
    return sorted(higher)


def previous_release(tags, commit_of, current_commit, is_ancestor, to=None):
    """
    The tag to roll back to: `to` if given, else the newest release tag whose
    commit is an ancestor of the one released now (so rolling back twice goes
    further back, never forward to a commit a rollback left).
    """
    ordered = release_tags(tags)
    if to:
        if to not in ordered:
            raise ReleaseError("'{to}' isn't a release tag (v<major>.<YYYYMMDD>.<N>).".format(to=to))
        if commit_of(to) == current_commit:
            raise ReleaseError('{to} is the commit already released.'.format(to=to))
        if not is_ancestor(commit_of(to), current_commit):
            raise ReleaseError(
                "{to} isn't older than the release running now, and --rollback only goes back."
                ' To release newer commits, run without --rollback.'.format(to=to))
        return to
    for tag in reversed(ordered):
        commit = commit_of(tag)
        if commit != current_commit and is_ancestor(commit, current_commit):
            return tag
    raise ReleaseError('No earlier release on another commit to roll back to.')


# git
#####
def _sign_args():
    """Release tags are always signed, with the user's git signing setup."""
    return ['--sign']


def _git(repo, *args):
    return _run(['git', *args], cwd=repo, capture=True).strip()


def clone_with_tags(settings, dest):
    """A clone with the branch's history and every tag, without file contents."""
    _run(['git', 'clone', '--quiet', '--filter=blob:none', '--no-checkout',
          '--branch', settings.branch, settings.url, dest])
    _run(['git', 'fetch', '--quiet', '--tags', 'origin'], cwd=dest)


def plan_release(repo, settings, rollback=False, to=None, major=DEFAULT_MAJOR, now=None):
    """What to tag: a dict with tag, commit, current (tag) and the log lines."""
    tags = _git(repo, 'tag', '--list').split()
    ordered = release_tags(tags)
    head = _git(repo, 'rev-parse', 'origin/' + settings.branch)

    def commit_of(tag):
        return _git(repo, 'rev-list', '-n', '1', 'refs/tags/' + tag)

    def is_ancestor(older, newer):
        return subprocess.run(['git', 'merge-base', '--is-ancestor', older, newer],
                              cwd=repo).returncode == 0

    current = ordered[-1] if ordered else None
    current_commit = commit_of(current) if current else None
    if rollback:
        if not current:
            raise ReleaseError('No release yet, so nothing to roll back.')
        back_to = previous_release(tags, commit_of, current_commit, is_ancestor, to)
        commit = commit_of(back_to)
        log = _git(repo, 'log', '--oneline', '--no-decorate', commit + '..' + current_commit)
    else:
        if to:
            raise ReleaseError('--to only goes with --rollback.')
        back_to = None
        commit = head
        if commit == current_commit:
            raise ReleaseError('Nothing new: {branch} is the release {tag}.'.format(
                branch=settings.branch, tag=current))
        rng = (current_commit + '..' + commit) if current_commit else commit
        log = _git(repo, 'log', '--oneline', '--no-decorate', rng)
    # Flux reads any tag; only commits on the branch are ever released.
    if commit != head and not is_ancestor(commit, head):
        raise ReleaseError("{commit} ({tag}) isn't on {branch}: only commits on the branch are"
                           ' released.'.format(commit=commit[:12], tag=back_to, branch=settings.branch))
    tag = next_tag(tags, major, now)
    return {
        'tag': tag,
        'commit': commit,
        'current': current,
        'back_to': back_to,
        'log': log.splitlines(),
        'higher': higher_tags(tags, tag),
    }


def describe(settings, plan, rollback):
    lines = ['{repo} ({config})'.format(repo=settings.repo, config=settings.config),
             'Released now: {0}'.format(plan['current'] or 'nothing yet')]
    if rollback:
        lines.append('Rolling back to {back} ({commit}). Undoes:'.format(
            back=plan['back_to'], commit=plan['commit'][:12]))
    else:
        lines.append('New on {branch} since then:'.format(branch=settings.branch))
    lines += ['  ' + line for line in plan['log']] or ['  (no commits)']
    lines.append('Next tag: {tag} on {commit}'.format(tag=plan['tag'], commit=plan['commit'][:12]))
    if plan.get('higher'):
        lines.append('Warning: {tags} sort above {tag}. If the GitRepository\'s semver range includes'
                     ' them, Flux follows them instead of this release (or stays stuck on one whose'
                     ' signature fails). Narrow the range or remove them.'.format(
                         tags=', '.join(plan['higher']), tag=plan['tag']))
    return '\n'.join(lines)


def make_release(settings, rollback=False, to=None, yes=False, dry_run=False,
                 major=DEFAULT_MAJOR, now=None):
    workdir = tempfile.mkdtemp(prefix='rdeploy-release-')
    try:
        repo = os.path.join(workdir, 'repo')
        print('Cloning {repo} ({branch})...'.format(repo=settings.repo, branch=settings.branch))
        clone_with_tags(settings, repo)
        plan = plan_release(repo, settings, rollback, to, major, now)
        print('\n' + describe(settings, plan, rollback) + '\n')
        if dry_run:
            print('Dry run: nothing tagged.')
            return plan
        if not yes:
            confirm('Push {tag}? Flux deploys it within a minute. (y/n)\n'.format(tag=plan['tag']))
        message = ('Roll back to {back}'.format(back=plan['back_to']) if rollback
                   else 'Release {tag}'.format(tag=plan['tag']))
        _run(['git', 'tag', *_sign_args(), '--message', message, plan['tag'], plan['commit']],
             cwd=repo)
        _run(['git', 'push', '--quiet', 'origin', 'refs/tags/' + plan['tag']], cwd=repo)
        print('Pushed {tag}. Watch it: flux get helmreleases -n {ns}'.format(
            tag=plan['tag'], ns=settings.namespace or '<namespace>'))
        return plan
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@task(default=True, help={
    'config': 'Config name in rdeploy.yaml with a gitops_repo Flux follows by tag (e.g. production)',
    'rollback': "Tag the previous release's commit instead of the branch head",
    'to': 'With --rollback: the release tag to go back to (default: the previous one)',
    'yes': "Don't ask before pushing the tag",
    'dry-run': 'Only show what would be tagged',
})
def release(ctx, config, rollback=False, to=None, yes=False, dry_run=False):
    """
    Push the next release tag to a config repo Flux follows by tag.
    """
    settings = gitops.load_settings(config)
    if settings.direct_push:
        sys.exit("Config '{config}' deploys every push to {branch} (gitops_direct_push),"
                 " so it has no release tags.".format(config=config, branch=settings.branch))
    major = int(settings.config_dict.get('release_tag_major', DEFAULT_MAJOR))
    try:
        make_release(settings, rollback=rollback, to=to, yes=yes, dry_run=dry_run, major=major)
    except (ReleaseError, GitopsError) as err:
        sys.exit(str(err))
