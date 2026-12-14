import unittest
from copy import deepcopy

from review import classify, compact, reuse, fingerprint
from work.scholar_audit import context_review, read_table, review_tasks, VOCAB


class Semantics(unittest.TestCase):
    def setUp(self):
        self.labels = {r[0] for r in read_table(VOCAB)[1:]}
        self.packet = dict(token='sample', evidence=[dict(text='')])

    def item(self, label, quote):
        self.packet['evidence'][0]['text'] += quote + '. '
        return dict(label=label, quote=quote, object=quote, contribution=quote, topic=quote,
                    reason=quote, level='高', role='本人', time='当前', source=0,
                    focus='本人研究', kind='本人研究陈述', limit='无', result='通过')

    def check(self, items, other=None):
        first = dict(token='sample', author='fixture A', items=items)
        peer = dict(token='sample', author='fixture B', items=deepcopy(items) if other is None else other)
        result, pending = classify(self.packet, first, peer, self.labels)
        return [v['label'] for v in result],pending

    def test_risk_without_explanation(self):
        for tag,quote in [('机械工程','brand mechanics'),('机械工程','game mechanics'),
                          ('艺术学','engineering ceramics'),('艺术学','metals and fibers'),
                          ('设计学','experimental design'),('数学','mathematics education'),
                          ('人工智能','using machine learning to predict infection'),
                          ('机器学习','uses deep learning'),('经济学','team with expertise in economics'),
                          ('数学','Professor of mathematics'),('数学','Department of mathematics'),
                          ('数学','teaches calculus'),('数学','PhD in mathematics'),
                          ('机械工程','Conference on Mechanical Engineering')]:
            with self.subTest(quote=quote):
                accepted,pending = self.check([self.item(tag,quote)])
                self.assertFalse(accepted)
                self.assertIn('需语境复核',pending[0])

    def test_real_intersection_allowed(self):
        items = [self.item('艺术学','I create ceramic sculptures'),
                 self.item('设计学','I develop interaction design methods'),
                 self.item('机械工程','I study robot kinematics')]
        for v in items:
            v['context'] = '独立研究贡献 '+v['quote']
        self.assertEqual(self.check(items),(['艺术学','设计学','机械工程'],[]))
        items[1]['focus']='工具'
        self.assertEqual(self.check(items)[0],['艺术学','机械工程'])

    def test_peer_only_and_blank(self):
        self.assertEqual(self.check([]),([],[]))
        self.assertEqual(self.check([], [self.item('数学','I study number theory')])[0],[])
        a=self.item('人工智能','I develop new algorithms')
        b=self.item('人工智能','using machine learning')
        self.assertFalse(self.check([a],[b])[0])
        self.assertTrue(self.check([a])[0])

    def test_multiple_claims(self):
        a=self.item('教育学','I study mathematics education and number theory')
        a.update(context='教育过程独立于数学理论',contribution='学习机制')
        b=dict(a,label='数学',context='另有数论研究',contribution='数论理论')
        self.assertEqual(self.check([a,b])[0],['教育学','数学'])
        self.assertIn('主方向分歧',self.check([a,b],[b,a])[1][0])
        b['contribution']=a['contribution']
        self.assertEqual(self.check([a,b])[0],['教育学'])
        del b['context']
        self.assertEqual(self.check([a,b])[0],['教育学'])

    def test_ambiguous_and_nonresearch(self):
        for focus in ('工具','背景','待核'):
            self.assertFalse(self.check([dict(self.item('数学','mathematical modelling'),focus=focus)])[0])
        self.assertFalse(list(context_review(['数学'],'数学','I study partial differential equations')))
        self.assertFalse(list(context_review(['人工智能'],'人工智能','I develop machine learning algorithms')))

    def test_group_and_reuse(self):
        a=self.item('人工智能','I develop autonomous agents')
        b=self.item('机器学习','I design learning algorithms')
        a['context']='多智能体规划'
        b['context']='学习收敛'
        self.assertEqual(len(self.check([a,b])[0]),2)
        b['contribution']=a['contribution']+'。'
        self.assertEqual(self.check([a,b])[0],['人工智能'])
        tasks=review_tasks([(2,'甲','a'),(2,'乙','b'),(2,'甲','a')])
        self.assertEqual(tasks,{2:{'甲':['a'],'乙':['b']}})
        p=self.packet
        e=p['evidence'][0]
        e.update(block=0,source_url='a')
        p.update(name='fixture',school='fixture',evidence=[e,dict(e,source_url='b')])
        self.assertEqual(compact(p)['texts'],[e['text']])
        self.assertEqual(len(compact(p)['sources']),2)
        card=dict(packet=deepcopy(p),decision=dict(token='sample',author='A',items=[a]),
                  review=dict(token='sample',author='B',items=[a]),pending=[])
        approved={'k':fingerprint(card)}
        self.assertFalse(reuse({'k':p},{'k':card},{},self.labels))
        self.assertIn('k',reuse({'k':p},{'k':card},approved,self.labels))
        p['token']='changed'
        self.assertFalse(reuse({'k':p},{'k':card},approved,self.labels))
