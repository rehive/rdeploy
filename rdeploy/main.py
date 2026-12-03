import shlex
import sys
from importlib.metadata import version as get_version

from invoke import Argument, Collection, Program

import rdeploy
from rdeploy import gitops, release, secret_manager


def _split(argv):
    """argv as a list, and where its `--` is (or its length)."""
    argv = shlex.split(argv) if isinstance(argv, str) else list(argv)
    ddash = argv.index('--') if '--' in argv else len(argv)
    return argv, ddash


def secret_argv(argv):
    """
    Let `rdeploy secret <action> ...` stand for invoke's
    `rdeploy secret.<action> ...`.
    """
    argv, ddash = _split(argv)
    i = _command_index(argv, ddash)
    if i is None or argv[i] != 'secret':
        return argv
    if i + 1 < ddash and argv[i + 1] in secret_manager.ACTIONS:
        return argv[:i] + ['secret.' + argv[i + 1]] + argv[i + 2:]
    return argv


def _value_flags():
    """Core flags that take a value (`-n foo`, `--config foo`)."""
    flags = set()
    for arg in MainProgram().core_args():
        if arg.kind is not bool and not arg.optional:
            flags.update(('--' if len(n) > 1 else '-') + n for n in arg.names)
    return flags


def _command_index(argv, ddash):
    """
    Where the command word is: the first argument that isn't a core flag or
    a core flag's value. Only it is rewritten, so a later `secret` or `task`
    (a tag, a config name, a management command's argument) is left alone.
    """
    takes_value = _value_flags()
    j = 1
    while j < ddash:
        word = argv[j]
        if not word.startswith('-'):
            return j
        j += 2 if word in takes_value else 1
    return None


def task_argv(argv):
    """
    Let `rdeploy task logs ...` stand for `rdeploy task.logs ...`, and
    `rdeploy task <config> -- ...` for `rdeploy task.run <config> -- ...`.
    """
    argv, ddash = _split(argv)
    i = _command_index(argv, ddash)
    if i is None or argv[i] != 'task':
        return argv
    if i + 1 < ddash and argv[i + 1] in gitops.ACTIONS:
        return argv[:i] + ['task.' + argv[i + 1]] + argv[i + 2:]
    return argv[:i] + ['task.run'] + argv[i + 1:]


def rewrite_argv(argv):
    argv = task_argv(secret_argv(argv))
    # The task's command, word for word: invoke only keeps it joined with
    # spaces (ctx.remainder), which loses the shell's quoting.
    _, ddash = _split(argv)
    gitops.RAW_COMMAND = argv[ddash + 1:] if 'task.run' in argv[:ddash] else None
    return argv


class MainProgram(Program):
    def core_args(self):
        core_args = super(MainProgram, self).core_args()
        extra_args = [
            Argument(names=('project', 'n'), help="The project/package name being build"),
        ]
        return core_args + extra_args

    def run(self, argv=None, exit=True):
        return super(MainProgram, self).run(
            rewrite_argv(sys.argv if argv is None else argv), exit)


def build_namespace():
    namespace = Collection.from_module(rdeploy)
    namespace.add_collection(
        Collection.from_module(secret_manager, name='secret'))
    namespace.add_collection(Collection.from_module(gitops, name='task'))
    namespace.add_collection(Collection.from_module(release, name='release'))
    return namespace


version = get_version("rdeploy")
program = MainProgram(namespace=build_namespace(), version=version)
