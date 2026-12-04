"""
`rdeploy release <config>`: release tags for a config repo Flux follows by tag.

Some configs (production, typically) don't deploy every merge: Flux's
GitRepository follows the newest semver tag (`ref.semver`) of the config's
`gitops_repo`, so a merged pull request waits there until someone tags it.
Release tags look like `v<major>.<YYYYMMDD>.<N>` (`v1.20261203.0`): Flux's
semver library refuses a leading zero, so the date is one number, and N
counts that day's releases from 0. `release_tag_major` in rdeploy.yaml sets
the major (default 1).

`rdeploy release <config>` lists the pull requests merged on the branch
since the newest release tag, grouped by the service directory they change
(one tag releases the whole repo), with who approved each, and after
confirmation pushes the next tag on the branch's head. Review happens on the pull
requests: this is the last look before Flux deploys. It refuses to tag when
a commit reached the branch without a human approval of what was merged,
unless the commit only changes image references (an image release a bot
merged, say). `--allow-unreviewed "<reason>"` overrides that, and the reason
goes in the tag message with the list. When GitHub can't be reached it
refuses too, with the same override.

It also makes sure the newest commit on the service's own main branch (the
repo it runs in) has reached the config repo, so "merge, then `rdeploy
release`" releases that merge (rdeploy/release_wait.py; `--no-wait` skips
it). If it hasn't yet, you approve the list plus that commit first; rdeploy
waits, then pushes without asking again unless something else landed on the
branch meanwhile (`unexpected`), in which case it asks again. Release pull requests still open for other services are listed
as not in this release. If GitHub refuses the tag because a status the tag rules require
isn't on the commit yet, it retries the push for a few minutes.

`--rollback` tags the previous release's commit instead (or `--to <tag>`'s):
Flux deploys the highest tag, so a new tag on an older commit rolls back
without moving or deleting any tag. Tags are signed (`git tag -s`) with your
own git signing setup.
"""
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone

import yaml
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

GITHUB_URL = 'https://github.com/{repo}'
# YAML keys whose values are image references, as dotted paths matched
# against the end of a changed key's path (list positions don't count):
# `image` matches `spec.template.spec.containers[0].image`, `image.tag`
# matches `image.tag` in Helm values. `release_image_keys` overrides them.
DEFAULT_IMAGE_KEYS = ('image', 'image.repository', 'image.registry', 'image.tag', 'image.digest')
YAML_SUFFIXES = ('.yaml', '.yml')
# A service's directory, as a pattern of path segments (`*` stays within one):
# a commit is listed under each service whose files it changes.
# `release_service_dirs` overrides it.
DEFAULT_SERVICE_DIRS = ('apps/*',)
# Files Flux never applies. A commit that only changes these (or nothing) is
# listed last, apart. Patterns match the whole path, and `*` crosses `/`.
# `release_undeployed_paths` overrides them.
DEFAULT_UNDEPLOYED_PATHS = ('.github/*', 'docs/*', 'scripts/*', '*.md', 'CODEOWNERS', 'LICENSE')
UNDEPLOYED = 'Not deployed'
# Commits per GraphQL query; each brings up to 10 pull requests and their reviews.
QUERY_CHUNK = 50
TITLE_MAX = 72
# A push GitHub refuses because a required status isn't on the commit yet (one
# that marks commits after they merge, say) is retried this long.
PUSH_RETRY_SECONDS = 300
PUSH_RETRY_EVERY = 15

# How a commit's diff reads (only worked out for commits without an approval).
IMAGE_ONLY = 'image only'
NO_CHANGES = 'no file changes'
OTHER = 'other'


class ReleaseError(Exception):
    pass


class GithubError(Exception):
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


# GitHub: which pull request made each commit, and who approved it
##################################################################
PULL_REQUEST_FIELDS = (
    'number title mergedAt baseRefName headRefOid author { login }'
    ' mergedBy { __typename login } mergeCommit { oid }'
    ' reviews(last: 100) { nodes { state author { __typename login } commit { oid } } }')
# A reviewer's latest one of these is their verdict; comments don't change it.
VERDICTS = ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED')


