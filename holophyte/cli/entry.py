"""Importing this module locates no target, reads no config or HOLOPHYTE_HOME."""
import sys

from holophyte.automation.worker import automation_firing_mode
from holophyte.board.projection import file_ticket
from holophyte.board.provider import board_for
from holophyte.cli.arguments import (
    FILE_TICKET_STATES,
    _audit_checks,
    _author_checks,
    _board_verb_checks,
    _close_checks,
    _file_ticket_only,
    _gap_layer_checks,
    _modifier_checks,
    _native_board_only,
    _native_update_only,
    _note_checks,
    build_parser,
)
from holophyte.cli.board_verbs import _board_mode, _refuse_native_key, require_board
from holophyte.cli.cli_story import check_story_arguments
from holophyte.cli.host_modes import (
    _host_mode,
    _read_only_mode,
    _supervise_project,
    start_supervisor,
)
from holophyte.cli.operator import main
from holophyte.cli.store_verbs import _store_verb
from holophyte.config.checks import (
    check_agent_commands,
    check_config,
    check_worktree_setup,
)
from holophyte.config.config_tables import loop_config
from holophyte.config.project import Project
from holophyte.host.startup import eager_import
from holophyte.loop.pool import witness_child, worker
from holophyte.loop.shadow_spawn import shadow_mode
from holophyte.scout.scout_probes import scout_probe_mode
from holophyte.scout.scout_process import scout_mode
from holophyte.serve.server import ADDRESS_SHAPE


def cli(argv=None):
    from holophyte.cli.cli_project import project_cli
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["project"]:
        return project_cli(argv[1:])
    return _legacy_cli(argv)


def _boardless_mode(args, target):
    if args.shadow is not None:
        return lambda: shadow_mode(target, args.shadow)
    if args.scout_probe:
        return lambda: scout_probe_mode(target)
    if args.scout is not None:
        return lambda: scout_mode(target, args.scout)
    if args.automation_settle:
        from holophyte.automation.audit import settle
        firing_id, state = args.automation_settle
        return lambda: settle(target, int(firing_id), state, args.note)
    return None


def _checked_boardless_mode(args, target):
    if args.automation_firing is not None:
        return lambda: automation_firing_mode(target, args.automation_firing)
    target.config()
    check_config(target)
    return _boardless_mode(args, target)


def _located(args):
    if args.take_branch:
        return Project.unadopted(args.target)
    # Modes that write nothing locate without adopting: adoption moves files.
    return Project.locate(args.target, adopt=not (
        args.import_store is not None or args.export_store is not None
        or args.board_diff or args.dry_run
        or args.patrol or args.automation_list
        or args.automation_show is not None))


def _legacy_cli(argv, recorded=None):
    parser, modes = build_parser()
    args = parser.parse_args(argv)
    args.recorded = [] if recorded is None else recorded
    eager_import()
    _file_ticket_only(parser, args)
    check_story_arguments(parser, args)
    _board_verb_checks(parser, args)
    _modifier_checks(parser, args)
    _note_checks(parser, args)
    _author_checks(parser, args)
    _close_checks(parser, args)
    _gap_layer_checks(parser, args)
    _audit_checks(parser, args)
    if args.target is None:
        return _host_mode(parser, args)
    if args.serve == "":
        parser.error(f"--serve needs {ADDRESS_SHAPE} with a project; without"
                     " one it serves the host")
    target = _located(args)
    boardless = _checked_boardless_mode(args, target)
    if boardless is not None:
        return boardless()
    read_only = _read_only_mode(args, target)
    if read_only is not None:
        return read_only()
    _refuse_native_key(target, args, modes)
    board = board_for(target)
    _native_update_only(parser, args, board)
    _native_board_only(parser, args, board)
    board_mode = _board_mode(args, target, board)
    if board_mode is not None:
        return board_mode()
    if _store_verb(args, target, board):
        return None
    if args.file_ticket is not None:
        return file_ticket(target, args.file_ticket,
                           args.state or FILE_TICKET_STATES[0],
                           require_board(target, board),
                           priority=args.priority, update=args.update,
                           revision=args.revision, labels=args.labels,
                           note=args.note, author=args.author)
    if args.supervise:
        return _supervise_project(target, board)
    pool_child = worker if args.worker else (
        witness_child if args.witness_step else None)
    if pool_child is not None:
        return pool_child(target, require_board(target, board))
    from holophyte.admission import disabled_startup
    if disabled_startup(target):
        return 0
    check_agent_commands(target)
    check_worktree_setup(target)
    if loop_config(target).spawn_supervisor:
        start_supervisor(target)
    return main(target, require_board(target, board))
