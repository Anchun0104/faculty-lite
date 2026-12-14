import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from collect import extract, run
from review import sentence_context
from supplement import next_sources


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
        status,ready=next_sources({'stable-id':person},index)
        self.assertEqual(status['stable-id']['status'],'尚未完成')
        self.assertEqual(list(ready),[b])
