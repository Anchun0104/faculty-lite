import unittest
from measure import collection, evaluate, summarize


class Usage(unittest.TestCase):
    def test_collection_accounts_for_failed_requests_and_replay_separately(self):
        rows=[dict(url='a',requested=True),dict(url='a',requested=True,parser='x'),
              dict(url='a',cached=True,reused=True,parser='x'),dict(url='b',requested=False)]
        metrics=collection(rows,2)
        self.assertEqual((metrics['requests_per_100'],metrics['repeated_requests']),(100,1))
        self.assertEqual((metrics['raw_cache_rate'],metrics['parse_cache_rate']),(.25,.5))

    def test_reference(self):
        p={'a':dict(token='x',labels=['乙','甲','丙'],risks=['甲','乙']),
           'b':dict(token='y',labels=[],risks=[])}
        r={'a':dict(token='x',status='已裁决',record='fixture',labels=['甲','乙'],valid=['甲','乙']),
           'b':dict(token='y',status='证据不足')}
        report=evaluate(p,r,set('甲乙丙'))
        self.assertEqual(report['precision'],2/3)
        self.assertEqual(report['recall'],1)
        self.assertEqual(report['rank1'],0)
        self.assertEqual(report['false_share'],1)
        self.assertEqual(report['miss_rate'],1)
        self.assertEqual(report['retention'],1)
        self.assertEqual(report['tasks_per_100'],50)
        self.assertIsNone(report['fill'])
        self.assertEqual(report['fill_bounds'],[.5,1])
        r['b']['token']='old'
        with self.assertRaises(ValueError):
            evaluate(p,r,set('甲乙丙'))

    def test_incomplete(self):
        rec=dict(id='a',stage='review',input=10,output=3,seconds=2,source='fixture')
        log=dict(calls=[rec,rec],people=2)
        self.assertIsNone(summarize(log)['total_tokens'])
        self.assertIsNone(summarize(log)['tokens_per_100'])
        log['complete']=True
        self.assertEqual(summarize(log)['total_tokens'],13)
        self.assertEqual(summarize(log)['tokens_per_100'],650)
        log['calls'].append(dict(rec,input=20))
        with self.assertRaises(ValueError):
            summarize(log)