def _gh_graphql(query, variables):
    """Run a GraphQL query with `gh api graphql` (gh's own login): its data."""
    cmd = ['gh', 'api', 'graphql', '-f', 'query=' + query]
    for name, value in variables.items():
        cmd += ['-f', '{0}={1}'.format(name, value)]
    try:
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=60)
    except FileNotFoundError:
        raise GithubError("gh isn't installed")
    except subprocess.TimeoutExpired:
        raise GithubError('gh api timed out')
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip().splitlines()
        raise GithubError(detail[-1] if detail else 'gh api failed (exit {0})'.format(result.returncode))
    try:
        body = json.loads(result.stdout)
    except ValueError:
        raise GithubError("gh api didn't return JSON")
    if body.get('errors') or not body.get('data'):
        errors = body.get('errors') or [{}]
        raise GithubError(errors[0].get('message') or 'no data from GitHub')
    return body['data']


def pull_requests(repo, shas):
    """{sha: [pull request, ...]}: the pull requests GitHub links to each commit."""
    owner, _, name = repo.partition('/')
    found = {}
    for start in range(0, len(shas), QUERY_CHUNK):
        chunk = shas[start:start + QUERY_CHUNK]
        params = ''.join(', $c{0}: GitObjectID!'.format(i) for i in range(len(chunk)))
        objects = ' '.join(
            'c{0}: object(oid: $c{0}) {{ ... on Commit {{ associatedPullRequests(first: 10)'
            ' {{ nodes {{ {fields} }} }} }} }}'.format(i, fields=PULL_REQUEST_FIELDS)
            for i in range(len(chunk)))
        query = ('query($owner: String!, $name: String!{params}) {{'
                 ' repository(owner: $owner, name: $name) {{ {objects} }} }}'
                 .format(params=params, objects=objects))
        variables = {'owner': owner, 'name': name}
        variables.update(('c{0}'.format(i), sha) for i, sha in enumerate(chunk))
        repository = _gh_graphql(query, variables).get('repository')
        if repository is None:
            raise GithubError('no repository {repo} on GitHub'.format(repo=repo))
        for i, sha in enumerate(chunk):
            commit = repository.get('c{0}'.format(i)) or {}
            found[sha] = (commit.get('associatedPullRequests') or {}).get('nodes') or []
    return found


def merged_pull_request(candidates, sha, branch):
    """
    The pull request whose merge made `sha` on `branch` (a squash or merge
    commit), or None. A pull request that only contains the commit doesn't
    count: what it approved may not be what reached the branch.
    """
    for pr in candidates:
        if (pr.get('mergedAt') and pr.get('baseRefName') == branch
                and (pr.get('mergeCommit') or {}).get('oid') == sha):
            return pr
    return None


def approvals(pr):
    """
    (approvers, earlier): people whose latest review approves the commit that
    was merged, and people whose latest review approves an earlier commit.
    Bots and the author don't count.
    """
    author = (pr.get('author') or {}).get('login')
    latest = {}
    for review in (pr.get('reviews') or {}).get('nodes') or []:
        who = review.get('author') or {}
        if who.get('__typename') != 'User' or who.get('login') == author:
            continue
        if review.get('state') in VERDICTS:
            latest[who['login']] = review
    approving = {login: review for login, review in latest.items() if review['state'] == 'APPROVED'}
    approvers = sorted(login for login, review in approving.items()
                       if (review.get('commit') or {}).get('oid') == pr.get('headRefOid'))
    earlier = sorted(set(approving) - set(approvers))
    return approvers, earlier


# Image-only commits
####################
class _YamlLoader(yaml.SafeLoader):
    """
    SafeLoader that refuses duplicate keys: parsers disagree on which one
    wins, so the change rdeploy reads might not be the one deployed.
    """

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == 'tag:yaml.org,2002:merge':
                    continue
                key = self.construct_object(key_node, deep=True)
                try:
                    duplicate = key in seen
                    seen.add(key)
                except TypeError:
                    duplicate = True
                if duplicate:
                    raise yaml.constructor.ConstructorError(
                        None, None, 'duplicate or unhashable key', key_node.start_mark)
        return super().construct_mapping(node, deep)


def _load_yaml(text):
    return list(yaml.load_all(text, Loader=_YamlLoader))


def _differences(old, new, path=()):
    """(path, old, new) where two loaded YAML values differ; list positions are ints in path."""
    if isinstance(old, dict) and isinstance(new, dict):
        for key in list(old) + [k for k in new if k not in old]:
            step = path + (str(key),)
            if key in old and key in new:
                yield from _differences(old[key], new[key], step)
            else:
                yield step, old.get(key), new.get(key)
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for i, (a, b) in enumerate(zip(old, new)):
            yield from _differences(a, b, path + (i,))
    elif type(old) is not type(new) or old != new:
        yield path, old, new


def _is_image_key(path, image_keys):
    keys = tuple(step for step in path if isinstance(step, str))
    return any(len(keys) >= len(key) and keys[-len(key):] == key for key in image_keys)


