"""
`rdeploy task ...`: one-off commands for services that deploy through Flux.

A service that deploys through Flux has a folder in a config repo
(`gitops_repo` in rdeploy.yaml):

    apps/<service>/values.yaml                 the rehive-service chart's values
    apps/<service>/tasks/_template.yaml        a Job with three placeholders
    apps/<service>/tasks/kustomization.yaml    lists the task files
    apps/<service>/tasks/<name>.yaml           one file per task

`rdeploy task <config> -- <command...>` fills the template with a new Job
name, the image the service runs (image.repository:image.tag from
values.yaml) and the command, adds it to the kustomization and commits it:
straight to the branch for staging, through a pull request otherwise. Flux
creates the Job once (the template's `kustomize.toolkit.fluxcd.io/ssa:
IfNotPresent`) and the pod's output goes to Cloud Logging, which
`rdeploy task logs <config> <name>` reads.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone

import yaml
from invoke import task

from rdeploy.utils import get_settings, confirm

ACTIONS = ('run', 'logs')

# Set by rdeploy.main from the raw argv after `--`: invoke's own remainder
# is the words joined with spaces, which loses the shell's quoting.
RAW_COMMAND = None

REPO_URL_ENV = 'RDEPLOY_GITOPS_REPO_URL'
DEFAULT_BRANCH = 'main'
TEMPLATE = '_template.yaml'
KUSTOMIZATION = 'kustomization.yaml'
SSA_ANNOTATION = 'kustomize.toolkit.fluxcd.io/ssa'
SLUG_MAX = 30
# Job names are label values on their pods (job-name), so at most 63.
NAME_MAX = 63
# Room for a -2 .. -99 suffix when the name is taken.
SUFFIX_ROOM = 3

PLACEHOLDER_NAME = 'TASK_NAME'
PLACEHOLDER_IMAGE = 'TASK_IMAGE'
PLACEHOLDER_COMMAND = 'TASK_COMMAND'
ARGS_LINE = re.compile(r'^(?P<indent>[ \t]*(?:-[ \t]+)?)args:[ \t]*TASK_COMMAND[ \t]*(?:#.*)?$',
                       re.MULTILINE)

# GKE copies pod labels onto log entries as `k8s-pod/<key>`, with dots in
# the key turned into underscores. Job pods carry both the legacy
# `job-name` and (Kubernetes 1.27+) `batch.kubernetes.io/job-name`.
JOB_NAME_LABELS = ('k8s-pod/job-name', 'k8s-pod/batch_kubernetes_io/job-name')


class GitopsError(Exception):
    pass


# Settings
##########
class GitopsSettings:
    def __init__(self, config, config_dict, service=None):
        self.config = config
        self.config_dict = config_dict
        self.repo = config_dict.get('gitops_repo')
        if not self.repo:
            raise GitopsError(
                "Config '{config}' has no gitops_repo in rdeploy.yaml, so it"
                " doesn't deploy through Flux. Add e.g. `gitops_repo:"
                " my-org/gitops-{config}` to it, or use `rdeploy manage`."
                .format(config=config))
        self.branch = config_dict.get('gitops_branch') or DEFAULT_BRANCH
        self.service = service or str(config_dict['project_name'])
        self.namespace = config_dict.get('namespace')
        provider = config_dict.get('cloud_provider') or {}
        self.project = provider.get('project') or config_dict.get('cloud_project')
        direct_push = config_dict.get('gitops_direct_push')
        self.direct_push = (config == 'staging' if direct_push is None
                            else bool(direct_push))

    @property
    def url(self):
        override = os.environ.get(REPO_URL_ENV)
        if override:
            return override.replace('{repo}', self.repo)
        return 'git@github.com:{repo}.git'.format(repo=self.repo)

    @property
    def app_dir(self):
        return 'apps/{service}'.format(service=self.service)

    @property
    def tasks_dir(self):
        return '{app}/tasks'.format(app=self.app_dir)


def load_settings(config, service=None):
    settings_dict = get_settings()
    try:
        config_dict = settings_dict['configs'][config]
    except KeyError:
        sys.exit("No config '{config}' in rdeploy.yaml.".format(config=config))
    try:
        return GitopsSettings(config, config_dict, service)
    except GitopsError as err:
        sys.exit(str(err))


def flux_hint(config, config_dict):
    """A one-line note for `manage` and `shell` on a service Flux deploys."""
    if not config_dict.get('gitops_repo'):
        return None
    return ("Note: {service} deploys through Flux ({repo}). For one-off"
            " commands use `rdeploy task {config} -- <command>`, which keeps"
            " a record in the config repo.".format(
                service=config_dict.get('project_name'),
                repo=config_dict['gitops_repo'], config=config))


# Names
#######
def slugify(command, max_len=SLUG_MAX):
    """
    A short [a-z0-9-] slug from a command: `python manage.py
    rebuild_search_index` gives `rebuild-search-index`.
    """
    words = list(command)
    while words and (re.match(r'^python[0-9.]*$', os.path.basename(words[0]))
                     or os.path.basename(words[0]) == 'manage.py'):
        words.pop(0)
    slug = re.sub(r'[^a-z0-9]+', '-', ' '.join(words).lower()).strip('-')
    return _trim(slug, max_len) or 'task'


def _trim(slug, max_len):
    """At most max_len characters, cut at a dash rather than mid-word."""
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len]
    if slug[max_len] != '-' and '-' in cut:
        cut = cut.rsplit('-', 1)[0]
    return cut.rstrip('-')


def check_slug(slug):
    if not re.match(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$', slug or ''):
        raise GitopsError("--slug takes lowercase letters, digits and dashes,"
                          " not '{slug}'.".format(slug=slug))
    return slug


def task_name(service, slug, now=None):
    """`<service>-task-<yyyymmdd-HHMM>-<slug>` in UTC, shortening the slug
    so the name stays a valid Job name with room for a -N suffix."""
    now = now or datetime.now(timezone.utc)
    prefix = '{service}-task-{stamp}-'.format(
        service=service, stamp=now.strftime('%Y%m%d-%H%M'))
    room = NAME_MAX - SUFFIX_ROOM - len(prefix)
    if room < 1:
        raise GitopsError("Service name '{service}' is too long for a Job name."
                          .format(service=service))
    slug = _trim(slug, room) or slug[:room].rstrip('-') or 'task'
    return prefix + slug


def unique_name(base, taken):
    """`base`, or `base-2`, `base-3`, ... whichever isn't in `taken`."""
    taken = set(taken)
    if base not in taken:
        return base
    n = 2
    while '{base}-{n}'.format(base=base, n=n) in taken:
        n += 1
    return '{base}-{n}'.format(base=base, n=n)


