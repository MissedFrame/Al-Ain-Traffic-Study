"""Run a project's locked environment through its actual CPython interpreter.

Windows application control can reject venv redirect launchers even when the
underlying pinned CPython is allowed. This does not alter any OS policy.
Invoke the base interpreter with -I -S, then this file --venv DIR -- COMMAND.
"""
import argparse
import os
from pathlib import Path
import runpy
import site
import sys

parser = argparse.ArgumentParser()
parser.add_argument('--venv', type=Path, required=True)
parser.add_argument('command', nargs=argparse.REMAINDER)
args = parser.parse_args()
venv = args.venv.resolve()
packages = venv / 'Lib' / 'site-packages'
if not (venv / 'pyvenv.cfg').is_file() or not packages.is_dir():
    parser.error('Expected an existing locked virtual environment')
command = args.command[1:] if args.command[:1] == ['--'] else args.command
if not command:
    parser.error('A Python command is required after --')
# -I -S provides stdlib-only initialization; load this environment's .pth files
# (including editable OTVision) without user/global site packages.
sys.prefix = sys.exec_prefix = str(venv)
site.addsitedir(str(packages))
os.environ['VIRTUAL_ENV'] = str(venv)
os.environ['ALAIN_PYTHON_ENV'] = str(venv)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if command[0] == '-m':
    if len(command) < 2:
        parser.error('-m requires a module')
    sys.argv = command[1:]
    runpy.run_module(command[1], run_name='__main__', alter_sys=True)
elif command[0] == '-c':
    if len(command) < 2:
        parser.error('-c requires code')
    sys.argv = ['-c', *command[2:]]
    exec(compile(command[1], '<command>', 'exec'), {'__name__':'__main__'})
elif command[0] == '-':
    sys.argv = ['-', *command[1:]]
    exec(compile(sys.stdin.read(), '<stdin>', 'exec'), {'__name__':'__main__'})
else:
    script = Path(command[0]).resolve()
    sys.path.insert(0, str(script.parent))
    sys.argv = [str(script), *command[1:]]
    runpy.run_path(str(script), run_name='__main__')
