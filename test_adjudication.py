import json
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from deliver import deliver, verify
from measure import summarize
from review import classify, fingerprint, load, packets, reuse, write
from test_lite import fixture
from work.scholar_audit import VOCAB, read_table


class Adjudication(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _,self.roster,batch,first,peer = fixture(self.root)
        self.p = batch['0']
        self.a,self.b = deepcopy(first['0']),deepcopy(peer['0'])
        self.x,self.y = self.a['items']
        self.labels = {r[0] for r in read_table(VOCAB)[1:]}
        self.pass_x = dict(result='通过',valid=['decision','review'],level='高',reason='本人直接研究反馈')
        self.pass_y = dict(result='通过',valid=['decision'],level='中',reason='本人另有数论研究')
        self.reject = dict(result='拒绝',reason='误引授课背景')

    def judge(self,**items):
        return dict(token=fingerprint([self.p,self.a,self.b]),author='C',items=items)

    def resolve(self,j,order=None):
        return classify(self.p,self.a,self.b,self.labels,order,j)

    def test_levels(self):
        for a,b,final in [('高','中','高'),('中','低','中')]:
            self.x['level']=a
            self.b['items'][0]['level']=b
            j=self.judge(教育学=dict(self.pass_x,level=final),数学=self.reject)
            self.assertEqual(self.resolve(j)[0][0]['level'],final)

    def test_sources_and_contribution(self):
        self.p['evidence'].append(dict(self.p['evidence'][0],source_url='https://example.org/profile'))
        self.b['items'][0]['source']=1
        j=self.judge(教育学=self.pass_x,数学=self.reject)
        self.assertFalse(self.resolve(j)[1])
        self.p['evidence'][1]['text']='Someone else'
        self.assertFalse(self.resolve(self.judge(**j['items']))[0])
        self.pass_x['valid']=['decision']
        self.assertEqual(len(self.resolve(self.judge(**j['items']))[0]),1)
        self.x['focus']='工具'
        self.assertFalse(self.resolve(self.judge(**j['items']))[0])

    def test_single_side_and_joint_error(self):
        for side in ('decision','review'):
            self.pass_y['valid']=[side]
            j=self.judge(数学=self.pass_y)
            items,issues=self.resolve(j)
            self.assertIn('须裁决排序',issues[0])
            order=dict(author='C',labels=['教育学','数学'],reason='反馈为当前主线',
                       token=fingerprint([self.a,self.b,j]))
            self.assertEqual(len(self.resolve(j,order)[0]),2)
            with self.assertRaises(ValueError):
                self.resolve(j,dict(order,labels=['数学']))
            self.assertEqual(len(self.resolve(self.judge(数学=self.reject))[0]),1)
            self.a,self.b=self.b,self.a
        self.assertFalse(self.resolve(self.judge(教育学=self.reject,数学=self.reject))[0])

    def test_discovery(self):
        self.a['items'].pop()
        discovery=dict(author='D',item=self.y)
        d=dict(self.pass_y,valid=['discovery'],discovery=discovery,discovery_token=fingerprint(discovery))
        j=self.judge(数学=d)
        self.assertEqual(len(self.resolve(j)[0]),2)
        discovery['item']['reason']='改变原证据'
        with self.assertRaises(ValueError):
            self.resolve(j)
        discovery['author']='C'
        d['discovery_token']=fingerprint(discovery)
        with self.assertRaises(ValueError):
            self.resolve(j)

    def test_stale(self):
        j=self.judge(数学=self.reject)
        for record,field in [(self.x,'reason'),(self.b,'author'),(self.p,'name'),(self.p['evidence'][0],'text')]:
            old=record[field]
            record[field]+=' changed'
            with self.assertRaises(ValueError):
                self.resolve(j)
            record[field]=old
        with self.assertRaises(ValueError):
            self.resolve(dict(j,token='old'))
        vocab=self.root/'other.csv'
        vocab.write_bytes(VOCAB.read_bytes()+b'\n')
        self.assertNotEqual(packets(self.root,self.roster,vocab)['0']['token'],self.p['token'])
        for removed in ('药理学','自然科学'):
            with self.assertRaises(ValueError):
                self.resolve(self.judge(**{removed:self.pass_y}))

    def test_pending_does_not_clear_accepted_evidence(self):
        j=self.judge(数学=dict(result='补证',reason='应用方法未证理论创新'))
        items,issues=self.resolve(j)
        self.assertEqual([v['label'] for v in items],['教育学'])
        self.assertIn('补证',issues[0])
        with self.assertRaisesRegex(ValueError,'未决'):
            self.resolve(j,dict(labels=['教育学']))
        with self.assertRaises(ValueError):
            self.resolve(dict(j,author=self.a['author']))

    def test_gate_and_verify_exit_code(self):
        stage=self.root/'draft'
        deliver(self.root,stage)
        for args in [('deliver.py',self.root,stage,'--verify'),
                     ('work/scholar_audit.py',next(stage.glob('*.csv')),'--snapshot',stage,'--gate')]:
            result=subprocess.run([sys.executable,'-X','utf8',*args],capture_output=True)
            self.assertEqual(result.returncode,3,result.stderr)

    def test_new_vocab_requires_research(self):
        for tag,context in [('健康科学','I coordinate wellness appointments'),
                            ('临床医学','I provide clinical services'),
                            ('网络安全','I use secure email'),
                            ('交通工程','I teach transport policy')]:
            self.x.update(label=tag,focus='背景',quote=context)
            self.p['evidence'][0]['text']=context
            self.b['items']=[self.x]
            self.assertFalse(self.resolve(self.judge(**{tag:self.pass_x}))[0])

    def test_missing_duration(self):
        call=dict(id='a',stage='review',input=2,output=3,seconds=None,source='fixture')
        stats=summarize(dict(complete=True,calls=[call,call]))
        self.assertEqual(stats['total_tokens'],5)
        self.assertIsNone(stats['stages']['review']['seconds'])

    def test_incremental_export(self):
        stage=self.root/'pending'
        self.assertEqual(deliver(self.root,stage)['快照检查']['逐项未决人数'],1)
        self.assertEqual(verify(self.root,stage)['unresolved'],1)
        j=self.judge(数学=self.pass_y)
        order=dict(author='C',labels=['数学','教育学'],reason='近期核心成果转向数论',
                   token=fingerprint([self.a,self.b,j]))
        write(self.root/'adjudication.json',{'0':j})
        write(self.root/'order.json',{'0':order})
        self.roster['changes']={'0':['独立裁决','https://example.org','2026-12-16']}
        (self.root/'roster.json').write_text(json.dumps(self.roster),encoding='utf8')
        out=self.root/'resolved'
        deliver(self.root,out,previous=stage)
        self.assertEqual(verify(self.root,out)['unresolved'],0)
        cards=load(out/'cards.json')
        self.assertEqual(cards['0']['row'][12],'数学；教育学')
        approved={'0':fingerprint(cards['0'])}
        self.assertEqual(reuse({'0':self.p},cards,approved,self.labels)['0']['adjudication'],j)
        cards['0']['adjudication']['items']['数学']['level']='低'
        self.assertFalse(reuse({'0':self.p},cards,approved,self.labels))
