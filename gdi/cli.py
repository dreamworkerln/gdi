"""Git exchange, autonomous CI clients, and persistent host worker."""

import argparse
import json
import logging
import sys

from . import __version__
from .banner import render as render_banner
from .config import CHECKPOINT_EVERY
from .exchange import Exchange, GdiMergeConflict
from .git import GdiError, Git


def print_error(exc):
    if isinstance(exc, GdiMergeConflict):
        from .terminal import colorize
        lines = str(exc).splitlines()
        print(colorize("Auto merge attempted; conflicts found, rolling back.", 33, stream=sys.stderr),
              file=sys.stderr)
        print("gdi: " + lines[0], file=sys.stderr)
        for line in lines[1:-1]:
            print(line, file=sys.stderr)
        if len(lines) > 1:
            print(colorize(lines[-1], 33, stream=sys.stderr), file=sys.stderr)
        return
    message = f"gdi: {exc}"
    if str(exc) == 'push is not a fast-forward; fetch/pull and reconcile history first':
        from .terminal import colorize
        message = colorize(message, 33, stream=sys.stderr)
    print(message, file=sys.stderr)


def print_changed_files(files):
    from .terminal import display_path
    print("Changed files:")
    if files:
        for status, path in files:
            print(f"  {status:<8} {display_path(path)}")
    else:
        print("  none")


def report_auto_merge():
    from .terminal import colorize
    print(colorize('Auto merge started.', 33), flush=True)


def print_interruption(args):
    if args.command in ('init', 'clone'):
        message = 'gdi: ' + args.command + ' interrupted'
    elif args.command == 'pull':
        message = 'gdi: pull interrupted; inspect git status before retrying'
    elif args.command == 'worker' and (args.operation in ('logs', 'top') or
                                      args.operation == 'job' and args.job_operation == 'logs'):
        message = 'gdi: log following stopped'
    else:
        message = 'gdi: interrupted; the remote job is not cancelled'
    print(message, file=sys.stderr)


class VersionAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        print("gdi " + __version__)
        print("\n" + render_banner())
        parser.exit(0)


def workflow_arguments(command):
    command.add_argument("--workflow", help="workflow YAML file or directory (default: .github/workflows)")
    command.add_argument("--event", help="workflow event (default: push)")
    command.add_argument("--job", help="optional workflow job ID")
    command.add_argument("--input", action="append", default=[], metavar="KEY=VALUE", help="workflow input; repeatable")


def selected_workflow(args):
    from .ci_protocol import workflow_selection
    inputs = {}
    for value in args.input:
        key, separator, content = value.partition("=")
        if not separator or not key or key in inputs:
            raise GdiError("workflow inputs must be unique KEY=VALUE arguments")
        inputs[key] = content
    return workflow_selection({"path": args.workflow if args.workflow is not None else ".github/workflows",
                               "event": args.event if args.event is not None else "push",
                               "job": args.job if args.job is not None else "", "inputs": inputs})


def diagnostics_arguments(command):
    command.add_argument('--profile-log', metavar='PATH', default=argparse.SUPPRESS,
                         help='append command/stage timings and every rclone call to JSONL (or GDI_PROFILE_LOG)')
    progress = command.add_mutually_exclusive_group()
    progress.add_argument('--progress', action='store_true', default=argparse.SUPPRESS,
                          help='show stages and transfer bytes/speed on stderr (default: terminal); timings require profiling')
    progress.add_argument('--no-progress', action='store_false', dest='progress', default=argparse.SUPPRESS,
                          help='disable progress messages')


def positive_count(value):
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('count must be a positive integer') from exc
    if count < 1:
        raise argparse.ArgumentTypeError('count must be a positive integer')
    return count


def nonnegative_count(value):
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('count must be a nonnegative integer') from exc
    if count < 0:
        raise argparse.ArgumentTypeError('count must be a nonnegative integer')
    return count