def taken_names(tasks_dir):
    """Names already used: task files in the folder and kustomization
    entries (whether or not their file still exists)."""
    names = set()
    if os.path.isdir(tasks_dir):
        for entry in os.listdir(tasks_dir):
            if entry.endswith('.yaml') and entry not in (TEMPLATE, KUSTOMIZATION):
                names.add(entry[:-len('.yaml')])
    path = os.path.join(tasks_dir, KUSTOMIZATION)
    if os.path.exists(path):
        with open(path) as stream:
            data = yaml.safe_load(stream) or {}
        for resource in data.get('resources') or []:
            names.add(os.path.basename(str(resource)).rsplit('.yaml', 1)[0])
    return names


# Files
#######
def read_image(values_path):
    """image.repository:image.tag from the chart values the service runs."""
    if not os.path.exists(values_path):
        raise GitopsError("No {path} in the config repo.".format(path=values_path))
    with open(values_path) as stream:
        values = yaml.safe_load(stream) or {}
    image = values.get('image') or {}
    repository, tag = image.get('repository'), image.get('tag')
    if not repository or not tag:
        raise GitopsError("{path} has no image.repository and image.tag."
                          .format(path=values_path))
    return '{repository}:{tag}'.format(repository=repository, tag=tag)


def _find_containers(job):
    try:
        return job['spec']['template']['spec']['containers'] or []
    except (KeyError, TypeError):
        return []


