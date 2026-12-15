import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from collect import extract, run, pause_until
from deliver import deliver, verify
from review import packets, write, load, classify, compact, fingerprint


def fixture(folder):
    html = folder/'sample.html'
    html.write_text('''<nav>other</nav><table>
    <tr><th>Name</th></tr>
    <tr><td><a href="?id=1">Test One</a></td><td>Professor</td>
    <td>I study classroom<br>feedback and number theory.<a href="mailto:a@example.org">Email</a></td></tr>
    <tr><td>Test Two</td><td>Lecturer</td><td>Research in language</td></tr></table>
    <footer><a href="mailto:other@example.org">Other</a></footer>''',encoding='utf8')
    args=SimpleNamespace(out=folder,html=html,encoding='utf8',match=re.compile(''),template=None,detail=False,offline=False)
    url='https://example.org/staff'
    run(args,[url])
    meta=json.loads((folder/'index.jsonl').read_text(encoding='utf8'))
    roster=dict(school='Example University',standard='demo1',scope='合成测试',failures='无',
                coverage=[['School',url,'测试',2,'无','无']],people=[])
    for i,name in enumerate(['Test One','Test Two']):
        roster['people'].append(dict(key=str(i),name=name,identity='测试身份复核',type='教师',unit='School',
            sources=[dict(file=meta['file'],block=i,match='本行姓名和任职')],first='2026-12-14',checked='2026-12-14',
            email='' if i else 'a@example.org',email_status='尚未核查',channels=url,next='补查',
            gaps={'邮箱':'尚未核查','学科方向':'未决'}))
    batch=packets(folder,roster)
    item=dict(focus='本人研究',object='课堂反馈',contribution='分析反馈效果',label='教育学',level='高',kind='本人研究陈述',source=0,role='本人',time='未注明',
              topic='研究课堂反馈',reason='课堂反馈属于教育研究',quote='I study classroom feedback',
              limit='未注明时间',result='通过')
    first={k:dict(token=p['token'],author='fixture A',items=[]) for k,p in batch.items()}
    first['0']['items']=[item,dict(item,object='数论',contribution='研究数论',label='数学',topic='研究数论',reason='数论',quote='number theory')]
    second={k:dict(v,author='fixture B') for k,v in first.items()}
    second['0']['items']=[item]
    for file,obj in [('roster',roster),('decision',first),('review',second)]:
        write(folder/(file+'.json'),obj)
    return args,roster,batch,first,second