def parser():
    cli = argparse.ArgumentParser(
        prog="gdi", description="Verified git bundle exchange through rclone.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Quick start:
  gdi init my-project                                 # local Git repository and .gdi
  gdi remote create drive gdrive:gdi/my-project       # inside the project; create an empty remote once
  gdi push                                            # publish committed branch HEAD
  gdi clone gdrive:gdi/my-project                     # download into a new local worktree
  gdi remote add drive gdrive:gdi/my-project          # join from another clone
  gdi fetch                                           # import without changing files
  gdi pull                                            # clean worktree, fast-forward or conflict-free merge
  gdi status                                          # branch, HEAD, connections and publication
  gdi alias set s status                              # define a user command alias
  gdi log                                             # latest publications of the current branch
  gdi cache clear drive                               # clear local verified cache
  gdi push drive --ci --worker user-host --profile full
  gdi ci wait drive JOB_ID --follow                    # watch status, then the final log
  gdi worker restart                                  # reload worker config and code
  gdi worker logs --follow                            # watch worker service journal
  gdi gc drive                                        # preview remote cleanup
  gdi gc drive --apply --quiescent                    # all clients must be paused

Setup: docs/admin/INSTALL.md. Human reference: docs/user/QUICKSTART.md.
Use gdi COMMAND --help for command options; gdi -v/--version shows version and emblem.""")
    cli.epilog = "\n".join(line.split("#", 1)[0].rstrip().ljust(55) + "# " + line.split("#", 1)[1].strip()
                                 if line.startswith("  gdi ") and "#" in line else line
                                 for line in cli.epilog.split("\n"))
    cli.add_argument("-v", "--version", action=VersionAction, nargs=0, help="show version and the GDI emblem")
    diagnostics_arguments(cli)
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser('init', help='initialize a local Git repository and .gdi; no remote changes')
    diagnostics_arguments(init)
    init.add_argument('directory', nargs='?', default='.', help='local directory (default: current directory)')
    init.add_argument('-b', '--initial-branch', help='initial branch for a new Git repository')
    clone = commands.add_parser('clone', help='clone an existing GDI remote into a new local worktree')
    diagnostics_arguments(clone)
    clone.add_argument('url', help='e.g. gdrive:gdi/my-project')
    clone.add_argument('directory', nargs='?', help='absent or empty destination other than cwd (default: remote folder name)')
    clone.add_argument('-b', '--branch', help='branch to check out; required if several branches are published')
    clone.add_argument('--repository-id', help='require this known identity when cloning')
    clone.add_argument('--inbox-root', help='shared exchange root (default: parent of repository URL)')
    alias = commands.add_parser('alias', help='manage user command aliases (works outside git)')
    alias_ops = alias.add_subparsers(dest='operation', required=True)
    for operation in ('set', 'list', 'remove'):
        sub = alias_ops.add_parser(operation)
        diagnostics_arguments(sub)
        if operation != 'list':
            sub.add_argument('name', help='user alias name; built-in commands cannot be overridden')
        if operation == 'set':
            sub.add_argument('expansion', help='quoted command and options, e.g. "push --ci"')
    remote = commands.add_parser("remote", help="configure a dedicated rclone folder for this repository")
    operations = remote.add_subparsers(dest="operation", required=True)
    add = operations.add_parser("add", help="connect to an existing remote without creating remote files")
    diagnostics_arguments(add)
    add.add_argument("name")
    add.add_argument("url", help="e.g. gdrive:gdi/my-project")
    add.add_argument("--inbox-root", help="shared exchange root (default: parent of repository URL)")
    add.add_argument("--repository-id", help="require this known identity when joining an existing remote")
    create = operations.add_parser('create', help='create an empty remote repository and save its local connection')
    diagnostics_arguments(create)
    create.add_argument('name')
    create.add_argument('url', help='absent or empty dedicated folder, e.g. gdrive:gdi/my-project')
    create.add_argument('--inbox-root', help='shared exchange root (default: parent of repository URL)')
    diagnostics_arguments(operations.add_parser("list", help="list local gdi remotes"))
    remove = operations.add_parser("remove", help="remove local config; retain remote files and fetched refs")
    diagnostics_arguments(remove)
    remove.add_argument("name")
    default = operations.add_parser("default", help="choose the connection for short commands")
    diagnostics_arguments(default)
    default.add_argument("name")
    enable_work = operations.add_parser('enable-work', help='activate work lifecycle after upgrading every client/worker/runtime')
    diagnostics_arguments(enable_work)
    enable_work.add_argument('name')
    enable_work.add_argument('--quiescent', action='store_true')
    enable_work.add_argument('--all-clients-updated', action='store_true')
    enable_checkpoints = operations.add_parser('enable-checkpoints', help='enable bounded metadata checkpoints after updating all clients')
    diagnostics_arguments(enable_checkpoints)
    enable_checkpoints.add_argument('name', nargs='?')
    enable_checkpoints.add_argument('--all-under', metavar='URL', help='explicitly activate repositories immediately under a shared root')
    enable_checkpoints.add_argument('--quiescent', action='store_true')
    enable_checkpoints.add_argument('--all-clients-updated', action='store_true')
    upgrade = operations.add_parser('upgrade', help='explicitly replace v3 metadata with packet protocol v4; preserve IDs and commits')
    diagnostics_arguments(upgrade)
    upgrade.add_argument('name')
    upgrade.add_argument('--quiescent', action='store_true')
    upgrade.add_argument('--all-clients-updated', action='store_true')
    status = commands.add_parser("status", help="show branch, HEAD, connections and fresh publication state")
    diagnostics_arguments(status)
    status.add_argument("remote", nargs="?", help="inspect this connection (default: all)")
    status.add_argument("--json", action="store_true", help="write one machine-readable response")
    cache = commands.add_parser("cache", help="manage the disposable local verified-object cache")
    cache_operations = cache.add_subparsers(dest="operation", required=True)
    clear = cache_operations.add_parser("clear", help="clear a remote's local cache without changing git refs or remote files")
    diagnostics_arguments(clear)
    clear.add_argument("remote")
    gc = commands.add_parser("gc", help="plan removal of obsolete remote bundles (dry run by default)")
    diagnostics_arguments(gc)
    gc.add_argument("remote", help="local gdi remote name; inspect every published branch")
    gc.add_argument("--keep-checkpoints", type=int, default=2,
                    help="keep this many latest full checkpoints and following bundles per branch (default: 2)")
    gc.add_argument('--keep-imported', type=nonnegative_count,
                    help='keep N latest imported work branches (default: 10 when work lifecycle is enabled)')
    gc.add_argument('--bundle-only', action='store_true', help='compact bundles without retiring work branches')
    gc.add_argument("--apply", action="store_true", help="verify retained history from scratch, then delete planned bundles")
    gc.add_argument("--quiescent", action="store_true",
                    help="confirm ALL clients have paused push/fetch/pull/gc; required with --apply, not a distributed lock")
    for name in ("push", "fetch", "pull", "log"):
        command = commands.add_parser(name, help={"push": "publish committed branch history",
            "fetch": "verify and update a remote-tracking ref", "pull": "fetch and fast-forward or cleanly merge current branch",
            "log": "show verified publication history, newest first"}[name])
        diagnostics_arguments(command)
        command.add_argument("remote", nargs="?", help="local gdi remote name (default: selected connection)")
        if name != "pull":
            command.add_argument("branch", nargs="?", help="branch name (default: current branch)")
        if name == 'log':
            command.add_argument('-n', '--max-count', type=positive_count, default=20,
                                 help='show at most N latest publications (default: 20)')
            command.add_argument('--json', action='store_true', help='write one machine-readable response')
        if name == "push":
            command.add_argument("-f", "--full", action="store_true", help="publish a self-contained checkpoint")
            command.add_argument("--checkpoint-every", type=int, default=CHECKPOINT_EVERY,
                                 help=f"publish a full checkpoint every N updates (default: {CHECKPOINT_EVERY})")
            command.add_argument("--ci", action="store_true", help="submit exact published commit to the host worker")
            command.add_argument("--worker", help="explicit worker ID; with --ci and no ID, select automatically")
            command.add_argument('--policy', help='worker selection policy JSON; omit --worker for automatic selection')
            command.add_argument("--profile", default="full", help="CI execution profile (default: full)")
            workflow_arguments(command)
            command.add_argument("--json", action="store_true", help="write one machine-readable response")
        if name == "pull":
            command.add_argument("--passed", action="store_true", help="apply exactly the selected verified PASS commit")
            command.add_argument("--job", help="explicit CI job ID; required with --passed")
            command.add_argument("--profile", help="required CI profile; required with --passed")
    importing = commands.add_parser('import', help='select completed work and plan/apply a squash into its assigned target')
    diagnostics_arguments(importing)
    importing.add_argument('remote', nargs='?', help='default GDI connection when omitted')
    importing.add_argument('--work', help='operator-assigned work ID; required for noninteractive multiple-choice selection')
    importing.add_argument('--output', help='save a new pinned import plan to this path')
    importing.add_argument('--apply', metavar='PLAN', help='apply an existing exact plan, without automatic retargeting')
    importing.add_argument('--json', action='store_true')
    ci = commands.add_parser("ci", help="submit jobs, inspect progress and retrieve verified CI results")
    ci_ops = ci.add_subparsers(dest="operation", required=True)
    for operation in ("submit", "status", "wait", "logs", "retry", "cancel", "workers", "supervise"):
        sub = ci_ops.add_parser(operation)
        diagnostics_arguments(sub)
        sub.add_argument("remote")
        if operation == "submit":
            sub.add_argument("--publication", required=True)
            sub.add_argument("--worker", help='explicit worker ID; omitted selects a fresh compatible worker')
            sub.add_argument("--profile", default="full")
            workflow_arguments(sub)
        elif operation != 'workers':
            sub.add_argument("job")
        if operation in ('submit', 'workers', 'supervise'):
            sub.add_argument('--policy', required=operation == 'supervise', help='CI scheduling policy JSON')
        if operation == 'workers':
            sub.add_argument('--profile', default='full')
        if operation == 'supervise':
            sub.add_argument('--watch', action='store_true', help='continue monitoring all attempts until completion or Ctrl+C')
            sub.add_argument('--interval', type=float, default=30)
            sub.add_argument('--timeout', type=float, default=3600, help='watch duration; does not cancel on watch timeout')
        if operation == 'retry':
            sub.add_argument('--worker', help='explicit replacement worker; preserve the old job and its log')
        if operation == 'cancel':
            sub.add_argument('--withdraw', action='store_true',
                             help='also remove this obsolete queue notification; does not confirm stopping a legacy/offline worker')
        if operation in ("wait", "logs"):
            sub.add_argument("--follow", action="store_true")
            sub.add_argument("--restart", action="store_true", help="replay logs from the beginning instead of the saved follow position")
        if operation in ('status', 'wait', 'logs'):
            sub.add_argument('--heartbeat-timeout', type=float, default=600,
                             help='stale job heartbeat threshold in seconds (default: 600); does not cancel CI')
        if operation == "wait":
            sub.add_argument("--timeout", type=float, default=3600)
        if operation == "logs":
            sub.add_argument("--output", help="save the verified complete binary log after completion")
        else:
            sub.add_argument("--json", action="store_true")
    agent = commands.add_parser('agent', help='offline connector exchange (Python and git only)')
    agent_ops = agent.add_subparsers(dest='operation', required=True)
    pulling = agent_ops.add_parser('pull', help='restore or fast-forward from one downloaded agent export; no snapshots')
    diagnostics_arguments(pulling)
    pulling.set_defaults(json=True)
    pulling.add_argument('--package', required=True)
    pulling.add_argument('--head', required=True, help='downloaded v4 branch pointer JSON')
    pulling.add_argument('--repository-id', required=True)
    target = pulling.add_mutually_exclusive_group(required=True)
    target.add_argument('--destination', help='new checkout directory')
    target.add_argument('--repo', help='existing checkout; stays on its selected branch')
    pushing = agent_ops.add_parser('push', help='prepare one upload package, or apply one downloaded publication receipt')
    diagnostics_arguments(pushing)
    pushing.set_defaults(json=True)
    pushing.add_argument('--repo', default='.')
    pushing.add_argument('--repository-id', required=True)
    pushing.add_argument('--output', required=True, help='durable plan directory outside tracked project files')
    pushing.add_argument('--full', action='store_true', help='ask host GDI for an explicit full checkpoint')
    pushing.add_argument('--receipt', help='one downloaded receipt; no connector read-back or snapshot required')
    pushing.add_argument('--worker', help='compatible publisher ID from cached registry, only if the pointer has no route')
    builder = agent_ops.add_parser('snapshot-build', help='assemble snapshot v1 from saved connector captures')
    diagnostics_arguments(builder)
    builder.set_defaults(json=True)
    builder.add_argument('--capture', required=True, help='versioned connector capture JSON; inputs are preserved')
    builder.add_argument('--output', required=True, help='new snapshot JSON beside the capture; never overwritten')
    builder.add_argument('--repository-id', required=True, help='trusted identity supplied independently')
    for operation in ('snapshot', 'prepare', 'check', 'accept', 'clone'):
        sub = agent_ops.add_parser(operation)
        diagnostics_arguments(sub)
        sub.set_defaults(json=True)
        sub.add_argument('--snapshot', required=True, help='complete connector snapshot JSON')
        sub.add_argument('--repository-id', required=True, help='trusted identity supplied independently')
        if operation == 'prepare':
            sub.add_argument('--repo', default='.', help='target git worktree (default: current directory)')
            sub.add_argument('--branch', help='branch name (default: current branch)')
            sub.add_argument('--output', required=True, help='durable plan directory; reuse for retries')
            sub.add_argument('--full', action='store_true', help='prepare a full bundle instead of an incremental')
            sub.add_argument('--checkpoint-every', type=positive_count, default=CHECKPOINT_EVERY,
                             help=f'prepare a full checkpoint every N updates (default: {CHECKPOINT_EVERY})')
        if operation in ('check', 'accept'):
            sub.add_argument('--plan', required=True, help='saved plan directory')
        if operation == 'clone':
            sub.add_argument('--destination', required=True, help='new worktree directory, must not exist')
    agent_work = agent_ops.add_parser('work', help='offline isolated agent work branches and checkpoints')
    agent_work_ops = agent_work.add_subparsers(dest='work_operation', required=True)
    for operation in ('start', 'status', 'checkpoint'):
        sub = agent_work_ops.add_parser(operation)
        diagnostics_arguments(sub)
        sub.set_defaults(json=True)
        sub.add_argument('--repo', default='.')
        sub.add_argument('--repository-id', required=True)
        if operation == 'start':
            sub.add_argument('work_id', help='unique work number assigned by the operator')
            sub.add_argument('--snapshot', required=True)
        elif operation == 'checkpoint':
            sub.add_argument('-m', '--message', required=True, help='commit subject without generated prefix')
            sub.add_argument('--body-file', help='UTF-8 commit body; final body becomes the squash body')
            sub.add_argument('--final', action='store_true', help='mark the completed and validated work with !')
    agent_ci = agent_ops.add_parser('ci', help='offline CI request and result exchange')
    agent_ci_ops = agent_ci.add_subparsers(dest='ci_operation', required=True)
    for operation in ('prepare', 'accept', 'result', 'cancel', 'cancel-check', 'workers', 'supervise'):
        sub = agent_ci_ops.add_parser(operation)
        diagnostics_arguments(sub)
        sub.set_defaults(json=True)
        sub.add_argument('--snapshot', required=True)
        sub.add_argument('--repository-id', required=True)
        sub.add_argument('--repo', default='.')
        if operation == 'prepare':
            sub.add_argument('--publication', required=True)
            sub.add_argument('--worker', help='explicit worker ID; otherwise select using --workers snapshot')
            sub.add_argument('--profile', default='full')
            sub.add_argument('--output', required=True)
            sub.add_argument('--retry-of', help='explicit retry with a new job ID')
            workflow_arguments(sub)
        elif operation == 'cancel':
            sub.add_argument('--job', required=True, help='original CI job ID')
            sub.add_argument('--output', required=True, help='durable cancellation plan directory')
        elif operation == 'supervise':
            sub.add_argument('--job', required=True, help='initial CI job ID; keep fixed across attempts')
            sub.add_argument('--output', required=True, help='durable supervisor session directory')
        elif operation == 'workers':
            sub.add_argument('--profile', default='full')
        else:
            sub.add_argument('--plan', required=True)
        if operation in ('prepare', 'workers', 'supervise'):
            sub.add_argument('--workers', required=operation != 'prepare', help='complete downloaded worker registry snapshot')
            sub.add_argument('--policy', required=operation == 'supervise', help='CI scheduling policy JSON')
        if operation == 'result':
            sub.add_argument('--heartbeat-timeout', type=float, default=600,
                             help='stale job heartbeat threshold in seconds (default: 600); does not cancel CI')
        if operation == 'accept':
            sub.add_argument('--inbox-proof', help='historical v3 only: downloaded event proof')
            sub.add_argument('--uploaded', action='store_true', help='v4: connector upload completed, no read-back')
        if operation == 'supervise':
            sub.add_argument('--inbox-proof', help='proof of automatic retry notification; activates the replacement')
            sub.add_argument('--uploaded', action='store_true', help='v4: successor inbox upload completed')
        if operation in ('prepare', 'accept', 'cancel'):
            sub.add_argument('--capabilities', required=operation != 'prepare', help='fresh downloaded worker capabilities JSON')
    worker = commands.add_parser("worker", help="host worker and systemd user service (works outside git)")
    worker_ops = worker.add_subparsers(dest="operation", required=True)
    worker_help = {
        'logs': 'show or follow the systemd user service journal',
        'restart': 'reload service definition and restart worker to read updated config and code',
    }
    for operation in ("check", "run", "install", "start", "restart", "status", "stop", "logs"):
        sub = worker_ops.add_parser(operation, **({'help': worker_help[operation]}
                                                 if operation in worker_help else {}))
        diagnostics_arguments(sub)
        if operation in ("check", "run", "install"):
            sub.add_argument("--config", default="~/.config/gdi/worker.json")
        if operation == "run":
            sub.add_argument("--once", action="store_true", help="poll once and finish discovered jobs, then exit")
        if operation in ("status", "check"):
            sub.add_argument("--json", action="store_true")
        if operation == "check":
            sub.add_argument("--runtime", action="store_true", help="verify actual act/Docker/images and show execution revision")
        if operation == 'logs':
            sub.add_argument('-f', '--follow', action='store_true', help='follow new entries until Ctrl+C; worker keeps running')
            sub.add_argument('-n', '--lines', type=nonnegative_count, default=100,
                             help='show the last N entries (default: 100; 0 shows only new entries with --follow)')
            sub.add_argument('-b', '--boot', action='store_true', help='show only entries from the current boot')
    top = worker_ops.add_parser('top', help='watch recent local CI jobs and their consoles')
    top.add_argument('--config', default='~/.config/gdi/worker.json')
    job = worker_ops.add_parser('job', help='inspect locally executed jobs')
    job_ops = job.add_subparsers(dest='job_operation', required=True)
    job_logs = job_ops.add_parser('logs', help='show or follow the latest started job console without Drive')
    diagnostics_arguments(job_logs)
    job_logs.add_argument('--config', default='~/.config/gdi/worker.json')
    job_logs.add_argument('-f', '--follow', action='store_true', help='follow this job until completion; do not switch jobs')
    job_logs.add_argument('-n', '--lines', type=nonnegative_count, default=10,
                          help='show the last N lines before following (default: 10; 0 skips history)')
    return cli


def emit(value, machine=False):
    if machine:
        print(json.dumps(value, sort_keys=True))
    else:
        print(json.dumps(value, indent=2, ensure_ascii=False))


def main(argv=None):
    command_parser = parser()
    from .aliases import command_index, ensure_config, expand
    argv = list(sys.argv[1:] if argv is None else argv)
    index = command_index(argv)
    try:
        if index is None or argv[index] != 'agent':
            ensure_config()
            argv = expand(argv)
    except (GdiError, OSError, UnicodeError) as exc:
        print_error(exc)
        return 1
    args = command_parser.parse_args(argv)
    if args.command == "push" and (args.ci and not args.profile or
                                  not args.ci and (args.worker or args.policy or args.profile != "full" or args.workflow or args.event or args.job or args.input)):
        command_parser.error("CI options require --ci (profile defaults to full)")
    if (args.command == 'push' and args.worker and args.policy or
            args.command == 'ci' and args.operation == 'submit' and args.worker and args.policy):
        command_parser.error('--policy applies to automatic selection; omit --worker or use policy pinned_worker')
    if args.command == "pull" and (args.passed and (not args.job or not args.profile) or
                                  not args.passed and (args.job or args.profile)):
        command_parser.error("--passed requires --job and --profile; these options are used together")
    if args.command == "ci" and args.operation == "logs" and args.output and args.follow:
        command_parser.error("choose logs --output or --follow")
    if args.command == 'ci' and args.operation in ('wait', 'logs') and args.restart and not args.follow:
        command_parser.error('--restart requires --follow')
    try:
        from .diagnostics import command_session
        with command_session(args.command + (' ' + args.operation if hasattr(args, 'operation') else ''),
                             path=getattr(args, 'profile_log', None), progress=getattr(args, 'progress', None)) as diagnostics:
            code = 1
            try:
                if args.command in ('agent', 'alias', 'init') or (args.command == 'worker' and args.operation in
                                              ('start', 'restart', 'status', 'stop', 'logs', 'job', 'top')):
                    code = execute(args)
                else:
                    from .rc_transport import TransportSession
                    with TransportSession() as transport_factory:
                        code = execute(args, transport_factory=transport_factory)
            finally:
                if diagnostics is not None:
                    diagnostics.exit_code = code
            return code
    except KeyboardInterrupt:
        print_interruption(args)
        return 130
    except (GdiError, OSError, UnicodeError) as exc:
        if getattr(args, "json", False):
            from .snapshot_builder import SnapshotBuildError
            emit(exc.result() if isinstance(exc, SnapshotBuildError)
                 else {"error": str(exc), "kind": "GDI_ERROR"}, True)
        print_error(exc)
        return 1


def execute(args, *, transport_factory=None):
    try:
        if args.command == 'init':
            from .repository import initialize
            git = initialize(args.directory, branch=args.initial_branch)
            print('Initialized GDI repository in ' + str(git.path))
            return 0
        if args.command == 'clone':
            from .repository import clone
            value = clone(args.url, args.directory, branch=args.branch, expected_id=args.repository_id,
                          inbox_root=args.inbox_root,
                          **({'transport_factory': transport_factory} if transport_factory is not None else {}))
            print(f"Cloned {args.url} into {value['destination']}\nRepository ID: {value['repository_id']}\n"
                  f"Branch: {value['branch']}\nHEAD: {value['head'] or '(no commits)'}")
            return 0
        if args.command == 'alias':
            from .aliases import execute as execute_alias
            return execute_alias(args)
        if args.command == 'agent':
            from . import agent
            if args.operation == 'pull':
                from .agent_sync import pull
                value = pull(args.package, args.repository_id, head_path=args.head, destination=args.destination, repo=args.repo)
            elif args.operation == 'push':
                from .agent_sync import push
                value = push(Git.discover(args.repo), args.repository_id, args.output,
                             full=args.full, receipt=args.receipt, worker_id=args.worker)
                emit(value, True)
                return 1 if value.get('state') in ('CONFLICT', 'ERROR') else 0
            elif args.operation == 'work':
                from . import agent_work
                git = Git.discover(args.repo)
                with git.lock():
                    if args.work_operation == 'start':
                        value = agent_work.start(git, args.snapshot, args.repository_id, args.work_id)
                    elif args.work_operation == 'status':
                        value = agent_work.status(git, args.repository_id)
                    else:
                        from pathlib import Path
                        body = Path(args.body_file).read_text(encoding='utf-8') if args.body_file else ''
                        value = agent_work.checkpoint(git, args.repository_id, args.message,
                                                      body=body, final=args.final)
            elif args.operation == 'snapshot-build':
                from .snapshot_builder import build
                value = build(args.capture, args.repository_id, args.output)
            elif args.operation == 'snapshot':
                from .snapshot import Snapshot
                from .snapshot_builder import summary
                value = summary(Snapshot(args.snapshot, args.repository_id))
            elif args.operation == 'prepare':
                git = Git.discover(args.repo)
                with git.lock():
                    value = agent.prepare(git, args.snapshot, args.repository_id, args.output, args.branch,
                                          full=args.full, checkpoint_every=args.checkpoint_every)
            elif args.operation == 'clone':
                value = agent.clone(args.snapshot, args.repository_id, args.destination)
            elif args.operation == 'ci':
                from . import agent_ci
                git = Git.discover(args.repo)
                if args.ci_operation == 'prepare':
                    with git.lock():
                        if args.worker:
                            if not args.capabilities:
                                raise GdiError('--worker requires --capabilities')
                            value = agent_ci.prepare(git, args.snapshot, args.repository_id, args.output,
                                                     args.publication, args.worker, args.profile, args.capabilities,
                                                     workflow=selected_workflow(args), retry_of=args.retry_of)
                        else:
                            if not args.workers or args.retry_of:
                                raise GdiError('automatic prepare requires --workers; automatic timeout retry uses supervise')
                            value = agent_ci.dispatch(git, args.snapshot, args.repository_id, args.output,
                                                      args.publication, args.profile, args.workers, args.policy,
                                                      workflow=selected_workflow(args))
                elif args.ci_operation == 'workers':
                    value = agent_ci.workers(args.workers, args.profile, args.policy)
                elif args.ci_operation == 'supervise':
                    with git.lock():
                        value = agent_ci.supervise(git, args.snapshot, args.repository_id, args.output,
                                                  args.job, args.workers, args.policy, inbox_proof=args.inbox_proof,
                                                  uploaded=args.uploaded)
                elif args.ci_operation == 'cancel':
                    value = agent_ci.cancel(git, args.snapshot, args.repository_id, args.output,
                                            args.job, args.capabilities)
                elif args.ci_operation == 'cancel-check':
                    value = agent_ci.cancel_check(git, args.plan, args.snapshot, args.repository_id)
                else:
                    value = getattr(agent_ci, args.ci_operation)(git, args.plan, args.snapshot, args.repository_id,
                        **({'capabilities_path': args.capabilities} if args.ci_operation != 'result' else {}),
                        **({'heartbeat_timeout': args.heartbeat_timeout} if args.ci_operation == 'result' else {}),
                        **({'inbox_proof': args.inbox_proof, 'uploaded': args.uploaded} if args.ci_operation == 'accept' else {}))
            else:
                value = getattr(agent, args.operation)(args.plan, args.snapshot, args.repository_id)
            emit(value, True)
            return 0
        selector = None
        if args.command == "push" and args.ci or args.command == "ci" and args.operation == "submit":
            from .ci_protocol import identifier
            if args.worker:
                identifier(args.worker)
            identifier(args.profile)
            selector = selected_workflow(args)
        if args.command == "worker":
            from . import service
            if args.operation == 'logs':
                return service.logs(lines=args.lines, follow=args.follow, boot=args.boot)
            from .worker_config import load_config
            if args.operation == 'top':
                from .worker_top import top
                return top(load_config(args.config))
            if args.operation == 'job':
                from .worker_job_logs import logs
                return logs(load_config(args.config), lines=args.lines, follow=args.follow)
            if args.operation in ("check", "run", "install"):
                config = load_config(args.config)
                if args.operation == "check":
                    if args.runtime and config['config_version'] == 2:
                        from .runner import resolve_profile
                        import tempfile
                        with tempfile.TemporaryDirectory(prefix='gdi-check-') as cwd:
                            config['execution_profile'] = resolve_profile(config['execution_profile'], cwd)
                    details = ({"remote_url": config["remote_url"], "inbox": "inbox",
                                ("execution_revision" if args.runtime else "config_revision"): config["execution_profile"]["revision"],
                                **({"environment": config['execution_profile']['environment']} if args.runtime else {})}
                               if config["config_version"] == 2 else {"repositories": {
                                   repo["repository_id"]: {name: profile["revision"] for name, profile in repo["profiles"].items()}
                                   for repo in config["repositories"]}})
                    if args.runtime and config['config_version'] != 2:
                        raise GdiError('--runtime requires global worker config version 2')
                    emit({"worker_id": config["worker_id"], **details, "valid": True}, args.json)
                elif args.operation == "install":
                    print("Installed " + str(service.install(args.config)) + "; run gdi worker start")
                else:
                    from .worker import Worker
                    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
                    worker = Worker(config)
                    try:
                        worker.run(once=args.once)
                    finally:
                        worker.close()
            else:
                value = service.action(args.operation)
                if args.operation == 'status':
                    emit(value, args.json)
                elif value.strip():
                    print(value.rstrip('\n'))
            return 0
        git = Git.discover()
        exchange = Exchange(git, transport_factory) if transport_factory is not None else Exchange(git)
        if args.command == "ci":
            from .ci import CiClient
            client = CiClient(exchange, args.remote)
            if args.operation in ("submit", "retry"):
                with git.lock():
                    if args.operation == 'retry':
                        value = client.retry(args.job, worker_id=args.worker)
                    elif args.worker:
                        value = client.submit(args.publication, args.worker, args.profile, workflow=selector)
                    else:
                        from .scheduling import load_policy
                        value = client.dispatch(args.publication, args.profile, settings=load_policy(args.policy), workflow=selector)
            elif args.operation == 'workers':
                from .scheduling import load_policy
                value = {'workers': client.workers(args.profile, settings=load_policy(args.policy))}
            elif args.operation == 'supervise':
                from .scheduling import load_policy
                value, code = client.supervise_wait(args.job, load_policy(args.policy), watch=args.watch,
                                                     interval=args.interval, timeout=args.timeout)
                emit(value, args.json)
                return code
            elif args.operation == 'cancel':
                with git.lock():
                    value = client.cancel(args.job, withdraw=args.withdraw)
            elif args.operation == "status":
                value = client.status(args.job, heartbeat_timeout=args.heartbeat_timeout)
            elif args.operation == "wait":
                value, code = client.wait(args.job, timeout=args.timeout, follow=args.follow, restart=args.restart,
                                          heartbeat_timeout=args.heartbeat_timeout)
                emit(value, args.json)
                return code
            else:
                client.logs(args.job, output=args.output, follow=args.follow, restart=args.restart,
                            heartbeat_timeout=args.heartbeat_timeout)
                return 0
            emit(value, args.json)
            return 0
        if args.command in ('fetch', 'pull'):
            from .local_config import select
            from .worker_control import synchronize
            args.remote = select(git, args.remote)
            synchronize(exchange.remote(args.remote))
        elif args.command == 'status':
            from .local_config import load
            from .worker_control import synchronize
            names = [args.remote] if args.remote is not None else sorted(load(git)['remotes'])
            connections = [exchange.remote(name) for name in names]
            synchronized = set()
            for settings in connections:
                key = (settings.get('inbox_root'), settings['url'], settings['repository_id'])
                if key not in synchronized:
                    synchronize(settings)
                    synchronized.add(key)
        with git.lock():
            if args.command in ('push', 'fetch', 'pull', 'log'):
                from .local_config import select
                args.remote = select(git, args.remote)
                branch = getattr(args, 'branch', None) or git.branch()
                git.ref(branch)
                if args.command != 'pull':
                    args.branch = branch
                settings = exchange.remote(args.remote)
                if not getattr(args, 'json', False):
                    print(f"Connection: {args.remote} — {settings['url']}\nBranch: {branch}", flush=True)
            if args.command == 'import':
                from .local_config import select
                from . import work_import
                if args.apply:
                    if args.work or args.output:
                        raise GdiError('--apply uses the saved plan; do not supply --work or --output')
                    plan = work_import.load_plan(args.apply)
                    if args.remote is not None and args.remote != plan['remote']:
                        raise GdiError('explicit connection differs from the saved import plan')
                    value = work_import.apply(exchange, args.apply)
                else:
                    name = select(git, args.remote)
                    available = work_import.candidates(exchange, name)
                    choices = available['choices']
                    if args.work:
                        choices = [item for item in choices if item['work'] == args.work]
                        if not choices:
                            raise GdiError('requested work is not ready for this target: ' + args.work)
                    if len(choices) > 1 and not args.json and sys.stdin.isatty():
                        from .terminal import display_path
                        for number, item in enumerate(choices, 1):
                            title = display_path(item['message'].split('\n', 1)[0])
                            print(f"{number}. Work {item['work']}: {title} ({item['final'][:12]})")
                        try:
                            selection = int(input('Select work number: '))
                        except (ValueError, EOFError) as exc:
                            raise GdiError('select one displayed work number or use --work WORK_ID') from exc
                        if not 1 <= selection <= len(choices):
                            raise GdiError('selection is outside the displayed work list')
                        choices = [choices[selection - 1]]
                    if len(choices) != 1:
                        value = {**available, 'state': 'no_ready_work' if not choices else 'selection_required',
                                 'next_step': 'gdi import --work WORK_ID' if choices else 'wait_for_final_checkpoint'}
                    else:
                        value = work_import.prepare(exchange, name, choices[0], available['target_head'], args.output)
                emit(value, args.json)
                return 0
            if args.command == "remote":
                if args.operation == "add":
                    identity = exchange.add(args.name, args.url, expected_id=args.repository_id, inbox_root=args.inbox_root)
                    print(f"Remote {args.name}: {args.url}\nRepository ID: {identity}")
                elif args.operation == 'create':
                    identity = exchange.create(args.name, args.url, inbox_root=args.inbox_root)
                    print(f"Remote {args.name}: {args.url}\nRepository ID: {identity}")
                elif args.operation == 'enable-work':
                    from .work_lifecycle import enable
                    emit(enable(exchange, args.name, quiescent=args.quiescent,
                                all_clients_updated=args.all_clients_updated), True)
                elif args.operation == 'upgrade':
                    emit(exchange.upgrade(args.name, quiescent=args.quiescent,
                         all_clients_updated=args.all_clients_updated), True)
                elif args.operation == 'enable-checkpoints':
                    from .publication_checkpoints import enable, enable_all
                    if bool(args.name) == bool(args.all_under):
                        raise GdiError('choose a configured remote name or --all-under URL')
                    value = (enable_all(exchange, args.all_under, quiescent=args.quiescent,
                                        all_clients_updated=args.all_clients_updated) if args.all_under else
                             enable(exchange, args.name, quiescent=args.quiescent,
                                    all_clients_updated=args.all_clients_updated))
                    emit(value, True)
                    if value.get('complete') is False:
                        return 1
                elif args.operation == "remove":
                    exchange.remove(args.name)
                    print(f"Removed local configuration for {args.name}; files and fetched refs retained")
                elif args.operation == 'default':
                    from .local_config import set_default
                    set_default(git, args.name)
                    print('Default connection: ' + args.name)
                else:
                    from .local_config import load
                    default_name = load(git)['default_remote']
                    for name, url in exchange.remotes():
                        print(f"{name}\t{url}\t{exchange.remote(name)['repository_id']}" + ('\t(default)' if name == default_name else ''))
            elif args.command == 'status':
                from .status import inspect, display
                value = inspect(exchange, args.remote)
                if args.json:
                    emit(value, True)
                else:
                    display(value)
                return int(any(remote['state'] == 'error' for remote in value['connections']))
            elif args.command == 'log':
                value = exchange.log(args.remote, args.branch, limit=args.max_count)
                if args.json:
                    emit(value, True)
                elif not value['publications']:
                    print('No publications for this branch')
                else:
                    for entry in value['publications']:
                        line = (f"{entry['head'][:12]}  {entry['bundle_kind']}  {entry['bundle_bytes']} bytes  "
                                f"publication {entry['publication_id'][:12]}")
                        if entry['subject'] is not None:
                            # Commit subjects can contain terminal control bytes.
                            subject = ''.join(char if ord(char) >= 32 and ord(char) != 127 else
                                              f'\\x{ord(char):02x}' for char in entry['subject'])
                            line += '  ' + subject
                        print(line)
            elif args.command == "cache":
                exchange.clear_cache(args.remote)
                print(f"Cleared local verified-object cache for {args.remote}")
            elif args.command == "gc":
                exchange.gc(args.remote, apply=args.apply, keep_checkpoints=args.keep_checkpoints,
                            keep_imported=args.keep_imported, bundle_only=args.bundle_only, quiescent=args.quiescent)
            elif args.command == "push":
                if args.ci:
                    from .ci import CiClient
                    from .workflow import validate_selection
                    client = CiClient(exchange, args.remote)
                    if args.worker:
                        _, shared, _ = client.execution_settings(args.worker, args.profile, selector)
                    else:
                        shared = True
                    if shared is not None:
                        head = git.oid(git.ref(args.branch or git.branch()))
                        if head is None:
                            raise GdiError("branch has no committed HEAD to check")
                        validate_selection(git, head, selector)
                from .work_import import push as push_with_imports
                (head, pub, created), completed_imports = push_with_imports(
                    exchange, args.remote, args.branch, full=args.full, checkpoint_every=args.checkpoint_every)
                data = exchange.last_publication
                value = {"remote": args.remote, "url": settings['url'], "branch": branch,
                         "head": head, "publication_id": pub, "created": created,
                         "bundle_kind": data["bundle_kind"], "bundle_bytes": data["bundle_bytes"],
                         "completed_imports": completed_imports}
                if args.ci:
                    from .ci import CiClient
                    if args.worker:
                        value.update(client.submit(pub, args.worker, args.profile, workflow=selector))
                    else:
                        from .scheduling import load_policy
                        value.update(client.dispatch(pub, args.profile, settings=load_policy(args.policy), workflow=selector))
                if args.json:
                    emit(value, True)
                else:
                    from .terminal import colorize
                    message = 'Published' if created else colorize('Already published', 33)
                    print(f"{message} {head}\nPublication: {pub}")
                    print(f"Bundle: {data['bundle_kind']}, {data['bundle_bytes']} bytes")
                    for imported in completed_imports:
                        print(f"Work {imported['work']}: GDI-IMPORTED marker published")
                    if args.ci:
                        print(f"CI job: {value['job_id']}\nWorker/profile: {value['worker_id']}/{value['profile_id']}")
            else:
                before_head = git.oid('HEAD') if args.command == "pull" else None
                if args.command == "pull" and args.passed:
                    from .ci import CiClient
                    value = CiClient(exchange, args.remote).pull_passed(args.job, args.profile)
                    print(f"pull: verified PASS {args.job} -> {value['head']}")
                    if value['head'] == before_head:
                        print("Already up to date.")
                    print_changed_files(git.changed_files(before_head, value['head'])
                                        if before_head != value['head'] else [])
                else:
                    if args.command == 'fetch':
                        head, pub, tracking = exchange.fetch(args.remote, args.branch)
                    else:
                        head, pub, tracking = exchange.pull(args.remote, on_auto_merge=report_auto_merge)
                    if args.command == "pull":
                        info = exchange.last_pull_info
                        if info["auto_merged"]:
                            from .terminal import colorize
                            print(colorize("Auto merge completed without conflicts.", 33))
                        if head == before_head:
                            print("Already up to date.")
                        elif info["auto_merged"]:
                            print(f"pull: {tracking} -> {info['remote_head']}\n"
                                  f"Local merge: {head}\nPublication: {pub}")
                        else:
                            print(f"pull: {tracking} -> {head}\nPublication: {pub}")
                        print_changed_files(info["files"])
                    else:
                        print(f"{args.command}: {tracking} -> {head}\nPublication: {pub}")
        return 0
    except GdiMergeConflict:
        # Render after transport/profiling teardown so the resolution command is last.
        raise
    except KeyboardInterrupt:
        print_interruption(args)
        return 130
    except (GdiError, OSError, UnicodeError) as exc:
        if getattr(args, "json", False):
            from .snapshot_builder import SnapshotBuildError
            emit(exc.result() if isinstance(exc, SnapshotBuildError)
                 else {"error": str(exc), "kind": "GDI_ERROR"}, True)
        print_error(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
