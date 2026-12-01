"""Tests for `rdeploy task` (rdeploy.gitops)."""
import json
import os
import stat
import subprocess
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import yaml
from invoke import Context
from invoke.exceptions import ParseError

from rdeploy import gitops
from rdeploy.gitops import GitopsError
from rdeploy.main import rewrite_argv, secret_argv, task_argv

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures')
NOW = datetime(2026, 11, 30, 14, 5, tzinfo=timezone.utc)
SERVICE = 'example-service'
IMAGE = 'registry.example.com/my-project/example-service:abc123@sha256:deadbeef'


@pytest.fixture
def template_text():
    with open(os.path.join(FIXTURES, 'task_template.yaml')) as stream:
        return stream.read()


def _job_args(rendered):
    job = yaml.safe_load(rendered)
    return job['spec']['template']['spec']['containers'][0]['args']


# Slugs and names
#################
class TestSlug:
    @pytest.mark.parametrize('command, slug', [
        (['python', 'manage.py', 'rebuild_search_index'], 'rebuild-search-index'),
        (['manage.py', 'rebuild_search_index'], 'rebuild-search-index'),
        (['python3.12', './manage.py', 'Backfill_Things'], 'backfill-things'),
        (['python', 'manage.py', 'backfill', '--batch-size', '1000', '--since', '2026-01-01'],
         'backfill-batch-size-1000-since'),
        (['python', 'manage.py', 'rebuild_search_index', '--note', 'x'],
         'rebuild-search-index-note-x'),
        (['python', 'manage.py', 'recalculate_balances_for_all_accounts'],
         'recalculate-balances-for-all'),
        (['./scripts/fix.sh'], 'scripts-fix-sh'),
        (['python'], 'task'),
        (['!!!'], 'task'),
    ])
    def test_slugify(self, command, slug):
        assert gitops.slugify(command) == slug

    def test_slug_is_short_and_clean(self):
        slug = gitops.slugify(['python', 'manage.py', 'x' * 20 + '_' + 'y' * 40])
        assert len(slug) <= 30
        assert not slug.endswith('-')

    @pytest.mark.parametrize('slug', ['Bad', 'with space', '-lead', 'trail-', '', 'a_b'])
    def test_check_slug_refuses(self, slug):
        with pytest.raises(GitopsError):
            gitops.check_slug(slug)

    def test_check_slug_accepts(self):
        assert gitops.check_slug('fix-2026') == 'fix-2026'


class TestNames:
    def test_task_name_is_utc_stamped(self):
        assert gitops.task_name(SERVICE, 'rebuild', NOW) == \
            'example-service-task-20261130-1405-rebuild'

    def test_task_name_fits_a_job_name_with_a_suffix(self):
        name = gitops.task_name('a-rather-long-service-name', 'z' * 30, NOW)
        assert len(name + '-99') <= 63
        assert not name.endswith('-')

    def test_unique_name(self):
        assert gitops.unique_name('t', set()) == 't'
        assert gitops.unique_name('t', {'t'}) == 't-2'
        assert gitops.unique_name('t', {'t', 't-2', 't-3'}) == 't-4'

    def test_taken_names_reads_files_and_kustomization(self, tmp_path):
        (tmp_path / '_template.yaml').write_text('x')
        (tmp_path / 'a.yaml').write_text('x')
        (tmp_path / 'kustomization.yaml').write_text('resources:\n  - b.yaml\n')
        assert gitops.taken_names(str(tmp_path)) == {'a', 'b'}


