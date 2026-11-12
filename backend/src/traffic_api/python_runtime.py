"""Launch the selected locked environment without a venv redirect executable."""
from pathlib import Path


def python_command(python_path: Path, arguments: list[str]) -> list[str]:
    environment = python_path.parent.parent
    config = environment / 'pyvenv.cfg'
    if python_path.parent.name.lower() != 'scripts' or not config.is_file():
        return [str(python_path), *arguments]
    values = dict(line.partition('=')[::2] for line in config.read_text().splitlines() if '=' in line)
    values = {key.strip():value.strip() for key,value in values.items()}
    base = Path(values['home']) / 'python.exe'
    if not base.is_file():
        raise RuntimeError('Pinned Python runtime is missing')
    root = Path(__file__).resolve().parents[3]
    return [str(base), '-I', '-S', str(root/'scripts/run-python.py'),
            '--venv', str(environment), '--', *arguments]
