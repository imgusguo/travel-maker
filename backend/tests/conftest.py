import json
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from app.config import ROOT
from tests.persistence_support import isolated_database, MIGRATIONS, CREATED, CLEANED

REPORTS = []
SCHEMA = {}
RACES = []
REFERENCE_RESULTS = []


@pytest.fixture(scope='session')
def persistence_engine():
    with isolated_database(incremental=True) as engine:
        inspector = inspect(engine)
        for name in inspector.get_table_names():
            SCHEMA[name] = {
                'columns':[{'name':c['name'],'type':str(c['type']),'nullable':c['nullable']} for c in inspector.get_columns(name)],
                'foreign_keys':inspector.get_foreign_keys(name),
                'unique_constraints':inspector.get_unique_constraints(name),
                'checks':inspector.get_check_constraints(name),
                'indexes':inspector.get_indexes(name),
            }
        yield engine


def pytest_runtest_logreport(report):
    if report.when == 'call' or report.failed:
        REPORTS.append({'test':report.nodeid,'phase':report.when,'outcome':report.outcome})


def pytest_sessionfinish(session, exitstatus):
    if not CREATED:
        return
    path = Path(os.environ.get('TM_PERSISTENCE_EVIDENCE', str(ROOT/'.local/p0-02-db-tests.json')))
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps({'pytest_exit':int(exitstatus),'real_postgresql':True,
        'migration_runs':MIGRATIONS,'created_databases':CREATED,'cleaned_databases':CLEANED,
        'cleanup_complete':sorted(CREATED)==sorted(CLEANED),'tests':REPORTS,'concurrency':RACES,
        'review_result_references':REFERENCE_RESULTS,
        'authentication_cleanup':getattr(sys.modules.get('tests.test_auth'), 'AUTH_RESULTS', []),
        'authentication_observations':getattr(sys.modules.get('tests.test_auth'), 'AUTH_OBSERVATIONS', []),
        'business_cleanup':getattr(sys.modules.get('tests.test_business'), 'BUSINESS_RESULTS', []),
        'execution_cleanup':getattr(sys.modules.get('tests.test_execution'), 'EXECUTION_RESULTS', []),
        'schema':SCHEMA},
        ensure_ascii=False,indent=2,default=str)+'\n',encoding='utf-8')
