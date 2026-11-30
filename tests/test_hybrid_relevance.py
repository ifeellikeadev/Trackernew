from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
import yaml
from src.hybrid_relevance import hybrid_rank, owns, sections
from src.matching import score_jobs

PROFILE=yaml.safe_load((Path(__file__).resolve().parents[1]/'config/cv_profile.yaml').read_text(encoding='utf-8'))
DUTIES='Own the end-to-end rollout of a shared data platform and lead vendor delivery through testing and handover.'

def score(text,title='Project Manager'):
    return score_jobs([dict(title=title,description=text)],PROFILE)[0]

class RelevanceTests(unittest.TestCase):
    def test_owner_outscores_support(self):
        owned=score('Responsibilities: '+DUTIES)
        support=score('Responsibilities: Support delivery meetings, track stakeholders, and maintain project budget status reports for management.')
        self.assertGreater(owned['relevance_score'], support['relevance_score'])
        self.assertIn('Explicit ownership',owned['relevance_evidence'])
        self.assertFalse(owns('Manage the project budget and communicate with stakeholders'))
        self.assertFalse(owns('Support the PM who leads the rollout'))

    def test_german_ownership(self):
        job=score('Deine Aufgaben: Du verantwortest die Einführung einer Datenplattform und koordinierst externe Anbieter bis zur Abnahme.', 'IT Projektleiter')
        self.assertIn('Explicit ownership', job['relevance_evidence'])

    def test_preferred_vs_required(self):
        template='Responsibilities: '+DUTIES+' {}: Deutsch C1; PMP.'
        required,preferred=[score(template.format(x)) for x in ('Must-haves','Nice-to-haves')]
        self.assertIn('Required: German C1',required['relevance_notes'])
        self.assertIn('Preferred: PMP (documented)',preferred['relevance_notes'])
        self.assertEqual(required['relevance_score'],preferred['relevance_score'])

    def test_ambiguous_and_negated(self):
        job=score('Responsibilities: '+DUTIES+' Your profile: German C1. PMP is not required.')
        self.assertIn('Check wording: German C1',job['relevance_notes'])
        self.assertNotIn('PMP',job['relevance_notes'])

    def test_requirement_line_without_heading(self):
        job=score('Responsibilities: '+DUTIES+' German C1 required.')
        self.assertIn('Required: German C1',job['relevance_notes'])
        self.assertNotIn('German C1', ' '.join(job['_fit_duties']))

    def test_markup_and_boilerplate(self):
        job=score('<h2>About us</h2><p>We own all project delivery worldwide.</p><h2>Responsibilities</h2><p>'+DUTIES+'</p><h2>Benefits</h2><p>We manage delivery for many vendors.</p>')
        self.assertEqual(job['_fit_duties'],[DUTIES])

    def test_missing_description_stays_visible(self):
        rows=[{'title':'Project Manager','description':''},{'title':'Project Manager','description':'Minimum qualifications: German C1.'}]
        self.assertIs(score_jobs(rows,PROFILE), rows)
        self.assertEqual(len(rows),2)
        self.assertTrue(all(j['relevance_score'] is None for j in rows))
        self.assertIn('Required: German C1',rows[1]['relevance_notes'])

    def test_mocked_semantics(self):
        job=score('Responsibilities: '+DUTIES+' Minimum qualifications: German C1.')
        no_desc=score('')
        original=deepcopy(job)
        calls=[]
        def fake(xs):
            calls.extend(xs)
            return [[1.0,0.] for _ in xs]
        self.assertEqual(hybrid_rank([job,no_desc],PROFILE,encode=fake),1)
        self.assertGreater(job['relevance_score'],original['relevance_score'])
        self.assertLessEqual(job['relevance_score']-original['relevance_score'],2)
        self.assertEqual(job['relevance_notes'],original['relevance_notes'])
        self.assertTrue(job['relevance_evidence'].startswith('Hybrid v2'))
        self.assertIsNone(no_desc['relevance_score'])
        self.assertFalse(any('German C1' in x for x in calls if x.startswith('query:')))
        self.assertTrue(any(x.startswith('passage: ') for x in calls))

    def test_load_failure_keeps_rules_scores(self):
        job=score('Responsibilities: '+DUTIES)
        previous=deepcopy(job)
        with patch.dict('os.environ',{'TRACKER_EMBEDDINGS':'1'}), patch('src.hybrid_relevance.load_encoder',side_effect=OSError):
            with self.assertLogs('src.hybrid_relevance',level='WARNING'):
                self.assertEqual(hybrid_rank([job],PROFILE),0)
        self.assertEqual(job,previous)

    def test_no_model_when_disabled(self):
        with patch.dict('os.environ',{'TRACKER_EMBEDDINGS':'0'}), patch('src.hybrid_relevance.load_encoder') as loader:
            self.assertEqual(hybrid_rank([score('Responsibilities: '+DUTIES)],PROFILE),0)
            loader.assert_not_called()
