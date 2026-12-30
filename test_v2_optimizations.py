import gzip
import json
import re
import subprocess
import sys
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

try:
    from openpyxl import load_workbook
except ImportError:
    load_workbook = None

from collect import (
    RequestHistory,
    decompress_body,
    extract,
    matches,
    run,
    sniff_encoding,
    text_emails,
    unique_emails,
)
from deliver import deliver, verify
from review import (
    classify,
    compact,
    fingerprint,
    load,
    matches_person_name,
    needs_double_review,
    packets,
    reuse,
    strip_affixes,
    write,
)
from work.scholar_audit import VOCAB, audit, read_table


def encode_cfemail(email, key=0x5A):
    return f'{key:02x}' + ''.join(f'{ord(c) ^ key:02x}' for c in email)


class V2OptimizationsTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.labels = {r[0] for r in read_table(VOCAB)[1:]}

    def test_compound_selectors_pruned_ghost_nodes_and_emails(self):
        cf_hex = encode_cfemail('carol@univ.edu')
        html = f'''
        <main>
          <article class="person card active" data-kind="faculty">
            <header><h2 class="person-name"><a href="/p/1">Alice Smith</a></h2></header>
            <span itemprop="jobTitle">Associate Professor</span>
            <div id="bio" class="bio-section primary">
              <h2>Research</h2>
              <div>Studies algebraic topology.<aside>Related side note</aside></div>
              <h2>Contact</h2>
              <p>Email: alice [at] math [dot] univ.edu</p>
              <h2>Colleagues</h2>
              <p>Collaborator: other@univ.edu</p>
            </div>
          </article>
          <article class="person card active" data-kind="faculty">
            <header><h2 class="person-name"><a href="/p/2">Carol Wu</a></h2></header>
            <span itemprop="jobTitle">Professor</span>
            <div id="bio" class="bio-section primary">
              <h2>Biography</h2>
              <p>Researches corporate finance.</p>
              <a class="__cf_email__" data-cfemail="{cf_hex}">[email&#160;protected]</a>
              <a href="mailto:Carol@univ.edu">Carol@univ.edu</a>
            </div>
          </article>
        </main>
        '''
        res = extract(
            html,
            'https://univ.edu/faculty',
            re.compile(''),
            template=['article.person.active[data-kind="faculty"]', 'header > h2.person-name', '[itemprop="jobTitle"]'],
        )
        self.assertEqual(len(res['people']), 2)
        alice, carol = res['people']
        self.assertEqual(alice['state'], '候选')
        self.assertEqual(alice['title'], 'Associate Professor')
        self.assertEqual(alice['mailto'], ['alice@math.univ.edu'])
        self.assertIn('Studies algebraic topology.', alice['passages'])
        self.assertNotIn('Related side note', alice['text'])

        self.assertEqual(carol['state'], '候选')
        self.assertEqual([m.casefold() for m in carol['mailto']], ['carol@univ.edu'])

    def test_jsonld_extracts_emails_and_multiple_job_titles(self):
        raw = json.dumps({
            '@context': 'https://schema.org',
            '@type': 'Person',
            'name': 'Alex Doe',
            'jobTitle': ['Professor of Economics', 'Department Chair'],
            'email': 'mailto:alex.doe@univ.edu',
            'url': '/people/alex',
            'description': 'Researches industrial organization and market design.',
        })
        p, = extract(raw, 'https://univ.edu/dir', re.compile(''), source_format='json')['people']
        self.assertEqual(p['state'], '候选')
        self.assertEqual(p['title'], 'Professor of Economics / Department Chair')
        self.assertEqual(p['mailto'], ['alex.doe@univ.edu'])

    def test_name_cleaning_title_override_and_single_detail_home(self):
        dir_html = self.root / 'dir.html'
        dir_html.write_text('''<table>
            <tr><th>Name</th><th>Role</th></tr>
            <tr><td><a href="/p/barry">Prof. REYNOLDS, Barry Lee, PhD</a></td><td>Academic Staff</td></tr>
            <tr><td><a href="/p/zhou">ZHOU Bingpu</a></td><td>Faculty</td></tr>
        </table>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=dir_html, encoding='utf8', match=re.compile(''),
                            template=None, detail=False, offline=True), ['https://univ.edu/staff'])

        barry_html = self.root / 'barry.html'
        barry_html.write_text('''<main><h1>Prof. Barry Lee Reynolds, PhD</h1>
            <p class="job-title">Associate Professor</p>
            <h2>Research</h2><p>He investigates second language acquisition. Contact: barry [at] univ.edu</p>
        </main>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=barry_html, encoding='utf8', match=re.compile(''),
                            template=None, detail=True, offline=True), ['https://univ.edu/p/barry'])

        solo_html = self.root / 'solo.html'
        solo_html.write_text('''<main><h1>Dr. Maria Garcia</h1>
            <p class="job-title">Assistant Professor / Lab Director</p>
            <h2>Research</h2><p>She develops asset pricing models. Email: maria.garcia@univ.edu</p>
        </main>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=solo_html, encoding='utf8', match=re.compile(''),
                            template=None, detail=True, offline=True), ['https://univ.edu/p/maria'])

        entries = [json.loads(line) for line in (self.root / 'index.jsonl').read_text(encoding='utf8').splitlines()]
        dir_file, barry_file, solo_file = [e['file'] for e in entries]

        roster = dict(
            school='Test University',
            standard='v2-opt',
            scope='测试院系',
            failures='无',
            coverage=[['School', 'https://univ.edu/staff', '已核', 3, '无', '无']],
            people=[
                dict(
                    key='barry',
                    name='Barry Lee Reynolds',
                    identity='目录与个人页互证',
                    type='教师',
                    unit='Education',
                    sources=[
                        dict(file=dir_file, block=0, match='目录页条目'),
                        dict(file=barry_file, block=0, match='官方详情页'),
                    ],
                    home='https://univ.edu/p/barry',
                    email='BARRY@univ.edu',
                    email_status='官方明确公开',
                    first='2026-12-20',
                    checked='2026-12-20',
                    channels='https://univ.edu/p/barry',
                    next='无',
                    gaps={},
                ),
                dict(
                    key='zhou',
                    name='Bingpu ZHOU',
                    raw_name='ZHOU Bingpu',
                    identity='官方页面确认姓在前',
                    type='教师',
                    unit='Physics',
                    title='',
                    sources=[dict(file=dir_file, block=1, match='目录页条目')],
                    email='',
                    email_status='已读页面未公开',
                    first='2026-12-20',
                    checked='2026-12-20',
                    channels='https://univ.edu/staff',
                    next='补查个人页',
                    gaps={'邮箱': '已读页面未公开', '职称': '目录仅列泛称', '学科方向': '待补查'},
                ),
                dict(
                    key='maria',
                    name='Maria Garcia',
                    identity='单一详情页直接建册',
                    type='教师',
                    unit='Finance',
                    title='Assistant Professor',
                    sources=[dict(file=solo_file, block=0, match='官方个人主页')],
                    home='https://univ.edu/p/maria',
                    email='maria.garcia@univ.edu',
                    email_status='官方明确公开',
                    first='2026-12-20',
                    checked='2026-12-20',
                    channels='https://univ.edu/p/maria',
                    next='无',
                    gaps={},
                ),
            ],
        )

        batch = packets(self.root, roster)
        self.assertEqual(set(batch), {'barry', 'zhou', 'maria'})

        barry_compact = compact(batch['barry'])
        maria_compact = compact(batch['maria'])
        barry_span = next(i for i, (_, s) in enumerate(barry_compact['spans']) if 'second language' in s)
        maria_span = next(i for i, (_, s) in enumerate(maria_compact['spans']) if 'asset pricing' in s)

        decisions = {
            'barry': dict(
                token=batch['barry']['token'],
                author='pass-1',
                items=[dict(label='语言学', level='高', span=barry_span, focus='本人研究',
                            kind='本人研究陈述', topic='二语习得研究', reason='直接研究二语习得')],
            ),
            'zhou': dict(token=batch['zhou']['token'], author='pass-1', items=[]),
            'maria': dict(
                token=batch['maria']['token'],
                author='pass-1',
                items=[dict(label='金融学', level='高', span=maria_span, focus='本人研究',
                            kind='本人研究陈述', topic='资产定价模型', reason='研究资产定价模型')],
            ),
        }
        reviews = {
            'zhou': dict(token=batch['zhou']['token'], author='pass-2', items=[]),
        }

        write(self.root / 'roster.json', roster)
        write(self.root / 'decision.json', decisions)
        write(self.root / 'review.json', reviews)

        out = self.root / 'stage1'
        report = deliver(self.root, out)
        self.assertEqual(report['快照检查']['逐标签复核']['绿通单判审计项'], 2)
        self.assertEqual(report['快照检查']['逐标签复核']['双盲复核项'], 0)

        cards = load(out / 'cards.json')
        self.assertEqual(cards['barry']['row'][0], 'Barry Lee Reynolds')
        self.assertEqual(cards['barry']['row'][1], 'Associate Professor')
        self.assertEqual(cards['barry']['row'][12], '语言学')
        self.assertEqual(cards['maria']['row'][1], 'Assistant Professor')
        self.assertEqual(cards['maria']['row'][10], 'https://univ.edu/p/maria')
        self.assertEqual(cards['maria']['row'][12], '金融学')

        xlsx = next(out.glob('*.xlsx'))
        wb = load_workbook(xlsx, data_only=False)
        try:
            formula = wb['汇总']['B5'].value
            self.assertIn('SUMPRODUCT', formula)
            self.assertIn('FIND("｜高｜"', formula)
            self.assertIn('IF(B2=0,0,', formula)
        finally:
            wb.close()

        roster['people'][2]['title'] = 'Nobel Laureate'
        (self.root / 'roster.json').write_text(json.dumps(roster), encoding='utf8')
        with self.assertRaisesRegex(ValueError, '无依据'):
            deliver(self.root, self.root / 'bad_title')

    def test_tiered_review_blocks_high_risk_and_exports_needs_review_packet(self):
        html = self.root / 'people.html'
        html.write_text('''<table>
            <tr><th>Name</th><th>Title</th><th>Bio</th></tr>
            <tr><td>Alice Safe</td><td>Lecturer</td><td>She investigates algebraic geometry.</td></tr>
            <tr><td>Bob Risk</td><td>Lecturer</td><td>He studies mathematics education in schools.</td></tr>
            <tr><td>Carol Multi</td><td>Lecturer</td><td>She studies corporate finance and macroeconomics.</td></tr>
            <tr><td>Dan Mid</td><td>Lecturer</td><td>His funded project analyzes supply chains.</td></tr>
        </table>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=html, encoding='utf8', match=re.compile(''),
                            template=None, detail=False, offline=True), ['https://univ.edu/list'])
        meta = json.loads((self.root / 'index.jsonl').read_text(encoding='utf8'))
        roster = dict(
            school='Tiered University',
            standard='v2-tiered',
            scope='测试',
            failures='无',
            coverage=[['Dept', 'https://univ.edu/list', '已核', 4, '无', '无']],
            people=[
                dict(key=str(i), name=name, identity='已核', type='教师', unit='Dept',
                     sources=[dict(file=meta['file'], block=i, match='本行')],
                     email='', email_status='尚未核查', first='2026-12-20', checked='2026-12-20',
                     channels='https://univ.edu/list', next='补查',
                     gaps={'邮箱': '尚未核查', '学科方向': '待独立复核'})
                for i, name in enumerate(['Alice Safe', 'Bob Risk', 'Carol Multi', 'Dan Mid'])
            ],
        )
        batch = packets(self.root, roster)
        decisions = {
            '0': dict(token=batch['0']['token'], author='A', items=[
                dict(label='数学', level='高', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='代数几何', reason='研究代数几何'),
            ]),
            '1': dict(token=batch['1']['token'], author='A', items=[
                dict(label='数学', level='高', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='数学教育', reason='研究数学教育', context='假设误填'),
            ]),
            '2': dict(token=batch['2']['token'], author='A', items=[
                dict(label='金融学', level='高', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='公司金融', reason='研究公司金融', context='独立主线1'),
                dict(label='经济学', level='高', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='宏观经济', reason='研究宏观经济', context='独立主线2'),
            ]),
            '3': dict(token=batch['3']['token'], author='A', items=[
                dict(label='管理学', level='中', span=0, focus='本人研究', kind='本人项目',
                     details='主持当前项目', topic='供应链分析', reason='主持供应链研究项目'),
            ]),
        }
        self.assertFalse(needs_double_review(batch['0'], decisions['0'], self.labels))
        self.assertTrue(needs_double_review(batch['1'], decisions['1'], self.labels))
        self.assertTrue(needs_double_review(batch['2'], decisions['2'], self.labels))
        self.assertTrue(needs_double_review(batch['3'], decisions['3'], self.labels))

        write(self.root / 'roster.json', roster)
        write(self.root / 'decision.json', decisions)
        proc = subprocess.run(
            [sys.executable, 'review.py', str(self.root), '--compact', '--needs-review'],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(proc.stdout.strip(), '3')
        blind_review = load(self.root / 'blind_review.json')
        self.assertEqual(set(blind_review), {'1', '2', '3'})

        stage = self.root / 'partial_stage'
        report = deliver(self.root, stage)
        self.assertEqual(report['非空方向行'], 1)
        self.assertEqual(verify(self.root, stage)['unresolved'], 3)

    def test_measure_cli_supports_custom_vocab_column_position(self):
        vocab = self.root / 'custom_vocab.csv'
        vocab.write_text('编号,专业方向\n1,自定义学科甲\n2,自定义学科乙\n', encoding='utf-8-sig')
        preds = self.root / 'preds.json'
        refs = self.root / 'refs.json'
        preds.write_text(json.dumps({'p1': dict(token='t1', labels=['自定义学科甲'], risks=[])}), encoding='utf8')
        refs.write_text(json.dumps({'p1': dict(token='t1', status='已裁决', record='r1',
                                               labels=['自定义学科甲'], valid=['自定义学科甲'])}), encoding='utf8')
        proc = subprocess.run(
            [sys.executable, 'measure.py', str(preds), '--reference', str(refs), '--vocab', str(vocab)],
            capture_output=True, text=True, check=True,
        )
        stats = json.loads(proc.stdout)
        self.assertEqual(stats['precision'], 1.0)
        self.assertEqual(stats['recall'], 1.0)

    def test_name_affixes_preserve_surnames_generations_and_strict_raw_name(self):
        self.assertEqual(strip_affixes('Li Ma'), 'Li Ma')
        self.assertEqual(strip_affixes('LI MA'), 'LI MA')
        self.assertEqual(strip_affixes('Wei Ba'), 'Wei Ba')
        self.assertEqual(strip_affixes('John Smith Jr.'), 'John Smith Jr.')
        self.assertEqual(strip_affixes('John Smith Sr.'), 'John Smith Sr.')
        self.assertEqual(strip_affixes('Dr. Jane Doe, M.A., Ph.D.'), 'Jane Doe')
        self.assertEqual(strip_affixes('Dr. Jane Doe, MA'), 'Jane Doe')
        self.assertEqual(strip_affixes('LI, MA'), 'LI, MA')

        self.assertFalse(matches_person_name({'name': 'Li Ma'}, {}, 'Li Ba'))
        self.assertFalse(matches_person_name({'name': 'John Smith Jr.'}, {}, 'John Smith Sr.'))
        self.assertFalse(matches_person_name({'name': 'John Smith', 'raw_name': 'John Doe'}, {}, 'John Doe'))
        self.assertTrue(matches_person_name({'name': 'Bingpu ZHOU', 'raw_name': 'ZHOU Bingpu'}, {}, 'ZHOU Bingpu'))
        self.assertTrue(matches_person_name({'name': 'John Smith', 'raw_name': 'J. Smith'}, {}, 'J. Smith'))
        self.assertTrue(matches_person_name({'name': 'José García', 'raw_name': 'Jose Garcia'}, {}, 'Jose Garcia'))

    def test_email_filtering_explicit_priority_and_quoted_attribute_selectors(self):
        self.assertEqual(text_emails('logo@2x.png icon@3x.svg valid@univ.edu'), ['valid@univ.edu'])
        self.assertEqual(unique_emails(['@prof_smith', 'logo@2x.png', 'mailto:Alice@Univ.edu']), ['Alice@Univ.edu'])

        html = '''
        <main>
          <article class="profile" aria-label="Faculty, Bio" data-role="core faculty">
            <h2>Alice Lin</h2>
            <p class="pos">Professor</p>
            <p><a href="mailto:alice@univ.edu">Email</a></p>
            <p>For scheduling contact secretary@univ.edu. Asset: avatar@2x.png.</p>
          </article>
        </main>
        '''
        res = extract(
            html,
            'https://univ.edu/people',
            re.compile(''),
            template=['article[aria-label="Faculty, Bio"][data-role="core faculty"]', 'h2', '.pos'],
        )
        self.assertEqual(len(res['people']), 1)
        alice = res['people'][0]
        self.assertEqual(alice['state'], '候选')
        self.assertEqual(alice['mailto'], ['alice@univ.edu'])
        self.assertNotIn('avatar@2x.png', res['mailto'])

    def test_single_directory_not_home_and_greenlight_blocks_implicit_or_tool_claims(self):
        solo_dir = self.root / 'solo_dir.html'
        solo_dir.write_text('''<table>
            <tr><th>Name</th><th>Title</th><th>Bio</th></tr>
            <tr><td>Eva Chen</td><td>Professor</td><td>She uses deep learning tools to analyze archival photos.</td></tr>
        </table>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=solo_dir, encoding='utf8', match=re.compile(''),
                            template=None, detail=False, offline=True), ['https://univ.edu/dir'])
        meta = json.loads((self.root / 'index.jsonl').read_text(encoding='utf8'))
        roster = dict(
            school='Guard University',
            standard='v2-guard',
            scope='测试',
            failures='无',
            coverage=[['Dept', 'https://univ.edu/dir', '已核', 1, '无', '无']],
            people=[dict(
                key='eva', name='Eva Chen', identity='已核', type='教师', unit='Dept',
                sources=[dict(file=meta['file'], block=0, match='本行')],
                home='https://univ.edu/dir', email='', email_status='未公开',
                first='2026-12-20', checked='2026-12-20', channels='https://univ.edu/dir', next='补查',
                gaps={'邮箱': '未公开', '学科方向': '待查'},
            )],
        )
        with self.assertRaisesRegex(ValueError, '缺本人详情页'):
            packets(self.root, roster)

        roster['people'][0]['home'] = ''
        packet = packets(self.root, roster)['eva']

        implicit_record = dict(token=packet['token'], author='A', items=[
            dict(label='历史学', level='高', span=0, topic='档案影像', reason='分析档案影像'),
        ])
        self.assertTrue(needs_double_review(packet, implicit_record, self.labels))
        accepted, pending = classify(packet, implicit_record, None, self.labels)
        self.assertFalse(accepted)
        self.assertTrue(pending)

        tool_record = dict(token=packet['token'], author='A', items=[
            dict(label='计算机科学', level='高', span=0, focus='本人研究', kind='本人研究陈述',
                 topic='深度学习工具', reason='使用深度学习工具'),
        ])
        self.assertTrue(needs_double_review(packet, tool_record, self.labels))

        stale_record = dict(token='wrong-token', author='A', items=[])
        with self.assertRaisesRegex(ValueError, 'eva:'):
            needs_double_review(packet, stale_record, self.labels)

    def test_greenlight_reuse_previous_changes_and_audit_cross_checks(self):
        html = self.root / 'p.html'
        html.write_text('''<main>
            <h1>Dr. Noah Reed</h1>
            <p class="job-title">Professor</p>
            <p><a href="mailto:noah@univ.edu">noah@univ.edu</a></p>
            <h2>Research</h2>
            <p>He investigates quantum optics and cavity electrodynamics.</p>
        </main>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=html, encoding='utf8', match=re.compile(''),
                            template=None, detail=True, offline=True), ['https://univ.edu/p/noah'])
        meta = json.loads((self.root / 'index.jsonl').read_text(encoding='utf8'))
        roster = dict(
            school='Audit University',
            standard='v2-audit',
            scope='测试',
            failures='无',
            coverage=[['Physics', 'https://univ.edu/p/noah', '已核', 1, '无', '无']],
            people=[dict(
                key='noah', name='Noah Reed', identity='已核', type='教师', unit='Physics',
                sources=[dict(file=meta['file'], block=0, match='官方主页')],
                home='https://univ.edu/p/noah', email='noah@univ.edu', email_status='官方明确公开',
                first='2026-12-20', checked='2026-12-20', channels='https://univ.edu/p/noah', next='无',
                gaps={},
            )],
        )
        batch = packets(self.root, roster)
        noah_span = next(i for i, (_, s) in enumerate(compact(batch['noah'])['spans']) if 'quantum optics' in s)
        decisions = {
            'noah': dict(token=batch['noah']['token'], author='A', items=[
                dict(label='物理学', level='高', span=noah_span, focus='本人研究', kind='本人研究陈述',
                     topic='量子光学', reason='研究量子光学'),
            ]),
        }
        write(self.root / 'roster.json', roster)
        write(self.root / 'decision.json', decisions)

        stage1 = self.root / 'stage1'
        deliver(self.root, stage1)
        cards = load(stage1 / 'cards.json')
        approved = {'noah': fingerprint(cards['noah'])}
        reused = reuse(batch, cards, approved, self.labels)
        self.assertEqual(set(reused), {'noah'})
        self.assertNotIn('review', reused['noah'])

        # Incremental delivery with field-level roster.changes + custom revision_tag/version_suffix
        roster['people'][0]['notes'] = '已核实量子光学方向'
        roster['revision_tag'] = '复核修订'
        roster['version_suffix'] = 'r2'
        roster['changes'] = {'noah': {'备注': ['补充核实说明', 'https://univ.edu/p/noah', '2026-12-21']}}
        (self.root / 'roster.json').write_text(json.dumps(roster, ensure_ascii=False), encoding='utf8')
        decisions['noah']['token'] = packets(self.root, roster)['noah']['token']
        (self.root / 'decision.json').write_text(json.dumps(decisions, ensure_ascii=False), encoding='utf8')
        stage2 = self.root / 'stage2'
        deliver(self.root, stage2, previous=stage1)
        csv2 = next(stage2.glob('*.csv'))
        self.assertIn('_复核修订_', csv2.name)
        self.assertTrue(csv2.name.endswith('_r2.csv'))

        # Spoofing label_reviews.json review ref on a greenlight card must be caught by audit()
        reviews_path = stage1 / 'label_reviews.json'
        tampered = load(reviews_path)
        tampered[0]['review'] = 'review.json#noah'
        reviews_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding='utf8')
        csv1 = next(stage1.glob('*.csv'))
        rep = audit(csv1, VOCAB, stage1, True)
        self.assertEqual(rep['快照检查']['逐标签复核']['无效索引条数'], 1)

        # Even when a card has unresolved items, tampering the CSV subject column must be caught
        tampered_cards = load(stage1 / 'cards.json')
        tampered_cards['noah']['unresolved'] = ['补充未决项']
        tampered_cards['noah']['row'][12] = '数学'
        (stage1 / 'cards.json').write_text(json.dumps(tampered_cards, ensure_ascii=False), encoding='utf8')
        csv_text = csv1.read_text(encoding='utf-8-sig').replace(',物理学,', ',数学,')
        csv1.write_text(csv_text, encoding='utf-8-sig')
        with self.assertRaisesRegex(ValueError, '逐标签裁决与主表不符'):
            audit(csv1, VOCAB, stage1, True)

    def test_meta_charset_sniffing_gb18030_and_gzip_decompression(self):
        self.assertEqual(sniff_encoding('测试镕'.encode('gb18030'), header_charset='gb2312'), 'gb18030')
        self.assertEqual(sniff_encoding('hi'.encode('utf-16')), 'utf-16')
        bomb = gzip.compress(b'A' * 2048)
        with self.assertRaisesRegex(ValueError, 'over 16 MB'):
            decompress_body(bomb, 'gzip', limit=1024)

        raw_html = (
            '<html><head><meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"></head>'
            '<body><main><h1>José García</h1><p class="job-title">Professor</p>'
            '<h2>Research</h2><p>Studies café economics.</p></main></body></html>'
        ).encode('cp1252')
        gz_payload = gzip.compress(raw_html)
        headers = Message()
        headers['Content-Type'] = 'text/html'
        headers['Content-Encoding'] = 'gzip'

        def fake_open(req, timeout=25):
            self.assertIn('gzip', req.headers.get('Accept-encoding', '').lower())
            resp = BytesIO(gz_payload)
            resp.status, resp.url, resp.headers = 200, req.full_url, headers
            return resp

        args = SimpleNamespace(out=self.root, html=None, encoding='utf-8-sig', match=re.compile(''),
                               template=None, detail=True, offline=False, delay=1, workers=1)
        with patch('collect.build_opener') as mock_opener, patch('collect.print'), patch('collect.time.sleep'):
            mock_opener.return_value.open.side_effect = fake_open
            rc = run(args, ['https://legacy.univ.edu/p/jose'])
        self.assertEqual(rc, 0)
        entry = json.loads((self.root / 'index.jsonl').read_text(encoding='utf8').splitlines()[-1])
        self.assertEqual(entry['encoding'], 'cp1252')
        parsed = load(self.root / entry['file'])
        self.assertEqual(parsed['people'][0]['name'], 'José García')
        self.assertIn('Studies café economics.', parsed['people'][0]['passages'])

    def test_adaptive_403_preserves_proven_host_and_trips_on_consecutive_blocks(self):
        headers = Message()
        headers['Content-Type'] = 'text/html; charset=utf-8'

        def make_ok(url, name):
            body = f'<main><h1>{name}</h1><p class="job-title">Professor</p><h2>Research</h2><p>Studies algebra.</p></main>'.encode()
            resp = BytesIO(body)
            resp.status, resp.url, resp.headers = 200, url, headers
            return resp

        called = []

        def fake_open(req, timeout=25):
            url = req.full_url
            called.append(url)
            if url.endswith(('/old', '/b1', '/b2', '/b3', '/strict_a')):
                raise HTTPError(url, 403, 'Forbidden', Message(), None)
            return make_ok(url, url.rsplit('/', 1)[-1].title())

        urls = [
            'https://uni.edu/dir',
            'https://uni.edu/old',
            'https://uni.edu/active',
            'https://uni.edu/b1',
            'https://uni.edu/b2',
            'https://uni.edu/b3',
            'https://uni.edu/b4',
            'https://strict.edu/strict_a',
            'https://strict.edu/strict_b',
        ]
        args = SimpleNamespace(out=self.root, html=None, encoding='utf-8-sig', match=re.compile(''),
                               template=None, detail=True, offline=False, delay=1, workers=1, max_host_403=3)
        with patch('collect.build_opener') as mock_opener, patch('collect.print'), patch('collect.time.sleep'):
            mock_opener.return_value.open.side_effect = fake_open
            run(args, urls)

        self.assertIn('https://uni.edu/active', called)
        self.assertNotIn('https://uni.edu/b4', called)
        self.assertNotIn('https://strict.edu/strict_b', called)

        reloaded = RequestHistory(self.root / 'index.jsonl', max_host_403=3)
        self.assertEqual(reloaded.access('https://uni.edu/old'), '访问受限')
        self.assertEqual(reloaded.access('https://uni.edu/b4'), '访问受限')
        self.assertEqual(reloaded.access('https://strict.edu/strict_b'), '访问受限')

    def test_per_host_delay_and_cross_host_parallel_workers(self):
        headers = Message()
        headers['Content-Type'] = 'text/html; charset=utf-8'
        seen_by_host = {'a.edu': [], 'b.edu': []}

        def fake_open(req, timeout=25):
            url = req.full_url
            host = 'a.edu' if 'a.edu' in url else 'b.edu'
            seen_by_host[host].append(url)
            name = f'Prof {host} {url[-1]}'
            body = f'<main><h1>{name}</h1><p class="job-title">Professor</p><h2>Research</h2><p>Studies physics.</p></main>'.encode()
            resp = BytesIO(body)
            resp.status, resp.url, resp.headers = 200, url, headers
            return resp

        urls = ['https://a.edu/1', 'https://b.edu/1', 'https://a.edu/2', 'https://b.edu/2']
        args = SimpleNamespace(out=self.root, html=None, encoding='utf-8-sig', match=re.compile(''),
                               template=None, detail=True, offline=False, delay=1, workers=2)
        with patch('collect.build_opener') as mock_opener, patch('collect.print'), patch('collect.time.sleep') as mock_sleep:
            mock_opener.return_value.open.side_effect = fake_open
            rc = run(args, urls)

        self.assertEqual(rc, 0)
        self.assertEqual(seen_by_host['a.edu'], ['https://a.edu/1', 'https://a.edu/2'])
        self.assertEqual(seen_by_host['b.edu'], ['https://b.edu/1', 'https://b.edu/2'])
        # First request on each host needs no sleep; only the second request on each host sleeps.
        self.assertEqual(mock_sleep.call_count, 2)
        entries = [json.loads(line) for line in (self.root / 'index.jsonl').read_text(encoding='utf8').splitlines()]
        self.assertEqual(len(entries), 4)
        self.assertTrue(all(e['state'] == '已提取' for e in entries))

    def test_symplectic_title_span_institutional_email_and_unresolved_stage_export(self):
        html = self.root / 'symplectic.html'
        html.write_text('''<main>
            <h1 data-qa="profile-heading"><span class="hero__title">Miss</span>Xin Cheng</h1>
            <p class="userHero__position">Senior Lecturer</p>
            <p><a href="mailto:x.cheng@auckland.ac.nz">Work</a> <a href="mailto:personal@gmail.com">Personal</a></p>
            <div class="htmlTextDisplay"><p>Her research examines participatory methodologies for sustainability.</p></div>
        </main>''', encoding='utf8')
        run(SimpleNamespace(out=self.root, html=html, encoding='utf8', match=re.compile(''),
                            template=['main', '[data-qa="profile-heading"]', '[class*="userHero"][class*="__position"]'],
                            body_selector='[class*="htmlTextDisplay"]', detail=True, offline=True),
            ['https://profiles.auckland.ac.nz/x-cheng'])
        meta = json.loads((self.root / 'index.jsonl').read_text(encoding='utf8').splitlines()[-1])
        person_block = load(self.root / meta['file'])['people'][0]
        self.assertEqual(person_block['name'], 'Miss Xin Cheng')
        self.assertEqual(strip_affixes(person_block['name']), 'Xin Cheng')
        self.assertEqual(person_block['mailto'], ['x.cheng@auckland.ac.nz'])

        roster = dict(
            school='Auckland Test',
            standard='v2-real',
            scope='测试',
            failures='无',
            coverage=[['Design', 'https://profiles.auckland.ac.nz/x-cheng', '已核', 1, '无', '无']],
            people=[dict(
                key='xc', name='Xin Cheng', identity='已核', type='教师', unit='Design',
                sources=[dict(file=meta['file'], block=0, match='主页')],
                home='https://profiles.auckland.ac.nz/x-cheng',
                email='x.cheng@auckland.ac.nz', email_status='官方明确公开',
                first='2026-12-30', checked='2026-12-30', channels='主页', next='裁决分歧', gaps={},
            )],
        )
        batch = packets(self.root, roster)
        # Disagreement with empty gaps['学科方向'] must still allow stage export without invalidating token
        write(self.root / 'roster.json', roster)
        write(self.root / 'decision.json', {
            'xc': dict(token=batch['xc']['token'], author='A', items=[
                dict(label='设计学', level='中', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='参与式方法', reason='参与式方法'),
            ]),
        })
        write(self.root / 'review.json', {
            'xc': dict(token=batch['xc']['token'], author='B', items=[
                dict(label='环境科学', level='中', span=0, focus='本人研究', kind='本人研究陈述',
                     topic='可持续参与式方法', reason='可持续参与式方法'),
            ]),
        })
        stage = self.root / 'stage_disagreement'
        report = deliver(self.root, stage)
        self.assertEqual(report['快照检查']['逐项未决人数'], 1)
        self.assertEqual(report['非空方向行'], 0)


if __name__ == '__main__':
    unittest.main()
