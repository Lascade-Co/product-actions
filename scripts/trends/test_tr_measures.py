from datetime import datetime, timezone
from tr_report import measures, summary_due, Report

NOW = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)


def test_summary_is_once_per_pacific_day_after_0545():
    assert summary_due(NOW, None)
    assert not summary_due(NOW, '2026-12-05')
    assert not summary_due(NOW.replace(hour=13, minute=44), None)


def test_measurements_separate_corrections_and_unconfirmed_and_exclude_date_only():
    rows = [dict(slug='a', eventId='e', publishedAt='2026-12-05T12:00:00Z', status='confirmed'),
            dict(slug='b', publishedAt='2026-12-01T00:00:00Z', status='developing')]
    leads = [dict(event_id='e', published_at='2026-12-05T11:00:00Z', benchmark=True, importance=3),
             dict(event_id='miss', published_at='2026-12-05', benchmark=True, importance=4)]
    result = measures(rows, leads, [{'slug':'correction'}], NOW)
    assert result['coverage'] == '1/2'
    assert result['median_minutes'] == 60
    assert result['wrong_stories'] == 1
    assert result['unconfirmed_72h'] == 1
    assert result['traffic'] == 'not measured (Search Console access not configured)'


def test_report_includes_spend_and_daily_measurements():
    report = Report(dry=False, spent_micros=1234567, daily={'coverage':'1/2', 'wrong_stories':0})
    assert '$1.23 / $150' in report.render()
    assert 'coverage: 1/2' in report.render()


def test_scheduler_doc_and_workflow_have_explicit_live_dispatch_and_all_import_paths():
    import ast
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[2]
    workflow = yaml.load((root / '.github/workflows/trends-pipeline.yml').read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    # The cadence comes from desk state; the trigger carries no mode hint.
    assert set(inputs) == {'dry_run', 'max_stories'}
    assert workflow['concurrency'] == {'group': 'trends-pipeline', 'cancel-in-progress': 'false'}
    steps = workflow['jobs']['publish']['steps']
    sparse = next(s['with']['sparse-checkout'].split() for s in steps if s.get('uses', '').startswith('actions/checkout'))
    assert {'scripts/trends','scripts/common','data','requirements.txt'} <= set(sparse)
    for module in (root / 'scripts/trends').glob('*.py'):
        if module.name.startswith('test_'):
            continue
        tree = ast.parse(module.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                name = node.module.split('.')[0]
                for local in (root / 'scripts').glob(f'*/{name}.py'):
                    assert str(local.parent.relative_to(root)) in sparse
    assert not (root / 'scripts/trends/clock').exists()
    doc = (root / 'scripts/trends/SCHEDULER.md').read_text()
    assert ('https://api.github.com/repos/Lascade-Co/product-actions/actions/workflows/'
            'trends-pipeline.yml/dispatches') in doc
    assert '{"ref":"main","inputs":{"dry_run":"false"}}' in doc
    for header in ('Bearer <token>', 'application/vnd.github+json', 'X-GitHub-Api-Version', '2022-11-28'):
        assert header in doc
    assert 'Every 30 minutes' in doc and '204' in doc


def test_followups_do_not_inflate_event_time_to_live():
    rows=[{'eventId':'e','publishedAt':'2026-12-02T10:05:00Z'},
          {'eventId':'e','publishedAt':'2026-12-05T10:00:00Z'}]
    result=measures(rows,[{'event_id':'e','published_at':'2026-12-02T10:00:00Z'}],[],NOW)
    assert result['median_minutes']==5


def test_workflow_inherits_all_optional_desk_configuration_without_overrides():
    import ast
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[2]
    workflow_text = (root / '.github/workflows/trends-pipeline.yml').read_text()
    workflow = yaml.load(workflow_text, Loader=yaml.BaseLoader)
    job = workflow['jobs']['publish']
    steps = job['steps']
    importer = next(s for s in steps if s.get('uses', '').startswith('Infisical/secrets-action'))
    run = next(s for s in steps if s.get('name') == 'Run the Trends pipeline')
    assert importer['with']['export-type'] == 'env'
    assert importer['with']['secret-path'] == '/trends-pipeline'
    assert steps.index(importer) < steps.index(run)
    existing = {'TRENDS_PUBLISH_SECRET', 'MARINERADAR_SITE_ORIGIN', 'CLAUDE_API_KEY',
                'GEMINI_API_KEY', 'SCRAPECREATORS_API_KEY', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'}
    tree = ast.parse((root / 'scripts/trends/trends_main.py').read_text())
    reads = {node.args[0].value for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name) and node.func.value.id == 'env'
             and node.func.attr == 'get' and node.args and isinstance(node.args[0], ast.Constant)}
    reads.update(node.slice.value for node in ast.walk(tree)
                 if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                 and node.value.id == 'env' and isinstance(node.slice, ast.Constant))
    optional = {'INGEST_QUERY_SECRET', 'INGEST_QUERY_ENDPOINT', 'SHIP_API_KEY',
                'SHIP_API_ORIGIN', 'SCRAPECREATORS_CREDIT_MICROS'}
    assert reads - existing == optional
    # GitHub carries all Infisical-exported environment values into subsequent steps.
    # Do not shadow optional values with empty secret expressions or clear the environment.
    for scope in (workflow, job, run):
        assert optional.isdisjoint(scope.get('env', {}))
    assert 'env -i' not in run['run'] and 'unset ' not in run['run']
    assert all(name in workflow_text for name in optional)


def test_measures_distinguishes_desk_and_editorial_corrections():
    rows = [{'slug':'original','correctedBy':'follow-up'},
            {'slug':'another','correctedBy':'correction'},
            {'slug':'original','correctedBy':'follow-up'},
            {'slug':'disputed-only','disputed':True}]
    editorial = [{'slug':'original'}, {'slug':'editorial-only'}]
    result = measures(rows, [], editorial, NOW)
    assert result['desk_corrections'] == 2
    assert result['wrong_stories'] == 2
    rendered = Report(False, daily=result).render()
    assert 'desk_corrections: 2' in rendered and 'editorial_takedowns_corrections: 2' in rendered


def test_missing_editorial_log_does_not_hide_known_desk_corrections():
    result = measures([{'slug':'original','correctedBy':'correction'}], [], None, NOW)
    assert result['desk_corrections'] == 1
    assert result['wrong_stories'] == 'not measured (corrections unavailable)'