def _scalar(value):
    return not isinstance(value, (dict, list))


def image_changes(old_text, new_text, image_keys):
    """
    The new values if every difference between two YAML files is an image
    reference's value, else None.
    """
    try:
        old, new = _load_yaml(old_text), _load_yaml(new_text)
        values = []
        for path, a, b in _differences(old, new):
            if not (_is_image_key(path, image_keys) and _scalar(a) and _scalar(b)):
                return None
            values.append(b)
        return values
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        return None


def image_only_yaml(old_text, new_text, image_keys):
    """True if every difference between two YAML files is an image reference's value."""
    return image_changes(old_text, new_text, image_keys) is not None


KEY_LINE = re.compile(r'''^\s*(?:-\s+)?(?P<key>[A-Za-z0-9_.-]+|"[^"\\]*"|'[^']*')\s*:(?:\s|$)''')


def _image_line(line, image_keys):
    """
    A changed line may only be blank, a comment, or `<key>: value` for the
    last key of an image path. (The YAML comparison already says it's an image
    reference; this also rules out edits two YAML parsers read differently.)
    """
    stripped = line.strip()
    if not stripped or stripped.startswith('#'):
        return True
    match = KEY_LINE.match(line)
    return bool(match) and match['key'].strip('"\'') in {key[-1] for key in image_keys}


def _changed_lines(diff):
    """The added and removed lines of a `git diff --unified=0`."""
    in_hunk = False
    for line in diff.split('\n'):
        if line.startswith('diff --git '):
            in_hunk = False
        elif line.startswith('@@'):
            in_hunk = True
        elif in_hunk and line[:1] in ('+', '-'):
            yield line[1:].rstrip('\r')


def _first_parent(repo, sha):
    parents = _git(repo, 'rev-list', '--parents', '-n', '1', sha).split()[1:]
    return parents[0] if parents else None


def _changed_files(repo, parent, sha):
    """(old mode, new mode, old blob, new blob, status, path) for each file the commit changes."""
    out = _run(['git', 'diff-tree', '-r', '-z', '--no-renames', parent, sha], cwd=repo, capture=True)
    fields = out.split('\0')
    entries = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        old_mode, new_mode, old_blob, new_blob, status = meta.lstrip(':').split()
        entries.append((old_mode, new_mode, old_blob, new_blob, status, path))
    return entries


def _yaml_edit(entry):
    old_mode, new_mode, _, _, status, path = entry
    return status == 'M' and old_mode == new_mode == '100644' and path.endswith(YAML_SUFFIXES)


def diff_kind(repo, sha, image_keys):
    """
    (IMAGE_ONLY, new image values) if the commit (against its first parent)
    only edits image references in YAML files, (NO_CHANGES, []) if it changes
    no file, else (OTHER, []).
    """
    parent = _first_parent(repo, sha)
    if not parent:
        return OTHER, []
    entries = _changed_files(repo, parent, sha)
    if not entries:
        return NO_CHANGES, []
    if not all(_yaml_edit(entry) for entry in entries):
        return OTHER, []
    diff = _run(['git', 'diff', '--unified=0', '--no-color', '--no-ext-diff', '--no-renames',
                 parent, sha], cwd=repo, capture=True)
    if not all(_image_line(line, image_keys) for line in _changed_lines(diff)):
        return OTHER, []
    images = []
    for _, _, old_blob, new_blob, _, _ in entries:
        old = _run(['git', 'cat-file', 'blob', old_blob], cwd=repo, capture=True)
        new = _run(['git', 'cat-file', 'blob', new_blob], cwd=repo, capture=True)
        values = image_changes(old, new, image_keys)
        if values is None:
            return OTHER, []
        images += values
    return IMAGE_ONLY, images


def classify_diff(repo, sha, image_keys):
    """IMAGE_ONLY, NO_CHANGES or OTHER: see diff_kind."""
    return diff_kind(repo, sha, image_keys)[0]


