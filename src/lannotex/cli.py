"""Lannotex command-line interface.

Running bare ``lannotex`` launches the desktop application. Subcommands
(``export``, ``analyze``, ``validate``, ``new``) run headlessly for automation and CI and
do not import Qt.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

from . import __version__
from .exporters import EXPORT_FORMATS  # no Qt; safe to import for the headless commands


def _progress(value, message):
    print(f'[{value:3d}%] {message}', file=sys.stderr)


def _cancel():
    return threading.Event()


def _fail(error):
    """One readable line instead of a traceback; the exit code tells scripts it failed."""
    print(f'lannotex: error: {error}', file=sys.stderr)
    return 1


def build_parser():
    parser = argparse.ArgumentParser(
        prog='lannotex',
        description='Fast, offline-first image annotation for classifications, boxes, and polygons.',
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    sub = parser.add_subparsers(dest='command')

    gui = sub.add_parser('gui', help='launch the desktop application (this is the default)')
    gui.add_argument('--smoke-test', action='store_true', help=argparse.SUPPRESS)

    exp = sub.add_parser('export', help='export a project headlessly to a local directory')
    exp.add_argument('project', help='project folder that contains project.sqlite3')
    exp.add_argument('destination', help='directory that receives the exported files')
    exp.add_argument('--format', choices=EXPORT_FORMATS, default='Labelme JSON', help='export format (default: %(default)s)')
    exp.add_argument('--split', action='store_true', help='split a YOLO export into train/val/test (80/10/10)')
    exp.add_argument('--seed', type=int, default=0, help='seed for --split, so the same split can be reproduced')
    exp.add_argument('--link', action='store_true',
                     help='hard-link images into the export instead of copying them; saves space, but a tool that '
                          'rewrites an exported image then rewrites your original')

    imp = sub.add_parser('import', help='import annotations from another tool into a project')
    imp.add_argument('project', help='project folder that contains project.sqlite3')
    imp.add_argument('source', help='a file or dataset folder: LabelMe, COCO, YOLO (folder or data.yaml), Pascal VOC or native JSONL')
    imp.add_argument('--format', choices=['auto', 'labelme', 'coco', 'yolo', 'voc', 'native'], default='auto',
                     help='override the detected format (default: %(default)s)')

    ana = sub.add_parser('analyze', help='validate a project and print a health report as JSON')
    ana.add_argument('project', help='project folder that contains project.sqlite3')

    val = sub.add_parser('validate', help='check project health and fail if issues block validation')
    val.add_argument('project', help='project folder that contains project.sqlite3')
    val.add_argument('--strict', action='store_true', help='fail on warnings as well as errors')

    proj = sub.add_parser('new', help='create a new empty project folder')
    proj.add_argument('folder', help='folder to initialize as a project')

    host = sub.add_parser('host', help='serve a team project from this computer')
    host.add_argument('project')
    host.add_argument('--bind', default='127.0.0.1', help='use 0.0.0.0 to accept LAN connections')
    host.add_argument('--port', type=int, default=8765)
    host.add_argument('--cert', help='TLS certificate PEM; needs --key')
    host.add_argument('--key', help='TLS private key PEM; needs --cert')
    invite = sub.add_parser('invite', help='create a reviewer token on a project host')
    invite.add_argument('project')
    invite.add_argument('name')

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, 'gui'):
        from .app import main as gui_main
        return gui_main()
    if args.command == 'export':
        from .exporters import export_project
        if args.split and not args.format.startswith('YOLO'):
            parser.error('--split only applies to the YOLO formats')
        try:
            result = export_project(args.project, args.destination, args.format, _cancel(), _progress,
                                    split=args.split, seed=args.seed, link=args.link)
        except (OSError, ValueError) as error:
            return _fail(error)
        print(f"Exported {result['included']} images to {result['path']}")
        if result.get('split'):
            print('Split: ' + ', '.join(f'{name} {count}' for name, count in result['split'].items()))
        for key, text in (('skipped', 'skipped because of problems'),
                          ('unlabeled', 'left out because they were never annotated'),
                          ('excluded', 'left out because this format cannot hold their annotations'),
                          ('unsupported_annotations', 'annotations this format cannot hold')):
            if result.get(key):
                print(f'  {result[key]} {text}', file=sys.stderr)
        for line in result.get('warnings', []):
            print(f'  warning: {line}', file=sys.stderr)
        if result['errors']:
            print('Errors:', file=sys.stderr)
            print('\n'.join(result['errors']), file=sys.stderr)
        return 0
    if args.command == 'import':
        from .importers import import_annotations
        try:
            result = import_annotations(args.project, args.source, _cancel(), _progress, fmt=args.format)
        except (OSError, ValueError) as error:
            # A missing project or source, or a source the format cannot describe: say so, no traceback.
            print(f'lannotex import: {error}', file=sys.stderr)
            return 1
        print(f"Imported {result['added']} images as {result['format']}")
        for reason, count in sorted(result.get('skipped_shapes', {}).items()):
            print(f'  skipped {count}: {reason}', file=sys.stderr)
        for reason, count in sorted(result.get('adjusted_shapes', {}).items()):
            print(f'  adjusted {count}: {reason}', file=sys.stderr)
        if result['errors']:
            print('\n'.join(result['errors']), file=sys.stderr)
        # Nothing arrived and something went wrong: a script must not read that as success.
        return 1 if result['errors'] and not result['added'] else 0
    if args.command in ('analyze', 'validate'):
        from .exporters import analyze
        validating = args.command == 'validate'
        try:
            result = analyze(args.project, _cancel(), _progress, validation=validating)
        except (OSError, ValueError) as error:
            return _fail(error)
        print(json.dumps(result, indent=2))
        if not validating:
            return 0
        counts = result['validation']
        warnings = counts['warnings']
        failed = result['cancelled'] or counts['errors'] > 0 or (args.strict and bool(warnings))
        status = 'cancelled' if result['cancelled'] else 'failed' if failed else 'passed'
        print(f"Validation {status}: {counts['errors']} error(s), {sum(warnings.values())} warning(s).",
              file=sys.stderr)
        if counts['first_error']:
            print(f"  error: {counts['first_error']!r}", file=sys.stderr)
        for warning, count in sorted(warnings.items()):
            print(f'  warning: {warning} ({count})', file=sys.stderr)
        return int(failed)
    if args.command == 'new':
        import sqlite3

        from .storage import Project
        if (Path(args.folder) / 'project.sqlite3').exists():
            return _fail(f'A project already exists at {Path(args.folder).resolve()}')
        try:
            Project(args.folder, create=True).close()
        except (OSError, ValueError, sqlite3.Error) as error:
            return _fail(error)
        print(f'Created project at {Path(args.folder).resolve()}')
        return 0
    if args.command == 'invite':
        from .team import add_member
        try:
            token = add_member(args.project, args.name)
        except (OSError, ValueError) as error:
            return _fail(error)
        print(token)
        return 0
    if args.command == 'host':
        import ipaddress
        # Half a TLS configuration must stop here, never start a plain HTTP host.
        if bool(args.cert) != bool(args.key):
            parser.error('--cert and --key must be given together')
        if not 0 <= args.port <= 65535:
            parser.error('--port must be between 0 and 65535')
        from .team import TeamServer
        try:
            server = TeamServer(args.project,args.bind,args.port,args.cert,args.key)
        except (OSError, ValueError) as error:
            # A missing project, a port in use, an unreadable certificate.
            return _fail(error)
        scheme = 'https' if args.cert else 'http'
        # Flushed, so a script that started the host with --port 0 can read the port from a pipe.
        print(f"Team host listening on {scheme}://{args.bind}:{server.server_address[1]}. Ctrl+C stops hosting.", flush=True)
        try: local = args.bind == 'localhost' or ipaddress.ip_address(args.bind).is_loopback
        except ValueError: local = False
        if not args.cert and not local:
            print('lannotex: warning: this host accepts connections from other computers over plain HTTP. '
                  'Reviewer tokens and annotations are not encrypted; use it only on a network you trust, '
                  'or pass --cert and --key.', file=sys.stderr, flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
        finally: server.server_close()
        return 0
    return 0
