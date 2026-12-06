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


def test_clock_and_workflow_have_explicit_live_dispatch_and_all_import_paths():
    import ast
    import plistlib
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[2]
    workflow = yaml.load((root / '.github/workflows/trends-pipeline.yml').read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    assert inputs['mode']['options'] == ['fast', 'full']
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
    clock = root / 'scripts/trends/clock'
    plist = plistlib.loads((clock / 'com.lascade.trends-clock.plist').read_bytes())
    assert plist['StartInterval'] == 900
    script = (clock / 'dispatch.sh').read_text()
    assert '-f dry_run=false' in script and '--ref main' in script
    assert 'find-generic-password' in script


def test_followups_do_not_inflate_event_time_to_live():
    rows=[{'eventId':'e','publishedAt':'2026-12-02T10:05:00Z'},
          {'eventId':'e','publishedAt':'2026-12-05T10:00:00Z'}]
    result=measures(rows,[{'event_id':'e','published_at':'2026-12-02T10:00:00Z'}],[],NOW)
    assert result['median_minutes']==5