def _prefetch_blobs(repo, shas):
    """
    The clone has no file contents (--filter=blob:none), and git fetches a
    missing one on first use, one round trip per commit. Fetch the YAML files
    these commits edit in one go instead. Best effort: on failure git still
    fetches them as they're read.
    """
    promisor = subprocess.run(['git', 'config', '--get', 'remote.origin.promisor'], cwd=repo,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if promisor.stdout.strip() != 'true':
        return
    blobs = set()
    for sha in shas:
        parent = _first_parent(repo, sha)
        if parent:
            blobs.update(blob for entry in _changed_files(repo, parent, sha) if _yaml_edit(entry)
                         for blob in entry[2:4])
    if blobs:
        subprocess.run(['git', '-c', 'fetch.negotiationAlgorithm=noop', 'fetch', '--quiet',
                        '--no-tags', '--no-write-fetch-head', '--recurse-submodules=no',
                        '--filter=blob:none', '--stdin', 'origin'],
                       cwd=repo, input='\n'.join(sorted(blobs)) + '\n', text=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# What's released
#################
def _clean(text, limit=TITLE_MAX):
    """One line of printable text: titles come from anyone who can open a pull request."""
    text = ''.join(' ' if unicodedata.category(c)[0] == 'C' else c for c in text or '')
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def _actor(actor):
    if not actor or not actor.get('login'):
        return 'unknown'
    login = _clean(actor['login'])
    return login + '[bot]' if actor.get('__typename') == 'Bot' and not login.endswith('[bot]') else login


def _short_image(value):
    """An image value as it's worth reading: no registry or org, ids cut to 12 characters."""
    text = str(value).rsplit('/', 1)[-1]
    return _clean(re.sub(r'([0-9a-f]{12})[0-9a-f]+', r'\1', text), limit=40)


def _short_images(values, most=3):
    shown = []
    for value in values:
        short = _short_image(value) if value is not None else ''
        if short and short not in shown:
            shown.append(short)
    if len(shown) > most:
        shown[most - 1:] = ['{0} more'.format(len(shown) - most + 1)]
    return ' and '.join(shown)


class Change:
    """A commit on the branch since the last release, and how it got there."""

    def __init__(self, sha, subject, pr=None, approvers=(), earlier=(), diff=None, images=()):
        self.sha = sha
        self.subject = subject
        self.pr = pr
        self.approvers = list(approvers)
        self.earlier = list(earlier)
        self.diff = diff
        self.images = list(images)

    @property
    def name(self):
        return '#{0}'.format(self.pr['number']) if self.pr else self.sha[:12]

    @property
    def reviewed(self):
        """Approved by a person, or nothing for one to approve but image references."""
        return bool(self.approvers) or self.diff in (IMAGE_ONLY, NO_CHANGES)

    def status(self):
        if self.approvers:
            return 'approved by ' + ', '.join(_clean(login) for login in self.approvers)
        how = ('merged by ' + _actor(self.pr.get('mergedBy'))) if self.pr else 'no pull request'
        images = _short_images(self.images) if self.diff == IMAGE_ONLY else ''
        if images:
            return '{0}: {1}, {2}'.format(self.diff, images, how)
        if self.diff in (IMAGE_ONLY, NO_CHANGES):
            return '{0}, {1}'.format(self.diff, how)
        status = 'NOT APPROVED, ' + how
        if self.earlier:
            status += '; {0} approved an earlier commit'.format(
                ', '.join(_clean(login) for login in self.earlier))
        return status

    def text(self):
        title = (self.pr.get('title') if self.pr else None) or self.subject
        return '{name} {title}'.format(name=self.name, title=_clean(title))


def check_changes(repo, settings, commits, image_keys):
    """A Change for each (sha, subject): its pull request, approvers and, if unapproved, its diff."""
    found = pull_requests(settings.repo, [sha for sha, _ in commits])
    changes = []
    for sha, subject in commits:
        pr = merged_pull_request(found.get(sha, []), sha, settings.branch)
        approvers, earlier = approvals(pr) if pr else ([], [])
        changes.append(Change(sha, subject, pr, approvers, earlier))
    unapproved = [change for change in changes if not change.approvers]
    _prefetch_blobs(repo, [change.sha for change in unapproved])
    for change in unapproved:
        change.diff, change.images = diff_kind(repo, change.sha, image_keys)
    return changes


def image_keys_setting(config_dict):
    """`release_image_keys` from the config as tuples of keys, or the defaults."""
    keys = config_dict.get('release_image_keys')
    if keys is None:
        keys = DEFAULT_IMAGE_KEYS
    if (not isinstance(keys, (list, tuple))
            or not all(isinstance(key, str) and key.strip('.') for key in keys)):
        raise ReleaseError('release_image_keys must be a list of dotted YAML key paths,'
                           ' e.g. [image, image.tag].')
    return tuple(tuple(key.strip('.').split('.')) for key in keys)


# Grouping by service
#####################
SERVICE, OTHER_PATH = 'service', 'other'


class Layout:
    """Where a config repo keeps each service's files, and which files Flux never applies."""

    def __init__(self, service_dirs=DEFAULT_SERVICE_DIRS, undeployed=DEFAULT_UNDEPLOYED_PATHS):
        self.service_dirs = [tuple(pattern.strip('/').split('/')) for pattern in service_dirs]
        self.undeployed = tuple(undeployed)

    def group(self, path):
        """
        (SERVICE, its directory) for a file in a service directory, else
        (OTHER_PATH, its top-level directory or file); None if Flux never applies it.
        """
        parts = path.split('/')
        for pattern in self.service_dirs:
            if len(parts) > len(pattern) and all(
                    fnmatch.fnmatchcase(part, segment) for part, segment in zip(parts, pattern)):
                return SERVICE, '/'.join(parts[:len(pattern)])
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in self.undeployed):
            return None
        return OTHER_PATH, parts[0] + ('/' if len(parts) > 1 else '')


def _patterns(config_dict, key, default):
    patterns = config_dict.get(key)
    if patterns is None:
        return tuple(default)
    if (not isinstance(patterns, (list, tuple))
            or not all(isinstance(p, str) and p.strip('/') for p in patterns)):
        raise ReleaseError('{0} must be a list of path patterns, e.g. [{1}].'.format(
            key, ', '.join(default)))
    return tuple(patterns)


def layout_setting(config_dict):
    """A Layout from `release_service_dirs` and `release_undeployed_paths`, or the defaults."""
    return Layout(_patterns(config_dict, 'release_service_dirs', DEFAULT_SERVICE_DIRS),
                  _patterns(config_dict, 'release_undeployed_paths', DEFAULT_UNDEPLOYED_PATHS))


def _group_order(key):
    kind, directory = key
    return kind != SERVICE, directory


def _line(text, *notes):
    notes = [note for note in notes if note]
    return '{0} ({1})'.format(text, '; '.join(notes)) if notes else text


def group_lines(entries, paths, layout):
    """
    [(heading, [line, ...])] for entries [(sha, text, status)]: a group for
    each service a commit changes (named by its directory's last part, unless
    two share it), then one for each other top-level path, then UNDEPLOYED for
    commits that change nothing else. A commit is listed in each of its
    groups, and each of its lines names the other groups ("also ...").
    """
    keys_of = {sha: sorted({layout.group(path) for path in paths[sha]} - {None}, key=_group_order)
               for sha, _, _ in entries}
    keys = sorted({key for found in keys_of.values() for key in found}, key=_group_order)
    names = [directory.rsplit('/', 1)[-1] for kind, directory in keys if kind == SERVICE]

    def heading(key):
        kind, directory = key
        name = directory.rsplit('/', 1)[-1]
        return _clean(name if kind == SERVICE and names.count(name) == 1 else directory)

    groups = {key: [] for key in keys}
    undeployed = []
    for sha, text, status in entries:
        found = keys_of[sha]
        for key in found:
            also = [heading(other) for other in found if other != key]
            groups[key].append(_line(text, status, also and 'also ' + ', '.join(also)))
        if not found:
            undeployed.append(_line(text, status))
    result = [(heading(key), groups[key]) for key in keys]
    if undeployed:
        result.append((UNDEPLOYED, undeployed))
    return result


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


def _commits(repo, rng):
    """(sha, subject) for each commit in `rng` along the branch (first parents), newest first."""
    out = _git(repo, 'log', '--first-parent', '--no-decorate', '--format=%H %s', rng)
    return [tuple(line.partition(' ')[0::2]) for line in out.splitlines()]


def _changed_paths(repo, sha):
    """The paths a commit changes against its first parent (all of them for a first commit)."""
    parent = _first_parent(repo, sha)
    if parent:
        return [entry[5] for entry in _changed_files(repo, parent, sha)]
    out = _run(['git', 'ls-tree', '-r', '-z', '--name-only', sha], cwd=repo, capture=True)
    return [path for path in out.split('\0') if path]


def plan_release(repo, settings, rollback=False, to=None, major=DEFAULT_MAJOR, now=None,
                 layout=None, allow_nothing=False):
    """
    What to tag: a dict with tag, commit, current (tag), the commits it adds
    or undoes, and the paths each changes.
    """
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
        commits = _commits(repo, commit + '..' + current_commit)
    else:
        if to:
            raise ReleaseError('--to only goes with --rollback.')
        back_to = None
        commit = head
        if commit == current_commit and not allow_nothing:
            raise ReleaseError('Nothing new: {branch} is the release {tag}.'.format(
                branch=settings.branch, tag=current))
        commits = (_commits(repo, (current_commit + '..' + commit) if current_commit else commit)
                   if commit != current_commit else [])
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
        'commits': commits,
        'paths': {sha: _changed_paths(repo, sha) for sha, _ in commits},
        'layout': layout or Layout(),
        'changes': None,
        'github_error': None,
        'higher': higher_tags(tags, tag),
    }


