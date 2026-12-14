import unittest
from measure import summarize


class Usage(unittest.TestCase):
    def test_incomplete(self):
        rec=dict(id='a',stage='review',input=10,output=3,seconds=2,source='fixture')
        log=dict(calls=[rec,rec])
        self.assertIsNone(summarize(log)['total_tokens'])
        log['complete']=True
        self.assertEqual(summarize(log)['total_tokens'],13)
        log['calls'].append(dict(rec,input=20))
        with self.assertRaises(ValueError):
            summarize(log)
