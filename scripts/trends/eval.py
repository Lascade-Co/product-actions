"""Compare Trends editorial decisions on frozen articles, using the local inference gateway."""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / 'common'))

from tr_budget import MODEL_PRICES
from tr_eval import evaluate, normalize_phrase
from tr_eval_model import EvalModel


def usage(calls):
    live = [c for c in calls if not c['cached']]
    tokens, estimate, unpriced = 0, 0, 0
    for call in live:
        counts = call.get('usage', {})
        tokens += counts.get('total_tokens', counts.get('prompt_tokens', 0) + counts.get('completion_tokens', 0))
        prices = MODEL_PRICES.get(call['model'])
        if prices and 'prompt_tokens' in counts and 'completion_tokens' in counts:
            estimate += (prices[0] * counts['prompt_tokens'] + prices[1] * counts['completion_tokens']) / 1_000_000
        else:
            unpriced += 1
    return {'uncached':len(live), 'cached':len(calls) - len(live), 'reported_tokens':tokens,
            'reference_usd':round(estimate, 6) if live and not unpriced else None, 'unpriced':unpriced}


def load_case(path):
    case = json.loads(path.read_text())
    if not isinstance(case, dict) or case.get('id') != path.stem:
        raise ValueError('id must match filename')
    if not datetime.fromisoformat(case['now'].replace('Z', '+00:00')).tzinfo:
        raise ValueError('now must include a UTC offset')
    count = case['expected']['count']
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError('expected.count must be a nonnegative integer or null')
    groups = case['expected'].get('must_include_any', [])
    if not isinstance(groups, list) or any(
        not isinstance(group, list) or not group or
        any(not isinstance(p, str) or not normalize_phrase(p) for p in group) for group in groups
    ):
        raise ValueError('expected.must_include_any must be a list of nonempty lists of nonblank phrases')
    if not isinstance(case['sources'], list) or not case['sources']:
        raise ValueError('sources must be a nonempty list')
    for s in case['sources']:
        for key in ('url', 'outlet', 'title', 'published', 'html' if 'html' in s else 'text'):
            if not isinstance(s[key], str):
                raise ValueError(f'non-string source {key}')
        datetime.fromisoformat(s['published'].replace('Z', '+00:00'))
    for r in case.get('index', []):
        if not all(r.get(key) for key in ('title', 'slug', 'publishedAt')):
            raise ValueError('invalid index row')
    return case


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    select = p.add_mutually_exclusive_group()
    select.add_argument('--case', action='append', dest='cases', help='case ID (repeatable; default: tanker-fire)')
    select.add_argument('--all', action='store_true', help='run every case; may make many inference requests')
    select.add_argument('--list', action='store_true', help='list fixtures without calling the gateway')
    p.add_argument('--cases-dir', type=Path, default=HERE / 'eval_cases')
    models = p.add_mutually_exclusive_group()
    models.add_argument('--provider', default='claude', help='claude (production routing), codex, hybrid (codex for grouping only), or gateway model ID')
    models.add_argument('--compare', nargs='+', metavar='MODEL', help='compare providers on the same cases')
    p.add_argument('--verifier', help='override only the claim checker, e.g. codex')
    cache = p.add_mutually_exclusive_group()
    cache.add_argument('--offline', action='store_true', help='never query the gateway; fail on cache miss')
    cache.add_argument('--refresh', action='store_true', help='replace cached responses with fresh inference')
    p.add_argument('--cache-dir', type=Path, default=ROOT / '.cache/trends-eval')
    p.add_argument('--report', type=Path, help='new JSON report (default: out/trends-eval/<timestamp>.json)')
    args = p.parse_args(argv)
    files = {path.stem:path for path in sorted(args.cases_dir.glob('*.json'))}
    if not files:
        p.error('no case files found')
    selected = list(files) if args.all or args.list else args.cases or ['tanker-fire']
    cases = []
    for name in selected:
        if name not in files:
            p.error(f'unknown case: {name} (see --list)')
        try:
            case = load_case(files[name])
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            p.error(f'invalid fixture {name}: {exc}')
        cases.append(case)
        if args.list:
            print(f"{name}: {case.get('description', '')}")
    if args.list:
        return 0
    providers = args.compare or [args.provider]
    if args.compare and len(set(providers)) < 2:
        p.error('--compare needs at least two different providers')
    now = datetime.now(timezone.utc)
    path = args.report or ROOT / 'out/trends-eval' / now.strftime('%Y%m%dT%H%M%S%fZ.json')
    if path.exists():
        p.error('report already exists; choose a new path')
    path.parent.mkdir(parents=True, exist_ok=True)
    results = []
    print('Local evaluation only. No publishing. Report:', path, flush=True)
    for case in cases:
        for provider in providers:
            model = EvalModel(provider, args.cache_dir, verifier=args.verifier, offline=args.offline, refresh=args.refresh)
            print(f"{case['id']} / {provider}:", end=' ', flush=True)
            result = evaluate(case, model)
            stats = usage(model.calls)
            result.update(provider=provider, verifier=args.verifier or provider, usage=stats)
            results.append(result)
            print(f"{result['outcome'].upper()} | {len(result['stories'])} previews | "
                  f"{stats['uncached']} uncached, {stats['cached']} cached | {stats['reported_tokens']} reported tokens", flush=True)
            for detail in result['mismatches'] + [reason for _, reason in result['failed'] + result['skipped']]:
                print('  ', json.dumps(detail, ensure_ascii=True)[:300], flush=True)
    totals = {provider:dict(Counter(r['outcome'] for r in results if r['provider'] == provider)) for provider in providers}
    with path.open('x') as out:
        json.dump({'started':now.isoformat(), 'totals':totals, 'results':results}, out, indent=2, ensure_ascii=False)
    print('Results:', json.dumps(totals))
    return int(any(r['outcome'] in ('fail', 'error') for r in results))


if __name__ == '__main__':
    raise SystemExit(main())