# Output
########
def compare_url(settings, plan, rollback):
    """GitHub's compare view of what the tag adds (or, for a rollback, undoes)."""
    if not plan['current']:
        return None
    base, head = ((plan['back_to'], plan['current']) if rollback
                  else (plan['current'], plan['commit'][:12]))
    return (GITHUB_URL + '/compare/{base}...{head}').format(repo=settings.repo, base=base, head=head)


def change_lines(plan, indent):
    """The commits grouped by service: headings at `indent`, commits two spaces further in."""
    if plan['changes'] is not None:
        entries = [(change.sha, change.text(), change.status()) for change in plan['changes']]
    else:
        entries = [(sha, '{0} {1}'.format(sha[:12], _clean(subject)), None)
                   for sha, subject in plan['commits']]
    lines = []
    for heading, group in group_lines(entries, plan['paths'], plan['layout']):
        lines.append(indent + heading)
        lines += [indent + '  ' + line for line in group]
    return lines or [indent + '(no commits)']


def describe(settings, plan, rollback):
    lines = ['{repo} ({config})'.format(repo=settings.repo, config=settings.config),
             'Released now: {0}'.format(plan['current'] or 'nothing yet')]
    if rollback:
        lines.append('Rolling back to {back} ({commit}). Undoes:'.format(
            back=plan['back_to'], commit=plan['commit'][:12]))
    else:
        lines.append('New on {branch} since then:'.format(branch=settings.branch))
    lines += change_lines(plan, '  ')
    if plan.get('github_error'):
        lines.append("  (Couldn't check approvals on GitHub: {0})".format(plan['github_error']))
    compare = compare_url(settings, plan, rollback)
    if compare:
        lines.append('Compare: ' + compare)
    if plan.get('waiting'):
        lines.append('Next tag: {tag}, once the commit below arrives'.format(tag=plan['tag']))
    else:
        lines.append('Next tag: {tag} on {commit}'.format(tag=plan['tag'], commit=plan['commit'][:12]))
    if plan.get('higher'):
        lines.append('Warning: {tags} sort above {tag}. If the GitRepository\'s semver range includes'
                     ' them, Flux follows them instead of this release (or stays stuck on one whose'
                     ' signature fails). Narrow the range or remove them.'.format(
                         tags=', '.join(plan['higher']), tag=plan['tag']))
    return '\n'.join(lines)


