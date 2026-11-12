"""Back up local metadata, prove restore/upgrade, optionally apply additive passage storage.

No capture, inference or API service is started. The restore test uses a newly
created, uniquely named disposable database. Existing application data is never
deleted or relabelled. Credentials remain in-process and out of arguments/logs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from traffic_api.settings import PROJECT_ROOT, settings

EXPECTED_HEAD='c6d8e012b741'


def fingerprints(engine,tables=None):
    tables=tables or [name for name in inspect(engine).get_table_names(schema='public') if name!='alembic_version']
    values={}
    quote=engine.dialect.identifier_preparer.quote_identifier
    with engine.connect() as connection:
        # A fresh database may have a different database-level timezone from
        # the source. Normalize timestamp rendering while preserving instants.
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        connection.execute(text("SET LOCAL DateStyle TO 'ISO, YMD'"))
        for table in sorted(tables):
            rows=sorted(connection.execute(text(f'SELECT to_jsonb(t)::text FROM public.{quote(table)} AS t')).scalars())
            values[table]={'rows':len(rows),'sha256':hashlib.sha256(('\n'.join(rows)).encode()).hexdigest()}
    return values


def upgrade(engine):
    config=Config(str(PROJECT_ROOT/'backend/alembic.ini'))
    config.set_main_option('script_location',str(PROJECT_ROOT/'backend/migrations'))
    if ScriptDirectory.from_config(config).get_current_head()!=EXPECTED_HEAD:
        raise RuntimeError('Migration head differs from reviewed passage revision')
    with engine.begin() as connection:
        config.attributes['connection']=connection
        command.upgrade(config,EXPECTED_HEAD)


def pg_tool(name,url,extra):
    executable=PROJECT_ROOT/'.toolchain/postgresql/pgsql/bin'/f'{name}.exe'
    environment=os.environ.copy()
    environment['PGPASSWORD']=url.password or ''
    result=subprocess.run([str(executable),'-h',url.host,'-p',str(url.port or 5432),
        '-U',url.username,'-d',url.database,*extra],env=environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f'{name} failed; no schema application was attempted from this failure')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--verify-only',action='store_true')
    mode.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    url=make_url(settings.database_url)
    if url.get_backend_name()!='postgresql' or url.host not in {'127.0.0.1','localhost','::1'}:
        parser.error('Only this project\'s configured loopback PostgreSQL is allowed')
    if url.port != 5432 or url.database != 'traffic':
        parser.error('Only the configured local traffic database on port 5432 is allowed')
    with socket.socket() as probe:
        if probe.connect_ex(('127.0.0.1',8000))==0:
            parser.error('Stop the local API before preparing storage')
    suffix=uuid4().hex
    temporary_name='test_passage_restore_'+suffix
    if not re.fullmatch(r'test_passage_restore_[a-f0-9]{32}',temporary_name):
        raise RuntimeError('Invalid disposable database identity')
    backup=PROJECT_ROOT/'data/backups'/f'pre-passages-{suffix}.dump'
    backup.parent.mkdir(parents=True,exist_ok=True)
    evidence=PROJECT_ROOT/'output/vision/passage-counting-2026-11-09/migration'
    evidence.mkdir(parents=True,exist_ok=True)
    application=create_engine(url,pool_pre_ping=True)
    before=fingerprints(application)
    pg_tool('pg_dump',url,['--format=custom','--no-owner','--no-privileges','--file',str(backup)])
    admin_password=(PROJECT_ROOT/'.toolchain/postgres-admin-password.txt').read_text().strip()
    administrator=create_engine(url.set(username='postgres',password=admin_password),isolation_level='AUTOCOMMIT')
    restored=None;created=False
    report={'backup':str(backup.relative_to(PROJECT_ROOT)), 'backup_bytes':backup.stat().st_size,
        'backup_sha256':hashlib.sha256(backup.read_bytes()).hexdigest(),'before':before,
        'restore_verified':False,'restored_upgrade_verified':False,'applied_to_local_project':False}
    try:
        with administrator.connect() as connection:
            # This name is generated here and validated above, never caller input.
            owner=connection.dialect.identifier_preparer.quote_identifier(url.username)
            connection.execute(text(f'CREATE DATABASE "{temporary_name}" OWNER {owner}'))
            created=True
        restore_url=url.set(database=temporary_name)
        pg_tool('pg_restore',restore_url,['--no-owner','--no-privileges','--exit-on-error',str(backup)])
        restored=create_engine(restore_url,pool_pre_ping=True)
        report['restored_before_upgrade']=fingerprints(restored,list(before))
        if report['restored_before_upgrade']!=before:
            raise RuntimeError('Restored legacy data fingerprint differs')
        report['restore_verified']=True
        upgrade(restored)
        upgrade(restored)
        if fingerprints(restored,list(before))!=before:
            raise RuntimeError('Restored upgrade changed legacy rows')
        report['restored_upgrade_verified']=True
        if args.apply:
            if fingerprints(application,list(before))!=before:
                raise RuntimeError('Application data changed during preparation; retry with a fresh backup')
            upgrade(application)
            if fingerprints(application,list(before))!=before:
                raise RuntimeError('Post-upgrade legacy fingerprint mismatch; retain backup and investigate')
            report['applied_to_local_project']=True
        report['after']=fingerprints(application,list(before))
        with application.connect() as connection:
            report['local_revision']=connection.execute(text('SELECT version_num FROM alembic_version')).scalar()
        report['cpu_only']=settings.analysis_device=='cpu'
        report['classifier_enabled']=settings.study_classification_enabled
        target=evidence/('migration-applied.json' if args.apply else 'backup-restore-verification.json')
        target.write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({key:report[key] for key in ('restore_verified','restored_upgrade_verified',
            'applied_to_local_project','local_revision','cpu_only','classifier_enabled')}))
    finally:
        if restored is not None:restored.dispose()
        application.dispose()
        try:
            if created:
                with administrator.connect() as connection:
                    connection.execute(text(f'DROP DATABASE "{temporary_name}" WITH (FORCE)'))
        finally:
            administrator.dispose()
            (evidence/f'backup-restore-attempt-{suffix}.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')


if __name__=='__main__':
    main()