def check_template(template_text):
    """Refuse a template that wouldn't make a run-once Job."""
    try:
        job = yaml.safe_load(template_text)
    except yaml.YAMLError as err:
        raise GitopsError("The task template isn't valid YAML: {err}".format(err=err))
    if not isinstance(job, dict) or job.get('kind') != 'Job':
        raise GitopsError("The task template isn't a Kubernetes Job.")
    metadata = job.get('metadata') or {}
    annotations = metadata.get('annotations') or {}
    if annotations.get(SSA_ANNOTATION) != 'IfNotPresent':
        raise GitopsError(
            "The task template lacks the annotation `{key}: IfNotPresent`."
            " Without it Flux would re-create the Job when it changes or is"
            " deleted, running the command again.".format(key=SSA_ANNOTATION))
    if (job.get('spec') or {}).get('ttlSecondsAfterFinished') is not None:
        raise GitopsError(
            "The task template sets ttlSecondsAfterFinished. Flux would"
            " re-create the Job after it's deleted, running the command again.")
    if metadata.get('name') != PLACEHOLDER_NAME:
        raise GitopsError("The task template's metadata.name isn't {p}."
                          .format(p=PLACEHOLDER_NAME))
    if not ARGS_LINE.search(template_text):
        raise GitopsError("The task template has no `args: {p}` line."
                          .format(p=PLACEHOLDER_COMMAND))
    if PLACEHOLDER_IMAGE not in [c.get('image') for c in _find_containers(job)]:
        raise GitopsError("The task template has no container with `image: {p}`."
                          .format(p=PLACEHOLDER_IMAGE))
    return job


def yaml_list(command):
    """The command as a one-line YAML flow list. Each item is a JSON string,
    which YAML reads back exactly, whatever quotes or spaces it holds."""
    return '[' + ', '.join(json.dumps(str(word)) for word in command) + ']'


def render_task(template_text, name, image, command, header=None):
    """
    The template with TASK_NAME, TASK_IMAGE and `args: TASK_COMMAND` filled
    in. The template's leading comment (instructions for the template
    itself) is replaced by `header`.
    """
    if not command:
        raise GitopsError('No command: give it after --, e.g.'
                          ' `rdeploy task staging -- python manage.py my_command`.')
    check_template(template_text)

    lines = template_text.splitlines()
    while lines and (lines[0].lstrip().startswith('#') or not lines[0].strip()):
        lines.pop(0)
    # Name and image first, then check nothing else is left to fill, and only
    # then put in the command and the header: a command that happens to hold
    # TASK_NAME or TASK_IMAGE stays as typed.
    out = []
    for line in lines:
        if not line.lstrip().startswith('#'):
            line = re.sub(r'\b{p}\b'.format(p=PLACEHOLDER_NAME), name, line)
            line = re.sub(r'\b{p}\b'.format(p=PLACEHOLDER_IMAGE), image, line)
        out.append(line)
    body = '\n'.join(out) + '\n'
    body_without_args = ARGS_LINE.sub('', body)
    if any(p in body_without_args for p in (PLACEHOLDER_NAME, PLACEHOLDER_IMAGE,
                                            PLACEHOLDER_COMMAND)):
        raise GitopsError("The task template has a TASK_ placeholder rdeploy"
                          " doesn't fill (only metadata.name, the image and"
                          " `args: TASK_COMMAND`).")
    body = ARGS_LINE.sub(lambda m: m.group('indent') + 'args: ' + yaml_list(command),
                         body)
    rendered = body
    if header:
        # Every line of every header item is a comment, so a multi-line
        # command can't spill into the YAML.
        comment = []
        for item in header:
            for line in str(item).splitlines() or ['']:
                comment.append(('# ' + line).rstrip())
        rendered = '\n'.join(comment) + '\n' + rendered

    # Read it back: what Kubernetes gets must be exactly what was asked.
    job = yaml.safe_load(rendered)
    containers = _find_containers(job)
    if (job['metadata']['name'] != name
            or image not in [c.get('image') for c in containers]
            or list(command) not in [c.get('args') for c in containers]):
        raise GitopsError("Filling the task template didn't give the expected Job.")
    return rendered


