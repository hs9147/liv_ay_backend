"""Offline memory isolation experiment; no LLM, vector DB or billing claims."""
import argparse
import json
import random
from statistics import median

MODES = ('full_history', 'window_5', 'summary', 'state', 'state_rag', 'dependency_graph')


def evaluate():
    rows = []
    for seed in range(20):
        rng = random.Random(seed)
        history, state = [], {}
        # Explicit causal links are scenario annotations, not inferred causality.
        for turn in range(100):
            key = rng.choice(('location', 'emotion', 'relationship', 'event'))
            item = {'id': turn, 'key': key, 'value': rng.randrange(10),
                    'parent': history[-1]['id'] if history else None}
            history.append(item)
            state[key] = item
        # Independent oracle built from the complete event stream.
        oracle = {}
        for item in history:
            oracle[item['key']] = item['value']
        current_queries = list(oracle)
        past_ids = [0, 10, 30, 60, 90]
        for mode in MODES:
            if mode == 'full_history':
                selected = history
            elif mode == 'window_5':
                selected = history[-5:]
            elif mode == 'summary':
                # Lossy deterministic summary: retain latest value per field.
                selected = list(state.values())
            elif mode == 'state':
                selected = list(state.values())
            elif mode == 'state_rag':
                # Oracle key lookup isolates storage availability from retrieval quality.
                selected = list(state.values()) + [history[i] for i in past_ids]
            else:
                selected = list(state.values()) + [history[i] for i in past_ids]
                selected += [history[history[i]['parent']] for i in past_ids
                             if history[i]['parent'] is not None]
            by_id = {x['id']: x for x in selected}
            latest = {}
            for x in sorted(by_id.values(), key=lambda x: x['id']):
                latest[x['key']] = x['value']
            current = sum(latest.get(k) == oracle[k] for k in current_queries)
            past = sum(i in by_id for i in past_ids)
            dependencies = sum(i in by_id and (history[i]['parent'] is None or
                               history[i]['parent'] in by_id) for i in past_ids)
            rows.append({'seed': seed, 'mode': mode, 'current_correct': current,
                         'current_total': len(current_queries), 'past_correct': past,
                         'past_total': len(past_ids), 'dependency_correct': dependencies,
                         'dependency_total': len(past_ids),
                         'context_chars': len(json.dumps(list(by_id.values()), ensure_ascii=False))})
    return {'kind': 'deterministic_storage_availability', 'scenarios': 20,
            'limitations': ['No model generation or character consistency evaluation',
                           'State+RAG uses oracle lookup, not production retrieval',
                           'Graph links are explicit annotations; no causal inference',
                           'Summary and state share retention but have different intended semantics'],
            'rows': rows}


def analyze_logs(entries):
    valid, missing = [], 0
    for entry in entries:
        payload = entry.get('jsonPayload', {})
        fields = payload.get('contextChars')
        if not isinstance(fields, dict):
            missing += 1
            continue
        required = ('state', 'rag', 'history', 'totalPrompt')
        if any(not isinstance(fields.get(k), (int, float)) or isinstance(fields[k], bool)
               or fields[k] < 0 for k in required):
            missing += 1
            continue
        valid.append(fields)
    return {'records': len(entries), 'valid': len(valid), 'missing_or_invalid': missing,
            'medians': {k: median(x[k] for x in valid) for k in required} if valid else {},
            'note': 'Component sizes use different renderings. Do not sum into prompt percentages.'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--logs', help='Cloud Logging JSON array exported from gcloud')
    args = parser.parse_args()
    if args.logs:
        with open(args.logs, encoding='utf-8') as f:
            result = analyze_logs(json.load(f))
    else:
        result = evaluate()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
