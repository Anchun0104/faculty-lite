import json
import re
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from collect import RequestHistory, extract, run
from review import sentence_context
from supplement import fetch_rounds, next_sources, plan_from_roster


class Extraction(unittest.TestCase):
    def test_nested_blocks_stay_separate_and_need_template_review(self):
        html = '''<nav><a href="/menu">Home</a><a rel="next" href="?p=2">Next</a></nav>
        <ul><li class="person"><h3><a href="?id=1">Alex Doe</a></h3>
        <div class="position">Professor</div><div class="position">Lab Director</div>
        <ul><li>First Unit</li><li>Second Unit</li></ul>
        <li class="person"><h3><a href="?id=2">Alex Doe</a></h3>
        <div class="position">Lecturer</div><footer>Other profile</footer></ul>'''
        default = extract(html,'https://example.org/people',re.compile(''))
        self.assertEqual(default['pagination'],['https://example.org/people?p=2'])
        self.assertTrue(default['suggested_templates'])
        self.assertTrue(all(p['state']=='边界待核' for p in default['people']))
        people = extract(html,'https://example.org/people',re.compile(''),
                         ['li.person','h3','.position'])['people']
        self.assertEqual([p['url'].split('=')[-1] for p in people],['1','2'])
        self.assertEqual([p['title'] for p in people],['Professor / Lab Director','Lecturer'])
        self.assertNotIn('Lecturer',people[0]['text'])
        self.assertNotIn('Other profile',people[1]['text'])

    def test_complete_paragraphs_keep_limits_and_exclude_course_and_team(self):
        html = '''<main><h1>Alex Doe</h1><section id="bio">
        <h2>Research</h2><p>Dr. Doe studies U.S. migration.<br>
        She does <em>not</em> study tourism.</p><h3>Projects</h3>
        <ul><li>Her project measures labor flows.</li></ul>
        <h2>Teaching</h2><p>Tourism for first-year students.</p>
        <h3>Projects</h3><p>Student projects about tourism.</p>
        <aside><p>Other researchers study physics.</p></aside></section></main>'''
        p, = extract(html,'https://example.org/p',re.compile(''),detail=True,body_selector='#bio')['people']
        self.assertEqual(p['passages'],['Dr. Doe studies U.S. migration. She does not study tourism.',
                                        'Her project measures labor flows.'])
        self.assertNotIn('Student projects',p['text'])
        self.assertNotIn('Other researchers',p['text'])
        text = 'Biography. Dr. Doe studies U.S. migration. She also studies labor.'
        self.assertEqual(list(sentence_context(text,'migration')),['Dr. Doe studies U.S. migration.'])

    def test_public_structured_data_does_not_extract_article_authors(self):
        raw = json.dumps({'@graph':[{'@type':'Person','name':'Alex Doe','url':'/alex',
            'description':'Alex studies migration.'},
            {'@type':'Article','author':{'@type':'Person','name':'Other'}}]})
        p, = extract(raw,'https://example.org/d',re.compile(''),source_format='json')['people']
        self.assertEqual(p['name'],'Alex Doe')
        self.assertEqual(p['passages'],['Alex studies migration.'])

    def test_challenge_page_has_no_person_candidate(self):
        result=extract('<title>Verify you are human</title><main><h1>Challenge</h1></main>',
                       'https://example.org/d',re.compile(''),detail=True)
        self.assertEqual(result['people'],[])
        self.assertTrue(result['restriction'])

    def test_navigation_and_rich_text_beside_reviewed_cards(self):
        html = '''<ul><li><a href="/apply">Apply</a></li><li><a href="/give">Give</a></li></ul>
        <main><ol class="breadcrumbs"><li><a href="/faculty/index">Faculty</a></li>
        <li><a href="/faculty/department">Department</a></li></ol>
        <article class="person-card"><h3 class="person-name"><a href="/people/one">A. One</a></h3>
        <p class="position">Professor</p></article>
        <div><h3>Faculty Emeriti</h3><strong><a href="/people/two">B. Two</a><br></strong>
        Senior Lecturer Emeritus<br><p><a href="mailto:c@example.org"><strong>C. Three</strong></a></p>
        <h3>Admissions</h3><p><a href="mailto:info@example.org"><strong>Ask us</strong></a></p></div></main>'''
        for template in (None,['article.person-card','.person-name','.position']):
            with self.subTest(template=template):
                a,b,c=extract(html,'https://example.org/d',re.compile(''),template)['people']
                self.assertEqual([p['name'] for p in (a,b,c)],['A. One','B. Two','C. Three'])
                self.assertEqual(b['title'],'Senior Lecturer Emeritus')
                self.assertEqual(c['url'],'')
                self.assertEqual(c['mailto'],['c@example.org'])
                self.assertEqual([p['state'] for p in (b,c)],['边界待核']*2)

    def test_table_headers_and_unwrapped_profile_sections(self):
        html = '''<table><tr><th>Office</th><th>Name</th><th>Role</th><th>Position</th></tr>
        <tr><td>A1<td>Alex Doe<td>Professor<td>Director</table>'''
        p, = extract(html,'https://example.org/d',re.compile(''))['people']
        self.assertEqual((p['name'],p['title']),('Alex Doe','Professor / Director'))
        page = '''<article><h2 class="name">A. Doe</h2><p class="role">Professor</p>
        <h3>Research</h3><p>Studies migration.</p><h2 class="name">B. Doe</h2>
        <p class="role">Lecturer</p><h3>Research</h3><p>Studies algebra.</p>
        <h2>Other office</h2><p>Staff.</p></article>'''
        a,b=extract(page,'https://example.org/d',re.compile(''),['h2.name','h2.name','.role'])['people']
        self.assertEqual(a['passages'],['Studies migration.'])
        self.assertEqual(b['passages'],['Studies algebra.'])
        self.assertNotIn('Other office',b['text'])

    def test_raw_cache_survives_parse_failure_and_aliases_do_not_repeat(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            source=folder/'local.html'
            source.write_bytes(b'<main><h1>Alex Doe</h1><p>Research.</p></main>')
            args=SimpleNamespace(out=folder,html=source,encoding='no-such-encoding',match=re.compile(''),
                                 template=None,detail=True,offline=True)
            url='https://example.org/detail'
            with patch('collect.print'):
                self.assertEqual(run(args,[url,url+'#bio']),1)
                args.html=None
                args.encoding_override='utf8'
                self.assertEqual(run(args,[url]),1)
            items=[json.loads(x) for x in (folder/'index.jsonl').read_text('utf8').splitlines()]
            self.assertEqual(len(items),2)
            self.assertEqual(items[0]['state'],'解析失败')
            self.assertTrue(items[1]['cached'])
            self.assertIn('file',items[1])
            self.assertFalse(any(x['requested'] for x in items))

    def test_duplicate_page_remains_visible_after_resume(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            source=folder/'local.html'
            source.write_text('<table><tr><td>Alex Doe</td><td>Professor</td></tr></table>',encoding='utf8')
            args=SimpleNamespace(out=folder,html=source,encoding='utf8',match=re.compile(''),
                                 template=None,detail=False,offline=True)
            first='https://example.org/dir?page=1'
            second='https://example.org/dir?page=2'
            with patch('collect.print'):
                self.assertEqual(run(args,[first]),0)
                self.assertEqual(run(args,[second]),1)
            result=json.loads((folder/'index.jsonl').read_text('utf8').splitlines()[-1])
            self.assertEqual((result['state'],result['previous']),('疑似重复分页',first))

    def test_supplement_stops_only_after_recorded_matching_assessment(self):
        a,b='https://example.org/a','https://example.org/b'
        person = {'reason':'空白','sources':[
            dict(tier=1,url=a,channel='已有',match='已核对本人'),
            dict(tier=3,url=b,channel='院系',match='已核对本人')]}
        index={a:dict(file='aaa',people=1,state='已提取')}
        _, ready=next_sources({'stable-id':person},index)
        self.assertEqual(ready,{})
        result=dict(result='不足',by='测试',reason='测试',file='aaa',block=0)
        person['sources'][0]['assessment']=result
        _, ready=next_sources({'stable-id':person},index)
        self.assertEqual(list(ready),[b])
        result['result']='充分'
        status,ready=next_sources({'stable-id':person},index)
        self.assertEqual(status['stable-id']['status'],'候选证据充分')
        self.assertEqual(ready,{})
        person['reason']='冲突'
        person['sources'][1]['assessment']=dict(result='不可用',reason='受限',by='测试',resolved_conflict=True)
        status,ready=next_sources({'stable-id':person},index)
        self.assertEqual(status['stable-id']['unresolved'],['存在冲突'])
        self.assertEqual(ready,{})
        del person['sources'][1]['assessment']
        status,ready=next_sources({'stable-id':person},index)
        self.assertEqual(status['stable-id']['status'],'尚未完成')
        self.assertEqual(list(ready),[b])

    def test_supplement_moves_past_terminal_access_states(self):
        a,b='https://example.org/a','https://example.net/b'
        plan={'stable-id':{'reason':'空白','sources':[
            dict(tier=2,url=a,channel='档案',match='已核对本人'),
            dict(tier=3,url=b,channel='院系',match='已核对本人')]}}
        for meta in (dict(status=403,state='访问受限'),
                     dict(state='未请求',reason='已达三次请求上限'),
                     dict(status=404,state='请求失败'),
                     dict(state='未请求',reason='已有404，明确指定后可重试'),
                     dict(status=301,state='重定向待核',redirect='https://example.org/c')):
            with self.subTest(meta=meta):
                rows, ready=next_sources(plan,{a:meta})
                self.assertEqual(list(ready),[b])
                self.assertEqual(rows['stable-id']['status'],'尚未完成')
                self.assertEqual(rows['stable-id']['sources'][0]['http_status'],meta.get('status'))

    def test_fetch_round_switches_host_and_never_reschedules_blocked_url(self):
        blocked='https://example.org/a'
        fallback='https://example.net/b'
        plan={'id':dict(reason='身份待核',sources=[
            dict(tier=2,url=blocked,channel='门户',match='待核线索'),
            dict(tier=3,url='https://example.org/c',channel='同站',match='待核线索'),
            dict(tier=4,url=fallback,channel='科研',match='待核线索')])}
        headers=Message()
        headers['Content-Type']='text/html; charset=utf-8'
        response=BytesIO(b'<main><h1>A. One</h1><h2>Research</h2><p>I study algebra.</p></main>')
        response.status,response.url,response.headers=200,fallback,headers
        with TemporaryDirectory() as tmp, patch('collect.build_opener') as opener, patch('collect.print'), patch('collect.time.sleep'):
            opener.return_value.open.side_effect=[HTTPError(blocked,403,'forbidden',headers,None),response]
            history=RequestHistory()
            rows,pending=fetch_rounds(Path(tmp),plan,history,1)
            fetch_rounds(Path(tmp),plan,RequestHistory(Path(tmp)/'index.jsonl'),1)
            self.assertEqual([call.args[0].full_url for call in opener.return_value.open.call_args_list],[blocked,fallback])
            self.assertEqual([s['progress'] for s in rows['id']['sources']],
                             ['访问受限','访问受限','已获得正文待判定'])
            self.assertEqual(rows['id']['unresolved'],['身份待核'])
            self.assertEqual(pending,{})

    def test_waiting_retry_and_closed_channels_are_distinct(self):
        a,b,c='https://example.org/a','https://example.net/b','https://example.com/c'
        sources=[dict(tier=i,url=url,channel=url,match='已核对本人') for i,url in enumerate((a,b,c),2)]
        plan={'id':dict(reason='空白',sources=sources)}
        history=RequestHistory()
        history.add(dict(url=a,status=429,state='请求失败',until=100,requested=True))
        with patch('collect.time.time',return_value=50):
            self.assertEqual(history.access(a),'暂时等待')
            self.assertEqual(list(next_sources(plan,history)[1]),[b])
        with patch('collect.time.time',return_value=101):
            self.assertEqual(history.access(a),'可重试失败')
            self.assertEqual(list(next_sources(plan,history)[1]),[b])
        self.assertEqual(list(next_sources(plan,history,(b,c))[1]),[a])
        for s in sources:
            history.add(dict(url=s['url'],state='已提取',people=1,file='old'))
            s['assessment']=dict(result='不足',by='核查测试',reason='无合格证据',file='old',block=0)
        self.assertEqual(next_sources(plan,history)[0]['id']['status'],'尚未完成')
        plan['id']['scope_complete']=True
        self.assertEqual(next_sources(plan,history)[0]['id']['status'],'适用渠道已查完')

    def test_roster_discovers_link_without_approving_it(self):
        with TemporaryDirectory() as tmp, patch('collect.print'):
            folder=Path(tmp)
            source=folder/'fixture.html'
            source.write_text('<table><tr><td><a href="/people/a">A. One</a></td><td>Professor</td></tr></table>',
                              encoding='utf8')
            args=SimpleNamespace(out=folder,html=source,encoding='utf8',match=re.compile(''),
                                 template=None,detail=False,offline=True)
            url='https://example.org/directory'
            run(args,[url])
            history=RequestHistory(folder/'index.jsonl')
            roster={'people':[dict(key='id',name='A. One',gaps={'学科方向':'待复核'},
                                   sources=[dict(file=history.entries[url]['file'],block=0,match='名册核对')])]}
            plan,links=plan_from_roster(folder,roster,history)
            self.assertEqual(links,{'id':['https://example.org/people/a']})
            self.assertEqual(plan['id']['reason'],'待复核')
            self.assertEqual(next_sources(plan,history)[1],{})
