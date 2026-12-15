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

    def test_secondary_order(self):
        a,b,c = [dict(self.item(tag,q),context=q) for tag,q in
                 [('艺术学','I sculpt'),('设计学','I study interaction'),('机械工程','I study gears')]]
        kept,pending = self.check([a,b,c],[a,c,b])
        self.assertCountEqual(kept,['艺术学','设计学','机械工程'])
        self.assertIn('次方向分歧',' '.join(pending))
        card=dict(packet=self.packet,decision=dict(token='sample',author='A',items=[a,b,c]),
                  review=dict(token='sample',author='B',items=[a,c,b]),pending=[])
        self.assertFalse(reuse({'k':self.packet},{'k':card},{'k':fingerprint(card)},self.labels))

    def test_missing_and_invalid_are_local(self):
        a=self.item('医学','I study therapy')
        b=dict(self.item('生物医学工程','I develop implants'),context='独立的植入器械研究')
        for bad in [dict(a,label='未知'),{},dict(a,label=[])]:
            kept,pending=self.check([a,bad,b],[a,b])
            self.assertEqual(kept,['医学','生物医学工程'])
            self.assertTrue(pending)
        self.assertIn('缺失',' '.join(self.check([a,b],[a])[1]))
        kept,issues=self.check([a],[b])
        self.assertFalse(kept)
        self.assertIn('主方向分歧',issues[0])
        self.assertIn('原主方向未通过',self.check([dict(a,focus='工具'),b],[a,b])[1][0])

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
        for focus in ('工具','背景','待核','研究对象','应用场景','教育经历','教学'):
            self.assertFalse(self.check([dict(self.item('数学','mathematical modelling'),focus=focus)])[0])
        self.assertFalse(list(context_review(['数学'],'数学','I study partial differential equations')))
        self.assertFalse(list(context_review(['人工智能'],'人工智能','I develop machine learning algorithms')))

    def test_independent_lines_and_nested_quotes(self):
        for tag,quote,focus in [('医学','I provide outpatient care','临床服务'),
                                ('计算机科学','I use simulations in ecology','工具'),
                                ('金融学','I apply models to banking','应用场景'),
                                ('管理学','I teach management','教学'),
                                ('经济学','I received a degree in economics','教育经历')]:
            self.assertFalse(self.check([dict(self.item(tag,quote),focus=focus)])[0])
        a=self.item('经济学','I study market entry and derive new asset pricing models')
        b=self.item('金融学','derive new asset pricing models')
        c=self.item('管理学','I study organizational change')
        self.assertEqual(self.check([a,b,c])[0],['经济学','管理学'])
        b['context']='资产定价模型独立于市场进入研究'
        self.assertEqual(self.check([a,b,c])[0],['经济学','金融学','管理学'])
        self.assertEqual(self.check([a,b,c],[a,dict(b,contribution=a['contribution']),c])[0],
                         ['经济学','管理学'])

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