def unreviewed(settings, plan):
    """Why the release needs --allow-unreviewed, or None."""
    if plan.get('github_error'):
        return "couldn't check approvals on GitHub ({0})".format(plan['github_error'])
    names = [change.name for change in plan['changes'] if not change.reviewed]
    if not names:
        return None
    return ('{names} reached {branch} without a human approval and change{s} more than'
            ' image references'.format(names=', '.join(names), branch=settings.branch,
                                       s='' if len(names) > 1 else 's'))


def tag_message(settings, plan, rollback, reason=None):
    """The annotated tag's message: what the tag releases, as a record."""
    lines = ['Roll back to {0}'.format(plan['back_to']) if rollback
             else 'Release {0}'.format(plan['tag']), '']
    if reason:
        lines += ['Unreviewed changes allowed: ' + _clean(reason, limit=500), '']
    lines.append('Undoes:' if rollback else 'Changes:')
    lines += change_lines(plan, '')
    if plan.get('github_error'):
        lines.append("(Approvals not checked: {0})".format(plan['github_error']))
    compare = compare_url(settings, plan, rollback)
    if compare:
        lines += ['', 'Compare: ' + compare]
    return '\n'.join(lines) + '\n'


def _status_pending(output):
    """True if a refused push says a required status check is missing or pending."""
    text = output.lower()
    return 'rule violation' in text and 'status check' in text