def add_to_kustomization(path, filename):
    """
    List `filename` under `resources:` in the kustomization at `path`,
    creating it if it's missing. Edits the text in place so comments stay.
    """
    if not os.path.exists(path):
        with open(path, 'w') as stream:
            stream.write('apiVersion: kustomize.config.k8s.io/v1beta1\n'
                         'kind: Kustomization\n'
                         'resources:\n'
                         '  - {0}\n'.format(filename))
        return

    with open(path) as stream:
        text = stream.read()
    data = yaml.safe_load(text) or {}
    resources = list(data.get('resources') or [])
    if filename in resources:
        return
    wanted = resources + [filename]

    new_text = _insert_resource(text, filename)
    try:
        ok = (yaml.safe_load(new_text) or {}).get('resources') == wanted
    except yaml.YAMLError:
        ok = False
    if not ok:
        # An unusual layout: rewrite it (comments are lost).
        data['resources'] = wanted
        new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    with open(path, 'w') as stream:
        stream.write(new_text)


def _insert_resource(text, filename):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r'^resources:[ \t]*(\[\s*\])?[ \t]*(#.*)?$', line)
        if not match:
            continue
        if match.group(1) is not None:
            lines[i] = 'resources:'
            lines.insert(i + 1, '  - {0}'.format(filename))
            return '\n'.join(lines) + '\n'
        # A block list: add after its last item, with the same indent.
        last, indent = i, '  '
        for j in range(i + 1, len(lines)):
            item = re.match(r'^([ \t]*)- ', lines[j])
            if item:
                last, indent = j, item.group(1)
            elif lines[j].strip() and not lines[j].lstrip().startswith('#'):
                break
        lines.insert(last + 1, '{indent}- {f}'.format(indent=indent, f=filename))
        return '\n'.join(lines) + '\n'
    return text.rstrip('\n') + '\nresources:\n  - {0}\n'.format(filename)


# git and gh
############
def _run(cmd, cwd=None, capture=False):
    """Run a command (a list, no shell), stopping with its error if it fails."""
    result = subprocess.run(cmd, cwd=cwd, text=True,
                            stdout=subprocess.PIPE if capture else None)
    if result.returncode:
        raise GitopsError('`{cmd}` failed (exit {code}).'.format(
            cmd=' '.join(shlex.quote(c) for c in cmd), code=result.returncode))
    return result.stdout if capture else None


def clone(settings, dest):
    _run(['git', 'clone', '--quiet', '--depth', '1', '--branch', settings.branch,
          settings.url, dest])


def logs_console_url(settings, name):
    query = log_filter(settings.namespace, name)
    return ('https://console.cloud.google.com/logs/query;query={q}?project={p}'
            .format(q=urllib.parse.quote(query, safe=''),
                    p=urllib.parse.quote(settings.project or '', safe='')))


def pr_body(settings, name, image, command_text):
    return '\n'.join([
        'One-off task for `{service}` on `{config}`, created with `rdeploy task`.'
        .format(service=settings.service, config=settings.config),
        '',
        'Command:',
        '',
        '```',
        command_text,
        '```',
        '',
        'Image: `{image}`'.format(image=image),
        '',
        'Merging creates the Job `{name}` in `{ns}` once; Flux never re-runs it.'
        .format(name=name, ns=settings.namespace),
        '',
        'Logs, once it runs:',
        '',
        '```',
        'rdeploy task logs {config} {name}'.format(config=settings.config, name=name),
        '```',
    ])


