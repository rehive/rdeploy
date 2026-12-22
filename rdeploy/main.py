import re
import shlex
import sys
from importlib.metadata import version as get_version

from invoke import Argument, Collection, ParseError, Program

import rdeploy
from rdeploy import gitops, release, secret_manager

HELP_FLAGS = ('--help', '-h')
OPTION = re.compile(r'-+[A-Za-z]\S*')

# Arguments handed to another tool as they are, so they may be an option of
# that tool: `rdeploy manage staging --version`.
PASS_THROUGH = {('helm', 'command'), ('manage', 'cmd'), ('compose', 'cmd')}


def _split(argv):
    """argv as a list, and where its `--` is (or its length)."""
    argv = shlex.split(argv) if isinstance(argv, str) else list(argv)
    ddash = argv.index('--') if '--' in argv else len(argv)
    return argv, ddash


def secret_argv(argv):
    """
    Let `rdeploy secret <action> ...` stand for invoke's
    `rdeploy secret.<action> ...`. Help on `secret` itself lists the actions.
    """
    argv, ddash = _split(argv)
    i = _command_index(argv, ddash)
    if i is None or argv[i] != 'secret':
        return argv
    if i + 1 < ddash and argv[i + 1] in secret_manager.ACTIONS:
        return argv[:i] + ['secret.' + argv[i + 1]] + argv[i + 2:]
    if (argv[i + 1] if i + 1 < ddash else argv[i - 1]) in HELP_FLAGS:
        return [argv[0], '--list', 'secret']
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

    def parse_tasks(self):
        """
        Invoke takes any word as the value of an argument that still needs
        one, options included: `secret restart --help` would restart a config
        called `--help`, and `upgrade staging --typo` deploy the tag `--typo`.
        Show the help, or stop, instead.
        """
        try:
            super(MainProgram, self).parse_tasks()
        except ParseError as e:
            self.check_swallowed_options([e.context] if e.context else [])
            if not self.args.help.value:
                raise
        else:
            self.check_swallowed_options([self.core[0]] + list(self.tasks))

    def check_swallowed_options(self, contexts):
        argv, ddash = _split(self.argv)
        swallowed = []
        for context in contexts:
            for arg in context.args.values():
                values = arg.value if isinstance(arg.value, list) else [arg.value]
                for value in values:
                    if not isinstance(value, str) or not OPTION.fullmatch(value):
                        continue
                    # `--flag=--value` is explicit, so it's allowed.
                    if arg.positional or value in argv[1:ddash]:
                        swallowed.append((context, arg, value))

        for context, arg, value in swallowed:
            if value in HELP_FLAGS:
                # parse_cleanup prints it and exits
                self.args.help.set_value(context.name or True, cast=False)
                return
        for context, arg, value in swallowed:
            if (context.name, arg.name) in PASS_THROUGH:
                continue
            command = ' '.join(filter(None, [self.binary, context.name]))
            raise ParseError(
                "Got the option {!r} where a value for '{}' was expected."
                " See `{} --help`.".format(value, arg.name, command), context)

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
