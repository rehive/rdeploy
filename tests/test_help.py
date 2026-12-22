"""Help and unknown options, over every registered command."""
import os
import pty
import subprocess
import urllib.request
from unittest.mock import patch

import pytest
from invoke import Context, Executor

from rdeploy.main import PASS_THROUGH, program

HELP = ('--help', '-h')
COMMANDS = {context.name: context for context in program.namespace.to_contexts()}


def spelling(name):
    """`secret.set` as people type it: `secret set`."""
    # The default task of its collection goes by the collection's name
    return ['release'] if name == 'release.release' else name.split('.')


def positionals(name):
    return [arg.name for arg in COMMANDS[name].positional_args]


def option_cases():
    """(command, words before the option, argument the option would fill)"""
    for name, context in COMMANDS.items():
        names = positionals(name)
        for i, arg in enumerate(names):
            yield name, ['value'] * i, arg
        for flag, arg in context.flags.items():
            if arg.takes_value and flag.startswith('--') and not arg.positional:
                yield name, ['value'] * len(names) + [flag], arg.name


OPTION_CASES = list(option_cases())


@pytest.fixture(autouse=True)
def nothing_runs(tmp_path, monkeypatch):
    """Fail on anything that would run a task or leave the process."""
    monkeypatch.chdir(tmp_path)
    targets = [(Executor, 'execute'), (Context, 'run'), (Context, 'sudo'),
               (subprocess, 'Popen'), (os, 'system'), (os, 'execvp'),
               (os, 'execvpe'), (pty, 'fork'), (urllib.request, 'urlopen')]
    patches = [patch.object(owner, name) for owner, name in targets]
    mocks = [p.start() for p in patches]
    yield mocks
    for p in patches:
        p.stop()
    # Last, so it also counts calls whose error the command caught
    for (_, name), mock in zip(targets, mocks):
        assert not mock.called, name


def run(capsys, *words):
    with pytest.raises(SystemExit) as stopped:
        program.run(['rdeploy', *words])
    out, err = capsys.readouterr()
    return stopped.value.code, out, err


def assert_help(result, name):
    code, out, err = result
    assert code == 0, err
    assert out.startswith('Usage: ')
    usage = out.splitlines()[0].split()
    assert name in usage or '.'.join(spelling(name)) in usage


def test_commands_were_found():
    assert {'upgrade', 'git-release', 'secret.restart', 'task.run'} <= set(COMMANDS)


@pytest.mark.parametrize('flag', HELP)
@pytest.mark.parametrize('name', COMMANDS)
class TestHelp:
    def test_right_after_the_command(self, capsys, name, flag):
        assert_help(run(capsys, *spelling(name), flag), name)

    def test_before_the_arguments(self, capsys, name, flag):
        values = ['value'] * len(positionals(name))
        assert_help(run(capsys, *spelling(name), flag, *values[:1]), name)

    def test_after_the_arguments(self, capsys, name, flag):
        values = ['value'] * len(positionals(name))
        assert_help(run(capsys, *spelling(name), *values, flag), name)

    def test_before_the_command(self, capsys, name, flag):
        assert_help(run(capsys, flag, *spelling(name)), name)


@pytest.mark.parametrize('flag', HELP)
@pytest.mark.parametrize('name, before, arg', OPTION_CASES)
def test_help_in_place_of_a_value(capsys, name, before, arg, flag):
    assert_help(run(capsys, *spelling(name), *before, flag), name)


@pytest.mark.parametrize('option', ['--no-such-option', '--no-such-option=1', '-Z'])
@pytest.mark.parametrize('name, before, arg', [
    case for case in OPTION_CASES if (case[0], case[2]) not in PASS_THROUGH])
def test_unknown_option_in_place_of_a_value(capsys, name, before, arg, option):
    code, _, err = run(capsys, *spelling(name), *before, option)
    assert code == 1
    assert option.split('=')[0] in err
    assert "'{}'".format(arg) in err


@pytest.mark.parametrize('name', COMMANDS)
def test_unknown_option_after_the_arguments(capsys, name):
    values = ['value'] * len(positionals(name))
    code, _, err = run(capsys, *spelling(name), *values, '--no-such-option')
    assert code == 1
    assert '--no-such-option' in err


@pytest.mark.parametrize('flag', HELP)
def test_core_help(capsys, flag):
    code, out, _ = run(capsys, flag)
    assert code == 0
    assert out.startswith('Usage: ')


@pytest.mark.parametrize('words', [
    ['secret', '--help'], ['secret', '-h'], ['--help', 'secret'], ['-h', 'secret']])
def test_secret_help_lists_its_actions(capsys, words):
    code, out, _ = run(capsys, *words)
    assert code == 0
    for action in ('list', 'set', 'check', 'restart', 'migrate'):
        assert '.' + action in out


def test_help_in_place_of_a_core_flags_value(capsys):
    code, out, _ = run(capsys, 'upgrade', 'staging', '1.2.3', '-n', '--help')
    assert code == 0
    assert out.startswith('Usage: ')


class TestStillAccepted:
    """Command lines that reach the task, and the arguments they give it."""

    @pytest.fixture(autouse=True)
    def nothing_runs(self):
        """These do execute: a stub executor collects the call."""

    def call(self, *words):
        with patch.object(Executor, 'execute') as execute:
            program.run(['rdeploy', *words])
        (context,), _ = execute.call_args
        return context.name, {k: a.value for k, a in context.args.items()}

    @pytest.mark.parametrize('words, name, arg, value', [
        (['helm', 'staging', '--debug list'], 'helm', 'command', '--debug list'),
        (['helm', 'staging', '--debug'], 'helm', 'command', '--debug'),
        (['helm', 'staging', 'upgrade --help'], 'helm', 'command', 'upgrade --help'),
        (['manage', 'staging', '--version'], 'manage', 'cmd', '--version'),
        (['manage', 'staging', 'migrate --noinput'], 'manage', 'cmd', 'migrate --noinput'),
        (['compose', '--version', '1.2.3'], 'compose', 'cmd', '--version'),
        (['compose', '--verbose up -d', '1.2.3'], 'compose', 'cmd', '--verbose up -d'),
        (['upgrade', 'staging', '1.2.3', '--timeout=5m'], 'upgrade', 'timeout', '5m'),
        (['upgrade', '--no-atomic', 'staging', '1.2.3'], 'upgrade', 'atomic', False),
        (['release', 'production', '--allow-unreviewed', '-- incident 42'],
         'release.release', 'allow-unreviewed', '-- incident 42'),
        (['release', 'production', '--allow-unreviewed=--incident'],
         'release.release', 'allow-unreviewed', '--incident'),
        (['secret', 'migrate', 'staging', '--map', 'A=b/c', '--map', 'D=e/f'],
         'secret.migrate', 'map', ['A=b/c', 'D=e/f']),
        (['task', 'staging', '--', 'python', 'manage.py', 'x', '--help'],
         'task.run', 'config', 'staging'),
    ])
    def test_reaches_the_task(self, words, name, arg, value):
        called, args = self.call(*words)
        assert called == name
        assert args[arg] == value