def create_task(settings, command, slug=None, yes=False, dry_run=False, now=None):
    """Write, commit and push (or open a PR for) a task. Returns its name."""
    if not command:
        raise GitopsError('No command: give it after --, e.g.'
                          ' `rdeploy task {config} -- python manage.py my_command`.'
                          .format(config=settings.config))
    slug = check_slug(slug) if slug else slugify(command)
    command_text = ' '.join(shlex.quote(c) for c in command)

    workdir = tempfile.mkdtemp(prefix='rdeploy-task-')
    try:
        repo = os.path.join(workdir, 'repo')
        print('Cloning {repo} ({branch})...'.format(repo=settings.repo,
                                                    branch=settings.branch))
        clone(settings, repo)
        tasks_dir = os.path.join(repo, settings.tasks_dir)
        template_path = os.path.join(tasks_dir, TEMPLATE)
        if not os.path.exists(template_path):
            raise GitopsError('No {path} in {repo}.'.format(
                path=os.path.join(settings.tasks_dir, TEMPLATE), repo=settings.repo))
        with open(template_path) as stream:
            template_text = stream.read()
        image = read_image(os.path.join(repo, settings.app_dir, 'values.yaml'))
        if '@sha256:' not in image:
            print("Warning: the image isn't pinned to a digest: {image}"
                  .format(image=image), file=sys.stderr)

        name = unique_name(task_name(settings.service, slug, now),
                           taken_names(tasks_dir))
        filename = name + '.yaml'
        rendered = render_task(template_text, name, image, command, header=[
            'Task for {service}, created by `rdeploy task {config}`.'.format(
                service=settings.service, config=settings.config),
            'Command: {command}'.format(command=command_text),
            'Flux creates this Job once and never updates or re-runs it.',
        ])
        rel_path = os.path.join(settings.tasks_dir, filename)

        print('\n--- {path}\n{body}---\n'.format(path=rel_path, body=rendered))
        if dry_run:
            print('Dry run: nothing written.')
            return name
        if settings.direct_push:
            where = 'commit and push to {repo} {branch}'.format(
                repo=settings.repo, branch=settings.branch)
        else:
            where = 'open a pull request on {repo} into {branch}'.format(
                repo=settings.repo, branch=settings.branch)
        if not yes:
            confirm('Run this on {config}: {where}? '.format(
                config=settings.config, where=where))

        with open(os.path.join(tasks_dir, filename), 'w') as stream:
            stream.write(rendered)
        add_to_kustomization(os.path.join(tasks_dir, KUSTOMIZATION), filename)

        message = 'task({service}): {command}'.format(
            service=settings.service, command=command_text)
        kustomization = os.path.join(settings.tasks_dir, KUSTOMIZATION)
        if settings.direct_push:
            _run(['git', 'add', '--', rel_path, kustomization], cwd=repo)
            _run(['git', 'commit', '--quiet', '-m', message], cwd=repo)
            _run(['git', 'push', '--quiet', 'origin', 'HEAD:' + settings.branch],
                 cwd=repo)
            print('Pushed {name} to {repo} {branch}.'.format(
                name=name, repo=settings.repo, branch=settings.branch))
        else:
            branch = 'task/' + name
            _run(['git', 'checkout', '--quiet', '-b', branch], cwd=repo)
            _run(['git', 'add', '--', rel_path, kustomization], cwd=repo)
            _run(['git', 'commit', '--quiet', '-m', message], cwd=repo)
            _run(['git', 'push', '--quiet', '-u', 'origin', branch], cwd=repo)
            url = _run(['gh', 'pr', 'create', '--repo', settings.repo,
                        '--base', settings.branch, '--head', branch,
                        '--title', 'Task: {service} {command}'.format(
                            service=settings.service, command=command_text),
                        '--body', pr_body(settings, name, image, command_text)],
                       cwd=repo, capture=True).strip()
            print('Pull request: {url}'.format(url=url))
            print('The task runs once the pull request is merged.')

        print('\nFlux creates the Job {name} in {ns} on its next sync.'.format(
            name=name, ns=settings.namespace))
        print('Its output goes to Cloud Logging:')
        print('  rdeploy task logs {config} {name}'.format(
            config=settings.config, name=name))
        print('  {url}'.format(url=logs_console_url(settings, name)))
        return name
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# Logs
######
def log_filter(namespace, name):
    job = ' OR '.join('labels."{label}"="{name}"'.format(label=label, name=name)
                      for label in JOB_NAME_LABELS)
    return ('resource.type="k8s_container"'
            ' AND resource.labels.namespace_name="{ns}"'
            ' AND ({job})'.format(ns=namespace, job=job))