# Template
##########
class TestRenderTask:
    def test_fills_the_placeholders(self, template_text):
        command = ['python', 'manage.py', 'rebuild_search_index']
        rendered = gitops.render_task(template_text, 'job-1', IMAGE, command)
        job = yaml.safe_load(rendered)
        assert job['metadata']['name'] == 'job-1'
        container = job['spec']['template']['spec']['containers'][0]
        assert container['image'] == IMAGE
        assert container['command'] == ['/opt/rehive/bin/with-secrets']
        assert container['args'] == command
        assert job['metadata']['annotations'][gitops.SSA_ANNOTATION] == 'IfNotPresent'
        for placeholder in ('TASK_NAME', 'TASK_IMAGE', 'TASK_COMMAND'):
            assert placeholder not in rendered

    def test_replaces_the_template_header(self, template_text):
        rendered = gitops.render_task(template_text, 'job-1', IMAGE, ['true'],
                                      header=['Task for x', 'Command: true'])
        assert rendered.startswith('# Task for x\n# Command: true\napiVersion:')
        assert 'Not applied itself' not in rendered

    @pytest.mark.parametrize('command', [
        ['python', 'manage.py', 'shell', '-c', 'print("hello world")'],
        ['sh', '-c', "echo 'it''s' && echo \"done\"; exit 0"],
        ['echo', 'a: b', '#not-a-comment', '[x]', '{y}', '- z', '*', '&a', '!t'],
        ['echo', '', ' leading', 'trailing ', 'tab\there', 'line\nbreak'],
        ['echo', 'yes', 'no', 'null', '1.0', '0x1f', 'unicode: é☃'],
    ])
    def test_commands_round_trip_exactly(self, template_text, command):
        rendered = gitops.render_task(template_text, 'job-1', IMAGE, command)
        assert _job_args(rendered) == command
        assert all(isinstance(a, str) for a in _job_args(rendered))

    def test_refuses_a_template_without_if_not_present(self, template_text):
        text = template_text.replace(
            'kustomize.toolkit.fluxcd.io/ssa: IfNotPresent', 'example.com/x: y')
        with pytest.raises(GitopsError, match='IfNotPresent'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_refuses_another_ssa_value(self, template_text):
        text = template_text.replace('ssa: IfNotPresent', 'ssa: Merge')
        with pytest.raises(GitopsError, match='IfNotPresent'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_refuses_a_ttl(self, template_text):
        text = template_text.replace('  backoffLimit: 0\n',
                                     '  backoffLimit: 0\n  ttlSecondsAfterFinished: 600\n')
        with pytest.raises(GitopsError, match='ttlSecondsAfterFinished'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_refuses_a_template_without_args_placeholder(self, template_text):
        text = template_text.replace('args: TASK_COMMAND', 'args: ["true"]')
        with pytest.raises(GitopsError, match='args: TASK_COMMAND'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_refuses_the_old_command_placeholder(self, template_text):
        text = (template_text
                .replace('          command: ["/opt/rehive/bin/with-secrets"]\n', '')
                .replace('args: TASK_COMMAND', 'command: TASK_COMMAND'))
        with pytest.raises(GitopsError, match='args: TASK_COMMAND'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_refuses_a_template_without_image_placeholder(self, template_text):
        text = template_text.replace('image: TASK_IMAGE', 'image: busybox')
        with pytest.raises(GitopsError, match='TASK_IMAGE'):
            gitops.render_task(text, 'job-1', IMAGE, ['true'])

    def test_multiline_header_stays_a_comment(self, template_text):
        command = ['python', '-c', 'print(1)\nprint(2)']
        rendered = gitops.render_task(template_text, 'n', IMAGE, command,
                                      header=['Command: python -c "print(1)\nprint(2)"',
                                              'second item'])
        head = rendered.split('apiVersion:')[0].splitlines()
        assert head and all(line.startswith('#') for line in head)
        assert '# print(2)"' in head
        assert _job_args(rendered) == command

    @pytest.mark.parametrize('command', [
        ['echo', 'TASK_NAME'],
        ['echo', 'TASK_IMAGE', 'TASK_COMMAND'],
    ])
    def test_commands_holding_placeholder_words_stay_as_typed(self, template_text, command):
        rendered = gitops.render_task(template_text, 'job-1', IMAGE, command,
                                      header=['Command: ' + ' '.join(command)])
        assert _job_args(rendered) == command
        assert yaml.safe_load(rendered)['metadata']['name'] == 'job-1'

    def test_refuses_a_placeholder_it_does_not_fill(self, template_text):
        text = template_text.replace('restartPolicy: Never',
                                     'restartPolicy: Never\n      hostname: TASK_COMMAND')
        with pytest.raises(GitopsError, match="doesn't fill"):
            gitops.render_task(text, 'n', IMAGE, ['x'])

    def test_refuses_an_empty_command(self, template_text):
        with pytest.raises(GitopsError, match='No command'):
            gitops.render_task(template_text, 'job-1', IMAGE, [])


class TestReadImage:
    def test_repository_and_tag(self, tmp_path):
        path = tmp_path / 'values.yaml'
        path.write_text(yaml.dump({'image': {'repository': 'gcr.io/p/svc',
                                             'tag': 'abc@sha256:00ff'}}))
        assert gitops.read_image(str(path)) == 'gcr.io/p/svc:abc@sha256:00ff'

    def test_missing_image(self, tmp_path):
        path = tmp_path / 'values.yaml'
        path.write_text('service: {}\n')
        with pytest.raises(GitopsError, match='image.repository'):
            gitops.read_image(str(path))


# Kustomization
###############
class TestKustomization:
    def _resources(self, path):
        with open(path) as stream:
            return yaml.safe_load(stream)['resources']

    def test_creates_it(self, tmp_path):
        path = str(tmp_path / 'kustomization.yaml')
        gitops.add_to_kustomization(path, 'a.yaml')
        data = yaml.safe_load(open(path))
        assert data['kind'] == 'Kustomization'
        assert data['resources'] == ['a.yaml']

    def test_empty_flow_list_keeps_comments(self, tmp_path):
        path = tmp_path / 'kustomization.yaml'
        path.write_text('apiVersion: kustomize.config.k8s.io/v1beta1\n'
                        'kind: Kustomization\n'
                        '# One line per task file.\n'
                        'resources: []\n')
        gitops.add_to_kustomization(str(path), 'a.yaml')
        gitops.add_to_kustomization(str(path), 'b.yaml')
        assert self._resources(path) == ['a.yaml', 'b.yaml']
        assert '# One line per task file.' in path.read_text()

    def test_appends_to_a_block_list_with_its_indent(self, tmp_path):
        path = tmp_path / 'kustomization.yaml'
        path.write_text('resources:\n- a.yaml\n# keep me\n- b.yaml\nnamePrefix: x-\n')
        gitops.add_to_kustomization(str(path), 'c.yaml')
        assert self._resources(path) == ['a.yaml', 'b.yaml', 'c.yaml']
        assert '\n- c.yaml\nnamePrefix: x-\n' in path.read_text()
        assert '# keep me' in path.read_text()

    def test_no_resources_key(self, tmp_path):
        path = tmp_path / 'kustomization.yaml'
        path.write_text('kind: Kustomization\n')
        gitops.add_to_kustomization(str(path), 'a.yaml')
        assert self._resources(path) == ['a.yaml']

    def test_already_listed(self, tmp_path):
        path = tmp_path / 'kustomization.yaml'
        path.write_text('resources:\n  - a.yaml\n')
        gitops.add_to_kustomization(str(path), 'a.yaml')
        assert path.read_text() == 'resources:\n  - a.yaml\n'


# Settings and hints
####################
class TestSettings:
    def test_requires_gitops_repo(self):
        with pytest.raises(GitopsError, match='gitops_repo'):
            gitops.GitopsSettings('staging', {'project_name': 'svc'})

    def test_defaults(self, monkeypatch):
        monkeypatch.delenv(gitops.REPO_URL_ENV, raising=False)
        s = gitops.GitopsSettings('production', {
            'project_name': 'svc', 'namespace': 'ns',
            'gitops_repo': 'my-org/gitops-production',
            'cloud_provider': {'project': 'p'}})
        assert s.branch == 'main'
        assert s.url == 'git@github.com:my-org/gitops-production.git'
        assert s.tasks_dir == 'apps/svc/tasks'
        assert not s.direct_push

    def test_overrides(self, monkeypatch):
        monkeypatch.setenv(gitops.REPO_URL_ENV, 'file:///tmp/{repo}.git')
        s = gitops.GitopsSettings('prod', {
            'project_name': 'svc', 'gitops_repo': 'o/r', 'gitops_branch': 'live',
            'gitops_direct_push': True}, service='other')
        assert s.url == 'file:///tmp/o/r.git'
        assert s.branch == 'live'
        assert s.service == 'other'
        assert s.direct_push

    def test_staging_pushes_directly(self):
        assert gitops.GitopsSettings('staging', {'project_name': 's',
                                                 'gitops_repo': 'o/r'}).direct_push
        assert not gitops.GitopsSettings('staging', {
            'project_name': 's', 'gitops_repo': 'o/r',
            'gitops_direct_push': False}).direct_push

    def test_flux_hint(self):
        assert gitops.flux_hint('staging', {'project_name': 's'}) is None
        hint = gitops.flux_hint('staging', {'project_name': 's', 'gitops_repo': 'o/r'})
        assert 'rdeploy task staging --' in hint
        assert '\n' not in hint


class TestManageShellHint:
    @pytest.fixture
    def service(self, tmp_path, monkeypatch):
        (tmp_path / 'rdeploy.yaml').write_text(yaml.dump({
            'version': '3', 'configs': {'staging': {
                'project_name': 'svc', 'namespace': 'ns', 'kube_context': 'ctx',
                'gitops_repo': 'my-org/gitops-staging'}}}))
        monkeypatch.chdir(tmp_path)

    @pytest.mark.parametrize('name, args', [('shell', ()), ('manage', ('migrate',))])
    def test_prints_hint_and_still_runs(self, service, capsys, name, args):
        from rdeploy import tasks
        ctx = MagicMock(spec=Context)
        with patch('rdeploy.tasks.set_context'), \
                patch('rdeploy.tasks.build_management_cmd', return_value='kubectl run m'), \
                patch('rdeploy.tasks.subprocess.run') as run:
            run.return_value.returncode = 0
            getattr(tasks, name)(ctx, 'staging', *args)
        assert 'deploys through Flux' in capsys.readouterr().out
        run.assert_called_once_with('kubectl run m', shell=True)


# Command line
##############
class TestCommandLine:
    @pytest.mark.parametrize('argv, expected', [
        (['rdeploy', 'task', 'staging', '--', 'python', 'manage.py', 'x'],
         ['rdeploy', 'task.run', 'staging', '--', 'python', 'manage.py', 'x']),
        (['rdeploy', 'task', 'logs', 'staging', 'n'],
         ['rdeploy', 'task.logs', 'staging', 'n']),
        (['rdeploy', 'task', 'run', 'staging', '--', 'x'],
         ['rdeploy', 'task.run', 'staging', '--', 'x']),
        (['rdeploy', 'manage', 'staging', 'migrate'],
         ['rdeploy', 'manage', 'staging', 'migrate']),
        # Words after -- belong to the command.
        (['rdeploy', 'upgrade', 'staging', '--', 'task', 'logs'],
         ['rdeploy', 'upgrade', 'staging', '--', 'task', 'logs']),
        # Only the command word counts: a tag or config named "task" doesn't.
        (['rdeploy', 'upgrade', 'staging', 'task'],
         ['rdeploy', 'upgrade', 'staging', 'task']),
        (['rdeploy', 'cloudbuild', 'task', 'v1'],
         ['rdeploy', 'cloudbuild', 'task', 'v1']),
        # Core flags before the command are skipped, with their values.
        (['rdeploy', '--echo', 'task', 'logs', 'staging', 'n'],
         ['rdeploy', '--echo', 'task.logs', 'staging', 'n']),
        (['rdeploy', '-n', 'my-project', 'task', 'logs', 'staging', 'n'],
         ['rdeploy', '-n', 'my-project', 'task.logs', 'staging', 'n']),
        (['rdeploy', '-n', 'task', 'upgrade', 'staging'],
         ['rdeploy', '-n', 'task', 'upgrade', 'staging']),
        (['rdeploy', '--config', 'x.yaml', 'task', 'staging', '--', 'y'],
         ['rdeploy', '--config', 'x.yaml', 'task.run', 'staging', '--', 'y']),
    ])
    def test_task_argv(self, argv, expected):
        assert task_argv(argv) == expected

    def test_secret_argv_stops_at_double_dash(self):
        argv = ['rdeploy', 'task.run', 'staging', '--', 'secret', 'list']
        assert secret_argv(argv) == argv

    def test_raw_command_keeps_quoting(self):
        rewrite_argv(['rdeploy', 'task', 'staging', '--yes', '--',
                      'python', '-c', 'print("a b")'])
        assert gitops.RAW_COMMAND == ['python', '-c', 'print("a b")']
        rewrite_argv(['rdeploy', 'upgrade', 'staging', '1.0'])
        assert gitops.RAW_COMMAND is None

    def test_tasks_are_registered(self):
        from rdeploy.main import program
        assert {'task.run', 'task.logs'} <= set(program.namespace.task_names)


# Logs
######
class TestLogs:
    def test_needs_a_namespace(self, tmp_path, monkeypatch):
        (tmp_path / 'rdeploy.yaml').write_text(yaml.dump({
            'version': '3', 'configs': {'staging': {
                'project_name': 'svc',
                'cloud_provider': {'name': 'gcp', 'project': 'my-project'},
                'gitops_repo': 'my-org/gitops-staging'}}}))
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit, match='namespace'):
            gitops.logs(MagicMock(spec=Context), 'staging', 'job-1')

    def test_filter_matches_both_job_name_labels(self):
        query = gitops.log_filter('ns', 'job-1')
        assert query == (
            'resource.type="k8s_container"'
            ' AND resource.labels.namespace_name="ns"'
            ' AND (labels."k8s-pod/job-name"="job-1"'
            ' OR labels."k8s-pod/batch_kubernetes_io/job-name"="job-1")')

    def test_format_entry(self):
        assert gitops.format_entry({'timestamp': 't', 'textPayload': 'hi\n'}) == 't  hi'
        assert gitops.format_entry({'timestamp': 't',
                                    'jsonPayload': {'message': 'm'}}) == 't  m'
        assert gitops.format_entry({'timestamp': 't',
                                    'jsonPayload': {'a': 1}}) == 't  {"a": 1}'

    def test_logs_reads_cloud_logging(self, tmp_path, monkeypatch, capsys):
        (tmp_path / 'rdeploy.yaml').write_text(yaml.dump({
            'version': '3', 'configs': {'staging': {
                'project_name': 'svc', 'namespace': 'ns',
                'cloud_provider': {'name': 'gcp', 'project': 'my-project'},
                'gitops_repo': 'my-org/gitops-staging'}}}))
        monkeypatch.chdir(tmp_path)
        entries = [{'insertId': '1', 'timestamp': 't1', 'textPayload': 'one'},
                   {'insertId': '2', 'timestamp': 't2', 'jsonPayload': {'message': 'two'}}]
        done = subprocess.CompletedProcess([], 0, json.dumps(entries), '')
        with patch('rdeploy.gitops.subprocess.run', return_value=done) as run:
            gitops.logs(MagicMock(spec=Context), 'staging', 'job-1')
        cmd = run.call_args[0][0]
        assert cmd[:3] == ['gcloud', 'logging', 'read']
        assert cmd[3] == gitops.log_filter('ns', 'job-1')
        assert cmd[cmd.index('--project') + 1] == 'my-project'
        assert cmd[cmd.index('--order') + 1] == 'asc'
        assert capsys.readouterr().out == 't1  one\nt2  two\n'


# End to end, against a local bare repo
#######################################
def _git(*args, cwd=None):
    subprocess.run(['git'] + list(args), cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.fixture
def gitops_repo(tmp_path, monkeypatch, template_text):
    """A bare config repo with apps/example-service, and a service checkout
    pointing at it as the cwd. Git runs with a throwaway identity and no
    signing, so the tests never touch the user's git config."""
    gitconfig = tmp_path / 'gitconfig'
    gitconfig.write_text('[user]\n\tname = Test\n\temail = test@example.com\n'
                         '[commit]\n\tgpgsign = false\n[init]\n\tdefaultBranch = main\n')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(gitconfig))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')

    src = tmp_path / 'src'
    tasks = src / 'apps' / SERVICE / 'tasks'
    tasks.mkdir(parents=True)
    (tasks / '_template.yaml').write_text(template_text)
    (tasks / 'kustomization.yaml').write_text(
        'apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n'
        '# One line per task file; _template.yaml is never listed.\nresources: []\n')
    (src / 'apps' / SERVICE / 'values.yaml').write_text(yaml.dump({
        'image': {'repository': 'registry.example.com/my-project/example-service',
                  'tag': 'abc123@sha256:deadbeef', 'pullPolicy': 'IfNotPresent'},
        'secretManager': {'enabled': True, 'environment': 'staging',
                          'keys': ['SECRET_KEY', 'API_TOKEN'],
                          'location': 'europe-west1'}}))
    _git('init', '-q', str(src))
    _git('add', '-A', cwd=src)
    _git('commit', '-q', '-m', 'init', cwd=src)
    bare = tmp_path / 'gitops.git'
    _git('clone', '-q', '--bare', str(src), str(bare))
    monkeypatch.setenv(gitops.REPO_URL_ENV, 'file://' + str(bare))

    svc = tmp_path / 'svc'
    svc.mkdir()
    configs = {}
    for config in ('staging', 'production'):
        configs[config] = {
            'project_name': SERVICE, 'namespace': SERVICE + '-' + config,
            'kube_context': 'ctx',
            'cloud_provider': {'name': 'gcp', 'project': 'my-project'},
            'gitops_repo': 'my-org/gitops-' + config}
    (svc / 'rdeploy.yaml').write_text(yaml.dump({'version': '3', 'configs': configs}))
    monkeypatch.chdir(svc)
    return bare


def _show(bare, ref, path):
    return subprocess.run(['git', '--git-dir', str(bare), 'show', ref + ':' + path],
                          check=True, capture_output=True, text=True).stdout


def _log(bare, ref='main'):
    return subprocess.run(['git', '--git-dir', str(bare), 'log', '--format=%s', ref],
                          check=True, capture_output=True, text=True).stdout.splitlines()


class TestEndToEnd:
    command = ['python', 'manage.py', 'rebuild_search_index', '--note', "it's \"quoted\""]

    def test_staging_pushes_to_main(self, gitops_repo, capsys):
        settings = gitops.load_settings('staging')
        name = gitops.create_task(settings, self.command, yes=True, now=NOW)
        assert name == 'example-service-task-20261130-1405-rebuild-search-index-note'
        assert _log(gitops_repo)[0] == (
            "task(example-service): python manage.py rebuild_search_index"
            " --note 'it'\"'\"'s \"quoted\"'")
        tasks = 'apps/example-service/tasks/'
        job = yaml.safe_load(_show(gitops_repo, 'main', tasks + name + '.yaml'))
        assert job['metadata']['name'] == name
        container = job['spec']['template']['spec']['containers'][0]
        assert container['image'] == IMAGE
        assert container['args'] == self.command
        kustomization = yaml.safe_load(_show(gitops_repo, 'main', tasks + 'kustomization.yaml'))
        assert kustomization['resources'] == [name + '.yaml']
        out = capsys.readouterr().out
        assert 'rdeploy task logs staging ' + name in out

        # The same task in the same minute gets -2.
        again = gitops.create_task(settings, self.command, yes=True, now=NOW)
        assert again == name + '-2'
        kustomization = yaml.safe_load(_show(gitops_repo, 'main', tasks + 'kustomization.yaml'))
        assert kustomization['resources'] == [name + '.yaml', name + '-2.yaml']

    def test_dry_run_writes_nothing(self, gitops_repo, capsys):
        settings = gitops.load_settings('staging')
        name = gitops.create_task(settings, ['true'], slug='noop', dry_run=True, now=NOW)
        assert name.endswith('-noop')
        assert _log(gitops_repo) == ['init']
        assert 'args: ["true"]' in capsys.readouterr().out

    def test_declining_writes_nothing(self, gitops_repo):
        settings = gitops.load_settings('staging')
        with patch('builtins.input', return_value='n'):
            with pytest.raises(ParseError):
                gitops.create_task(settings, ['true'], now=NOW)
        assert _log(gitops_repo) == ['init']

    def test_production_opens_a_pull_request(self, gitops_repo, tmp_path, monkeypatch, capsys):
        bin_dir = tmp_path / 'bin'
        bin_dir.mkdir()
        record = tmp_path / 'gh-args.json'
        gh = bin_dir / 'gh'
        gh.write_text('#!/usr/bin/env python3\nimport json, sys\n'
                      'json.dump(sys.argv[1:], open({0!r}, "w"))\n'
                      'print("https://github.com/my-org/gitops-production/pull/7")\n'
                      .format(str(record)))
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv('PATH', str(bin_dir) + os.pathsep + os.environ['PATH'])

        settings = gitops.load_settings('production')
        name = gitops.create_task(settings, ['python', 'manage.py', 'fix_x'], yes=True, now=NOW)
        assert name == 'example-service-task-20261130-1405-fix-x'
        assert _log(gitops_repo) == ['init']
        assert _log(gitops_repo, 'task/' + name)[0] == \
            'task(example-service): python manage.py fix_x'
        args = json.load(open(record))
        assert args[:2] == ['pr', 'create']
        assert args[args.index('--repo') + 1] == 'my-org/gitops-production'
        assert args[args.index('--base') + 1] == 'main'
        assert args[args.index('--head') + 1] == 'task/' + name
        assert args[args.index('--title') + 1] == \
            'Task: example-service python manage.py fix_x'
        body = args[args.index('--body') + 1]
        assert 'python manage.py fix_x' in body and IMAGE in body
        assert 'rdeploy task logs production ' + name in body
        assert 'https://github.com/my-org/gitops-production/pull/7' in capsys.readouterr().out

    def test_cli(self, gitops_repo, capsys):
        from rdeploy.main import program
        program.run(['rdeploy', 'task', 'staging', '--yes', '--slug', 'say-hi',
                     '--', 'sh', '-c', 'echo "a b"'])
        files = subprocess.run(
            ['git', '--git-dir', str(gitops_repo), 'ls-tree', '--name-only', 'main',
             'apps/example-service/tasks/'], check=True, capture_output=True,
            text=True).stdout.split()
        task_files = [f for f in files if f.endswith('-say-hi.yaml')]
        assert len(task_files) == 1
        assert _job_args(_show(gitops_repo, 'main', task_files[0])) == ['sh', '-c', 'echo "a b"']

    def test_cli_without_gitops_repo(self, tmp_path, monkeypatch, capsys):
        (tmp_path / 'rdeploy.yaml').write_text(yaml.dump({
            'version': '3', 'configs': {'staging': {'project_name': 'svc',
                                                    'namespace': 'ns'}}}))
        monkeypatch.chdir(tmp_path)
        from rdeploy.main import program
        with pytest.raises(SystemExit) as exit_info:
            program.run(['rdeploy', 'task', 'staging', '--', 'true'])
        assert 'gitops_repo' in str(exit_info.value.code)


class TestSecretValuesFromGitops:
    """`rdeploy secret` reads secretManager.keys from the config repo when
    the config deploys through Flux (its local values file is gone)."""

    def test_keys_come_from_the_config_repo(self, gitops_repo):
        from rdeploy import secret_manager as sm
        _, _, smset = sm.load_settings('staging')
        assert list(smset.keys) == ['SECRET_KEY', 'API_TOKEN']
        assert smset.name_of('SECRET_KEY') == 'staging--example-service--SECRET_KEY'
        assert smset.values_path == ('my-org/gitops-staging'
                                     ' apps/example-service/values.yaml')

    def test_missing_app_folder_exits(self, gitops_repo):
        from rdeploy import secret_manager as sm
        settings = yaml.safe_load(open('rdeploy.yaml'))
        settings['configs']['staging']['project_name'] = 'other-service'
        with open('rdeploy.yaml', 'w') as stream:
            yaml.dump(settings, stream)
        with pytest.raises(SystemExit, match='No my-org/gitops-staging apps/other-service'):
            sm.load_settings('staging')