class Lite(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.args,self.roster,self.batch,self.first,self.second=fixture(self.root)

    def test_school_only_affiliation(self):
        self.roster['people'][0].update(unit=self.roster['school'],department='Education')
        batch=packets(self.root,self.roster)
        for obj in (self.first,self.second):
            obj['0']['token']=batch['0']['token']
        for name,obj in [('roster',self.roster),('decision',self.first),('review',self.second)]:
            (self.root/(name+'.json')).write_text(json.dumps(obj),encoding='utf8')
        out=self.root/'delivery'
        deliver(self.root,out)
        cards=load(out/'cards.json')
        self.assertEqual(cards['0']['row'][3:6],[self.roster['school'],'','Education'])
        self.assertEqual(cards['1']['row'][4],'School')

    def test_export(self):
        out=self.root/'delivery'
        report=deliver(self.root,out)
        self.assertEqual(report['标签项'],1)
        self.assertEqual(verify(self.root,out)['labels'],1)
        revision=self.root/'revision'
        deliver(self.root,revision,previous=out)
        self.assertEqual(verify(self.root,revision)['rows'],2)
        with next(out.glob('*.csv')).open('a') as f:
            f.write('x')
        with self.assertRaises(ValueError):
            verify(self.root,out)
        self.assertEqual(load(out/'cards.json')['0']['row'][12],'教育学')
        with self.assertRaises(ValueError):
            deliver(self.root,out)
        self.roster['people'].reverse()
        self.assertEqual(self.batch,packets(self.root,self.roster))

    def test_order_gate_and_ruling(self):
        first,peer=self.first['0'],self.second['0']
        for v in first['items']:
            v['context']=v['contribution']
        peer['items']=first['items'][::-1]
        for file,records in [('decision',self.first),('review',self.second)]:
            (self.root/(file+'.json')).write_text(json.dumps(records),encoding='utf8')
        stage=self.root/'stage'
        self.assertEqual(deliver(self.root,stage)['快照检查']['排序待裁决人数'],1)
        card=load(stage/'cards.json')['0']
        self.assertEqual(card['row'][12],'')
        self.assertCountEqual(card['unranked'],['教育学','数学'])
        with self.assertRaisesRegex(ValueError,'禁止发布'):
            verify(self.root,stage)
        ruling=dict(token=fingerprint([first,peer]),author='fixture C',
                    reason='独立比较两项研究的持续性',labels=['数学','教育学'])
        for bad in [dict(ruling,author=first['author']),dict(ruling,labels=['数学']),dict(ruling,token='old')]:
            with self.assertRaises(ValueError):
                classify(self.batch['0'],first,peer,{'教育学','数学'},bad)
        write(self.root/'order.json',{'0':ruling})
        out=self.root/'resolved'
        deliver(self.root,out)
        self.assertEqual(verify(self.root,out)['labels'],2)
        self.assertEqual(load(out/'cards.json')['0']['row'][12],'数学；教育学')

    def test_conflict(self):
        person=self.roster['people'][1]
        person['sources'][0]['block']=0
        with self.assertRaises(ValueError):
            packets(self.root,self.roster)
        person['sources'][0]['block']=1
        person['email']='a@example.org'
        with self.assertRaises(ValueError):
            packets(self.root,self.roster)

    def test_cache(self):
        self.args.html=None
        self.args.offline=True
        self.assertEqual(run(self.args,['https://example.org/staff']),0)
        next((p for p in self.root.glob('*.html') if p.stem!='sample')).write_bytes(b'bad')
        with self.assertRaises(ValueError):
            packets(self.root,self.roster)

    def test_review(self):
        a,b=self.first['0'],self.second['0']
        def check():
            return classify(self.batch['0'],a,b,{'教育学','数学'})[0]
        item=a['items'][0]
        for kind in ['学历','团队介绍','仅岗位','授课','工具']:
            item['kind']=kind
            self.assertFalse(check())
        item.update(kind='本人研究陈述',level='低',limit='无')
        self.assertFalse(check())
        item['limit']='持续性未证实'
        self.assertEqual(len(check()),1)
        item['quote']='Research in language'
        self.assertFalse(check())
        b['author']=a['author']
        with self.assertRaises(ValueError):
            check()

    def test_reuse(self):
        old=self.batch['0']['token']
        self.roster['people'][0]['identity']='另一个档案'
        self.assertNotEqual(old,packets(self.root,self.roster)['0']['token'])
        self.assertEqual(self.batch['1']['token'],packets(self.root,self.roster)['1']['token'])

    def test_passages(self):
        source=self.roster['people'][0]['sources'][0]
        source['passages']=['number theory','classroom']
        p=packets(self.root,self.roster)['0']
        self.assertNotEqual(p['token'],self.batch['0']['token'])
        self.assertEqual(compact(p)['texts'],['Test One Professor I study classroom feedback and number theory.'])
        source['passages']=['not present']
        with self.assertRaises(ValueError):
            packets(self.root,self.roster)

    def test_multiple_sources(self):
        person=self.roster['people'][0]
        self.args.html.write_text('<article><h1>Test One</h1><p>Research in physics</p></article>')
        self.args.template=['article','h1','aside']
        run(self.args,['https://example.org/?id=1'])
        meta=json.loads((self.root/'index.jsonl').read_text(encoding='utf8').splitlines()[-1])
        person['sources'].append(dict(file=meta['file'],block=0,match='原链接与姓名一致'))
        person['home']='https://example.org/?id=1'
        self.assertEqual(len(packets(self.root,self.roster)['0']['evidence']),2)

    def test_limit(self):
        self.args.html=None
        urls=['https://example.org/a','https://example.org/b','https://example.net/c']
        with patch('collect.build_opener') as mock,patch('collect.time.sleep'):
            mock.return_value.open.side_effect=HTTPError(urls[0],429,'limit',{'Retry-After':'120'},None)
            run(self.args,urls)
            self.assertEqual(mock.return_value.open.call_count,2)
            run(self.args,urls)
            self.assertEqual(mock.return_value.open.call_count,2)
        self.assertEqual(pause_until('120',10),130)
        self.assertEqual(pause_until('Thu, 01 Jan 1970 00:03:00 GMT',10),180)

    def test_empty_name(self):
        self.args.html.write_text('<div class="card-body">Unknown</div>')
        self.assertEqual(run(self.args,['https://example.org/empty']),1)
        self.args.html.write_text('<div class="card-body"><div class="fn">One</div><div class="title">Prof</div></div>')
        self.assertEqual(run(self.args,['https://example.org/fn']),0)

    def test_boundary(self):
        p=self.batch['0']['evidence'][0]
        self.assertEqual(p['mailto'],['a@example.org'])
        self.assertEqual(p['url'],'https://example.org/staff?id=1')
        html='<article><h2>A</h2><h2>B</h2><p>Professor</p></article>'
        self.assertEqual(extract(html,'',re.compile(''),['article','h2','p'])['people'][0]['state'],'边界待核')


if __name__=='__main__':
    unittest.main()
