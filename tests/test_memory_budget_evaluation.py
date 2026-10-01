import unittest
from experiments.memory_budget_evaluation import evaluate, retrieve, scenario

class MemoryBudgetTests(unittest.TestCase):
    def test_budget_and_current_truth(self):
        result = evaluate()
        self.assertEqual(len(result['rows']), 3600)
        for row in result['rows']:
            self.assertLessEqual(row['context_chars'], row['budget'])
            self.assertTrue(row['state_correct'])
            if row['case'] == 'missing_link':
                self.assertFalse(row['evidence_complete'])

    def test_future_and_deleted_state(self):
        events, queries = scenario(0)
        checkpoint = queries[0]['checkpoint']
        state, evidence, _ = retrieve(events[:checkpoint], 'gate0 opened', 'state_graph', 1600)
        self.assertNotIn('clue', state)
        self.assertEqual(state['location'], 'courtyard')
        self.assertTrue(all(e['id'] < checkpoint for e in evidence))
        self.assertIn(0, {e['id'] for e in evidence})

    def test_small_budget_fails_explicitly(self):
        events, _ = scenario(0)
        with self.assertRaises(ValueError):
            retrieve(events, 'gate0', 'state_graph', 1)

    def test_deterministic(self):
        self.assertEqual(scenario(7), scenario(7))
