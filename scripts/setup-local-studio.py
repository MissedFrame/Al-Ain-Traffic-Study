"""Initialize the source checkout's separate Review Studio database."""

import argparse
import json
from pathlib import Path
from secrets import token_hex
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.request import urlopen
import shutil

from alembic import command
from alembic.config import Config
import psycopg
from psycopg import sql
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend/src'))
from traffic_api.local_studio import (  # noqa: E402
    CUDA_RUNTIME_MANIFEST, DATABASE_CONFIG, DB_NAME, DB_PORT, DB_ROLE, LOCAL_MODEL_MANIFEST, STUDIO_ROOT,
    UVH26_RUNTIME_MANIFEST, adaptive_model, database_url, digest, prepare_cuda_manifest, studio_database,
    verify_database,
)
from traffic_api.prototype_run_controller import _atomic
from traffic_api.python_runtime import environment_python, python_command


def fetch_verified(url, path, size, expected):
    if path.is_file() and path.stat().st_size == size and digest(path) == expected:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with urlopen(url, timeout=60) as source, temporary.open('wb') as target:
            shutil.copyfileobj(source, target)
        if temporary.stat().st_size != size or digest(temporary) != expected:
            raise RuntimeError(f'Download failed verification: {path.name}')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_recording_detector(cuda):
    if adaptive_model(ROOT) is None:
        manifest = json.loads((ROOT / 'models/model-manifest-yolov8m-1280.json').read_text(encoding='utf-8'))
        source = manifest['weights']
        fetch_verified(source['source_url'], ROOT / source['file'], source['bytes'], source['sha256'])
        python = environment_python(ROOT / 'vision-openvino/.venv')
        subprocess.run(python_command(python, [str(ROOT / 'vision/export_accuracy_model.py'),
            '--model', 'yolov8m-1280', '--local-manifest', str(ROOT / LOCAL_MODEL_MANIFEST)]), cwd=ROOT, check=True)
        adaptive_model(ROOT)
    if cuda:
        uv = ROOT / '.toolchain/uv/uv.exe'
        python = ROOT / '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
        subprocess.run([str(uv), 'sync', '--project', str(ROOT / 'vision-gpu'), '--frozen',
                        '--python', str(python), '--no-dev'], cwd=ROOT, check=True)
        (ROOT / CUDA_RUNTIME_MANIFEST).write_bytes(prepare_cuda_manifest(ROOT))
    print('Verified the YOLOv8m-1280 recording detector.')


def prepare_uvh26(device):
    python = ROOT / '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
    subprocess.run([str(python), '-I', '-S', str(ROOT / 'scripts/setup-uvh26.py'),
                    '--device', device], cwd=ROOT, check=True)
    _atomic(ROOT / UVH26_RUNTIME_MANIFEST, {'schema_version': 1, 'device': device})


def prepare_legacy_tinyclip(private):
    from study_classification.recording_visual_classification import _adaptive_policy
    from study_classification.visual_pilot import MODEL_ID, MODEL_REVISION, _MODEL_FILES, _verify_model_files

    _adaptive_policy()
    model = private / 'tinyclip'
    model.mkdir(exist_ok=True)
    for name, (size, expected) in _MODEL_FILES.items():
        fetch_verified(f'https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{name}?download=true',
                       model / name, size, expected)
    _verify_model_files(model)
    dependencies = ROOT / '.toolchain/studio-pilot'
    if not (dependencies / 'transformers/__init__.py').is_file():
        subprocess.run([str(ROOT / '.toolchain/uv/uv.exe'), 'pip', 'install',
                        '--python', str(environment_python(ROOT / 'vision-openvino/.venv')),
                        '--target', str(dependencies), 'transformers==4.57.6', 'numpy==1.26.4'], check=True)
    print('Verified the offline TinyCLIP classification assets.')


def migrate_studio(private, data, credentials):
    with psycopg.connect(host='127.0.0.1', port=DB_PORT, dbname='postgres', user='studio_admin',
                         password=credentials['admin_password'], connect_timeout=3, autocommit=True) as connection:
        actual = connection.execute("SELECT current_setting('data_directory')").fetchone()[0]
        if Path(actual).resolve() != data:
            raise SystemExit('Port 55437 is in use by a different PostgreSQL cluster')
        if not connection.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (DB_ROLE,)).fetchone():
            connection.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
                sql.Identifier(DB_ROLE), sql.Literal(credentials['password'])))
        connection.execute(sql.SQL('GRANT pg_read_all_settings TO {}').format(sql.Identifier(DB_ROLE)))
        if not connection.execute('SELECT 1 FROM pg_database WHERE datname = %s', (DB_NAME,)).fetchone():
            connection.execute(sql.SQL('CREATE DATABASE {} OWNER {}').format(
                sql.Identifier(DB_NAME), sql.Identifier(DB_ROLE)))
    engine = create_engine(database_url(credentials['password']), connect_args={'connect_timeout': 3})
    try:
        with engine.begin() as connection:
            verify_database(connection, private)
            config = Config(str(ROOT / 'backend/alembic.ini'))
            config.set_main_option('script_location', str(ROOT / 'backend/migrations'))
            config.attributes['connection'] = connection
            command.upgrade(config, 'head')
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--classification', action='store_true', help='Provision UVH-26 for new recording classifications')
    parser.add_argument('--cuda', action='store_true', help='Provision NVIDIA CUDA for the recording detector')
    parser.add_argument('--uvh26-device', choices=('cuda', 'cpu'), default='cuda',
                        help='Select the UVH-26 classifier device (default: cuda)')
    parser.add_argument('--legacy-tinyclip', action='store_true',
                        help='Provision TinyCLIP for unfinished recordings that already use that policy')
    args = parser.parse_args()
    if args.cuda and not args.classification:
        parser.error('--cuda requires --classification')
    private = ROOT / STUDIO_ROOT
    data = private / 'postgres'
    config_path = ROOT / DATABASE_CONFIG
    private.mkdir(parents=True, exist_ok=True)
    if private.resolve() != private:
        raise SystemExit('Review Studio requires a private directory inside this checkout')
    if not config_path.exists():
        if data.exists():
            raise SystemExit('Review Studio already has a cluster but its local credentials are missing')
        with config_path.open('x', encoding='utf-8') as config:
            json.dump({'password': token_hex(32), 'admin_password': token_hex(32)}, config)
    credentials = json.loads(config_path.read_text(encoding='utf-8'))
    if not (data / 'PG_VERSION').exists():
        initdb = ROOT / '.toolchain/postgresql/pgsql/bin/initdb.exe'
        with NamedTemporaryFile(dir=private, mode='w', encoding='ascii', delete=False) as handle:
            handle.write(credentials['admin_password'] + '\n')
            password_path = Path(handle.name)
        try:
            subprocess.run([str(initdb), '-D', str(data), '-U', 'studio_admin',
                            f'--pwfile={password_path}', '--auth=scram-sha-256',
                            '--encoding=UTF8', '--locale=C'], check=True)
        finally:
            password_path.unlink(missing_ok=True)
    with studio_database(ROOT):
        migrate_studio(private, data, credentials)
    print('Review Studio database is ready.')
    if args.classification:
        prepare_recording_detector(args.cuda)
        prepare_uvh26(args.uvh26_device)
    if args.legacy_tinyclip:
        prepare_legacy_tinyclip(private)


if __name__ == '__main__':
    main()
