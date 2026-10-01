"""Synthetic evidence retention under equal character budgets; no LLM claims."""
import json
import random
import re
from statistics import mean

MODES = ('state', 'state_lexical', 'state_graph')
BUDGETS = (600, 1000, 1600)


def render(state, evidence):
    return json.dumps({'current_state': state, 'evidence': evidence}, ensure_ascii=False, sort_keys=True)


def replay(events):
    state = {}
    for event in events:
        if event['op'] == 'delete':
            state.pop(event['key'], None)
        else:
            state[event['key']] = event['value']
    return state


def words(text):
    return set(re.findall(r'\w+', text.lower()))


def retrieve(events, query, mode, budget):
    # No gold IDs enter retrieval. Reserve exact serialized state first.
    state = replay(events)
    if len(render(state, [])) > budget:
        raise ValueError('Budget cannot fit authoritative state')
    ranked = sorted(events, key=lambda e: (-len(words(query) & words(e['text'])), -e['id']))
    by_id = {e['id']: e for e in events}
    selected, seen, lookups = [], set(), 0
    if mode != 'state':
        for event in ranked:
            if not (words(query) & words(event['text'])):
                continue
            candidates = [event]
            if mode == 'state_graph':
                for parent in event['parents']:
                    lookups += 1
                    if parent in by_id:
                        candidates.append(by_id[parent])
            for candidate in candidates:
                if candidate['id'] in seen:
                    continue
                seen.add(candidate['id'])
                if len(render(state, selected + [candidate])) <= budget:
                    selected.append(candidate)
    return state, selected, lookups


def scenario(seed):
    rng = random.Random(seed)
    events, queries = [], []
    def add(key, value, text, parents=(), op='set'):
        event = dict(id=len(events), key=key, value=value, text=text, parents=list(parents), op=op)
        events.append(event)
        return event['id']
    for chapter in range(5):
        label = f'gate{chapter}'
        clue = add('clue', 'key', f'{label} brass key discovered')
        trust = add('relationship', 70, 'Mina trusts Jun after rescue')
        for _ in range(12):
            add('emotion', rng.choice(['calm', 'afraid', 'happy']), 'Mina mood changes')
        gate = add('location', 'hall', f'{label} opened by Jun', (clue, trust))
        correction = add('location', 'courtyard', f'{label} location corrected to courtyard', (gate,))
        add('clue', None, f'{label} brass key discarded', (clue,), 'delete')
        broken = add('event', 'alarm', f'{label} alarm sounded', (9999,))
        for _ in range(2):
            add('emotion', 'calm', 'Mina breathes slowly')
        queries.extend([
            dict(checkpoint=len(events), query=f'Why was {label} opened?', gold=[gate, clue, trust], case='multi_parent'),
            dict(checkpoint=len(events), query=f'{label} corrected location', gold=[correction, gate], case='correction'),
            dict(checkpoint=len(events), query=f'{label} discarded key', gold=[clue], case='deleted_state_historical_evidence'),
            dict(checkpoint=len(events), query=f'{label} alarm cause', gold=[broken, 9999], case='missing_link'),
        ])
    return events, queries


def evaluate():
    rows = []
    for seed in range(20):
        events, queries = scenario(seed)
        for query in queries:
            available = events[:query['checkpoint']]
            expected = {'relationship': 70, 'emotion': 'calm', 'location': 'courtyard', 'event': 'alarm'}
            for budget in BUDGETS:
                for mode in MODES:
                    state, evidence, lookups = retrieve(available, query['query'], mode, budget)
                    ids, gold = {e['id'] for e in evidence}, set(query['gold'])
                    rows.append(dict(seed=seed, checkpoint=query['checkpoint'], case=query['case'],
                                     budget=budget, mode=mode, state_correct=state == expected,
                                     evidence_complete=gold <= ids, evidence_recall=len(gold & ids)/len(gold),
                                     unavailable_gold=len(gold - {e['id'] for e in available}),
                                     context_chars=len(render(state, evidence)), edge_lookups=lookups))
    summary = []
    for budget in BUDGETS:
        for mode in MODES:
            selected = [r for r in rows if r['budget'] == budget and r['mode'] == mode]
            summary.append(dict(budget=budget, mode=mode, queries=len(selected),
                                state_correct=sum(r['state_correct'] for r in selected),
                                evidence_complete=sum(r['evidence_complete'] for r in selected),
                                mean_recall=round(mean(r['evidence_recall'] for r in selected), 4),
                                mean_context_chars=round(mean(r['context_chars'] for r in selected), 2),
                                mean_edge_lookups=round(mean(r['edge_lookups'] for r in selected), 2)))
    return dict(kind='synthetic_budget_matched_evidence_retention', scenarios=20,
                limitations=['Lexical retrieval, not production embeddings', 'Explicit fixture links, not inferred causality',
                             'Characters are not provider tokens', 'No model reasoning, latency or billing measurement',
                             'Missing gold evidence intentionally counts as incomplete'], summary=summary, rows=rows)


if __name__ == '__main__':
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