def format_entry(entry):
    if 'textPayload' in entry:
        text = entry['textPayload']
    else:
        payload = entry.get('jsonPayload') or {}
        text = payload.get('message')
        if text is None:
            text = json.dumps(payload, sort_keys=True)
    return '{ts}  {text}'.format(ts=entry.get('timestamp', ''),
                                 text=str(text).rstrip('\n'))


def read_logs(settings, name, freshness, after=None):
    query = log_filter(settings.namespace, name)
    if after:
        query += ' AND timestamp>="{after}"'.format(after=after)
    out = _run(['gcloud', 'logging', 'read', query,
                '--project', settings.project, '--order', 'asc',
                '--freshness', freshness, '--format', 'json'], capture=True)
    return json.loads(out or '[]')


# Tasks
#######
@task(name='run', help={
    'config': 'rdeploy config, e.g. staging',
    'service': 'Service folder in the config repo (default: project_name)',
    'slug': 'Short name for the task, [a-z0-9-] (default: from the command)',
    'yes': "Don't ask for confirmation",
    'dry-run': 'Only print the task file',
})
def run(ctx, config, service=None, slug=None, yes=False, dry_run=False):
    """
    Run a one-off command through Flux: rdeploy task <config> -- <command...>

    Writes a Job from apps/<service>/tasks/_template.yaml in the config's
    gitops_repo, with the image the service runs, and commits it (staging) or
    opens a pull request (other configs). The command must be idempotent.
    """
    if RAW_COMMAND is not None:
        command = list(RAW_COMMAND)
    else:
        command = shlex.split(getattr(ctx, 'remainder', '') or '')
    settings = load_settings(config, service)
    try:
        create_task(settings, command, slug=slug, yes=yes, dry_run=dry_run)
    except GitopsError as err:
        sys.exit(str(err))


@task(name='logs', help={
    'config': 'rdeploy config, e.g. staging',
    'name': 'The task (Job) name rdeploy task printed',
    'freshness': 'How far back to look (default 7d)',
    'follow': 'Keep polling for new lines (Ctrl-C stops)',
})
def logs(ctx, config, name, freshness='7d', follow=False):
    """
    Print a task's output from Cloud Logging
    """
    settings = load_settings(config)
    if not settings.project:
        sys.exit('Set cloud_provider.project in rdeploy.yaml.')
    if not settings.namespace:
        sys.exit("Set namespace for '{config}' in rdeploy.yaml.".format(config=config))
    seen, last = set(), None
    try:
        while True:
            try:
                entries = read_logs(settings, name, freshness, after=last)
            except GitopsError as err:
                sys.exit(str(err))
            for entry in entries:
                key = entry.get('insertId') or json.dumps(entry, sort_keys=True)
                if key in seen:
                    continue
                seen.add(key)
                last = entry.get('timestamp') or last
                print(format_entry(entry))
            if not follow:
                if not seen:
                    print('No logs yet for {name} in {ns}. Flux creates the Job'
                          ' on its next sync; logs reach Cloud Logging within a'
                          ' minute of the pod starting.'.format(
                              name=name, ns=settings.namespace), file=sys.stderr)
                return
            time.sleep(5)
    except KeyboardInterrupt:
        pass