def push_tag(repo, tag, sleep=time.sleep, clock=time.monotonic, out=print):
    """
    Push a tag. GitHub may refuse it for a few moments after a merge when tag
    rules require a status that is set once the commit is on the branch: retry.
    """
    start = clock()
    told = False
    while True:
        result = subprocess.run(['git', 'push', '--quiet', 'origin', 'refs/tags/' + tag], cwd=repo,
                                text=True, capture_output=True)
        if result.returncode == 0:
            return
        output = (result.stderr or '') + (result.stdout or '')
        if not _status_pending(output) or clock() - start > PUSH_RETRY_SECONDS:
            raise ReleaseError('git push of {tag} failed:\n{output}'.format(tag=tag, output=output.strip()))
        if not told:
            out('GitHub refused {tag}: a status its tag rules require isn\'t on the commit yet.'
                ' Retrying for up to {m} minutes...'.format(tag=tag, m=PUSH_RETRY_SECONDS // 60))
            told = True
        sleep(PUSH_RETRY_EVERY)


def _plan(repo, settings, rollback, to, major, now, layout, image_keys, allow_nothing=False):
    plan = plan_release(repo, settings, rollback, to, major, now, layout, allow_nothing)
    try:
        plan['changes'] = check_changes(repo, settings, plan['commits'], image_keys)
    except GithubError as err:
        plan['github_error'] = _clean(str(err), limit=200)
    return plan


def unexpected(repo, settings, approved, plan, image_keys):
    """
    What `plan` has that the person didn't see when they approved `approved`,
    other than the release they were waiting for: an image-only commit that
    changes nothing outside this service's directory. [] if nothing.
    """
    if plan['current'] != approved['current']:
        return ['{0} was released in the meantime'.format(plan['current'])]
    seen = {sha for sha, _ in approved['commits']}
    shas = [sha for sha, _ in plan['commits']]
    if not seen <= set(shas):
        return ['{0} was rewritten in the meantime'.format(settings.branch)]
    new = [sha for sha in shas if sha not in seen]
    _prefetch_blobs(repo, new)
    own = settings.app_dir + '/'
    changes = {change.sha: change for change in plan['changes'] or []}
    found = []
    for sha in new:
        kind, _ = diff_kind(repo, sha, image_keys)
        paths = plan['paths'].get(sha) or []
        if kind == IMAGE_ONLY and paths and all(path.startswith(own) for path in paths):
            continue
        change = changes.get(sha)
        text = change.text() if change else sha[:12]
        found.append('{0} ({1})'.format(text, 'changes more than {0} images'.format(settings.service)
                                        if kind == IMAGE_ONLY else 'not image only'))
    if plan.get('github_error'):
        found.append("couldn't check approvals on GitHub ({0})".format(plan['github_error']))
    return found


def make_release(settings, rollback=False, to=None, yes=False, dry_run=False,
                 major=DEFAULT_MAJOR, now=None, allow_unreviewed=None, image_keys=None,
                 layout=None, wait=False, wait_timeout=None, check_in_flight=False):
    if allow_unreviewed is not None and not allow_unreviewed.strip():
        raise ReleaseError('--allow-unreviewed needs a reason, e.g. --allow-unreviewed'
                           ' "incident 123: hotfix reviewed after merge".')
    image_keys = image_keys or image_keys_setting({})
    release_wait = None
    waiting = None
    if wait and not rollback:
        from rdeploy import release_wait
        try:
            if dry_run:
                release_wait.check_source(settings, 0, wait=False)
            else:
                waiting = release_wait.pending(settings)
        except ReleaseError as err:
            release_wait.notify('Stopped, nothing tagged: ' + str(err))
            raise
    workdir = tempfile.mkdtemp(prefix='rdeploy-release-')
    try:
        repo = os.path.join(workdir, 'repo')
        print('Cloning {repo} ({branch})...'.format(repo=settings.repo, branch=settings.branch))
        clone_with_tags(settings, repo)
        plan = _plan(repo, settings, rollback, to, major, now, layout, image_keys,
                     allow_nothing=waiting is not None)
        plan['waiting'] = waiting is not None
        print('\n' + describe(settings, plan, rollback) + '\n')
        if waiting:
            print('Also in this release, once it arrives: {0}\n'.format(waiting.text()))
        if check_in_flight and not rollback:
            from rdeploy import release_wait
            flight = (release_wait.in_flight_lines(settings, exclude=settings.service) if waiting
                      else release_wait.in_flight_lines(settings))
            if flight:
                print('\n'.join(flight) + '\n')
        # A rollback goes back to a commit that was released before.
        problem = None if rollback else unreviewed(settings, plan)
        if dry_run:
            if problem:
                print('A release would stop here: {0}.'.format(problem))
            print('Dry run: nothing tagged.')
            return plan
        _check_reviewed(problem, plan, allow_unreviewed)
        if waiting:
            plan = _wait_then_plan(repo, settings, plan, waiting, yes, wait_timeout, major, now, layout,
                                   image_keys, allow_unreviewed)
        elif not yes:
            confirm('Push {tag}? Flux deploys it within a minute. (y/n)\n'.format(tag=plan['tag']))
        message = tag_message(settings, plan, rollback, allow_unreviewed)
        # whitespace, not the default strip: strip drops lines starting with #, the PR numbers.
        _run(['git', 'tag', *_sign_args(), '--cleanup=whitespace', '--message', message,
              plan['tag'], plan['commit']], cwd=repo)
        push_tag(repo, plan['tag'])
        print('Pushed {tag}. Watch it: flux get helmreleases -n {ns}'.format(
            tag=plan['tag'], ns=settings.namespace or '<namespace>'))
        if waiting:
            release_wait.notify('Pushed {tag}'.format(tag=plan['tag']))
        return plan
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _check_reviewed(problem, plan, allow_unreviewed):
    if not problem:
        return
    if not allow_unreviewed:
        hint = 'Check `gh auth status`' if plan.get('github_error') else 'Review on GitHub'
        raise ReleaseError(
            'Not tagging: {problem}. {hint}, or release anyway with'
            ' --allow-unreviewed "<reason>"; the reason goes in the tag message.'
            .format(problem=problem, hint=hint))
    print('Releasing anyway (--allow-unreviewed): {0}\n'.format(_clean(allow_unreviewed, 500)))


def _wait_then_plan(repo, settings, approved, waiting, yes, wait_timeout, major, now, layout,
                    image_keys, allow_unreviewed):
    """
    Ask once, up front; wait for the service's commit; plan again. Push without
    asking again only if nothing but that commit's release landed meanwhile.
    """
    from rdeploy import release_wait
    if not yes:
        confirm('Release this and {service} {sha} once it arrives? rdeploy waits, then pushes the'
                ' next tag without asking again, unless something else lands on {branch}'
                ' meanwhile. (y/n)\n'.format(service=settings.service, sha=waiting.target[:12],
                                             branch=settings.branch))
    try:
        release_wait.wait_for(waiting, wait_timeout or release_wait.DEFAULT_TIMEOUT_MINUTES)
        _run(['git', 'fetch', '--quiet', '--tags', 'origin'], cwd=repo)
        plan = _plan(repo, settings, False, None, major, now, layout, image_keys)
        others = unexpected(repo, settings, approved, plan, image_keys)
        print('\n' + describe(settings, plan, False) + '\n')
        _check_reviewed(unreviewed(settings, plan), plan, allow_unreviewed)
    except ReleaseError as err:
        release_wait.notify('Stopped, nothing tagged: ' + str(err))
        raise
    if others:
        print('Not in what you approved:\n' + '\n'.join('  ' + line for line in others) + '\n')
        release_wait.notify('Something else landed: confirm {0} in the terminal'.format(plan['tag']))
        if not yes:
            confirm('Push {tag} with these? Flux deploys it within a minute. (y/n)\n'.format(
                tag=plan['tag']))
    return plan


@task(default=True, help={
    'config': 'Config name in rdeploy.yaml with a gitops_repo Flux follows by tag (e.g. production)',
    'rollback': "Tag the previous release's commit instead of the branch head",
    'to': 'With --rollback: the release tag to go back to (default: the previous one)',
    'yes': "Don't ask before pushing the tag",
    'dry-run': 'Only show what would be tagged',
    'allow-unreviewed': ('Tag even though a change has no human approval, or GitHub'
                         " can't be reached. The reason goes in the tag message"),
    'no-wait': ("Don't wait for this service's newest commit to reach the config repo;"
                ' release what is there now'),
    'wait-timeout': 'Minutes to wait for it (default 60)',
})
def release(ctx, config, rollback=False, to=None, yes=False, dry_run=False, allow_unreviewed=None,
            no_wait=False, wait_timeout=None):
    """
    Push the next release tag to a config repo Flux follows by tag.
    """
    settings = gitops.load_settings(config)
    if settings.direct_push:
        sys.exit("Config '{config}' deploys every push to {branch} (gitops_direct_push),"
                 " so it has no release tags.".format(config=config, branch=settings.branch))
    major = int(settings.config_dict.get('release_tag_major', DEFAULT_MAJOR))
    try:
        image_keys = image_keys_setting(settings.config_dict)
        layout = layout_setting(settings.config_dict)
        make_release(settings, rollback=rollback, to=to, yes=yes, dry_run=dry_run, major=major,
                     allow_unreviewed=allow_unreviewed, image_keys=image_keys, layout=layout,
                     wait=not no_wait, wait_timeout=int(wait_timeout) if wait_timeout else None,
                     check_in_flight=True)
    except (ReleaseError, GitopsError) as err:
        sys.exit(str(err))
