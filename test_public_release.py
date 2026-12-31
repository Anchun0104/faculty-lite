"""Tests for bug fixes, single-session fast mode, workflow helpers, and public readiness."""
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from openpyxl import load_workbook

import doctor
from collect import RequestHistory, decompress_body, extract, run
from deliver import deliver, verify
from review import (
    ValidationError,
    approve_stage,
    classify,
    compact,
    init_roster,
    merge_reused,
    packets,
    reuse,
    write,
)
from work.scholar_audit import audit

ROOT = Path(__file__).resolve().parent


def _collect_local(folder, url, html_text, template, detail=True, body=None, fetched_at='2026-12-30T08:00:00+00:00'):
    folder.mkdir(parents=True, exist_ok=True)
    src = folder / f'src_{abs(hash((url, html_text))) % 100000}.html'
    src.write_text(html_text, encoding='utf-8')
    run(
        SimpleNamespace(
            out=folder,
            html=src,
            encoding='utf-8-sig',
            encoding_override=None,
            match=re.compile(''),
            template=template,
            body_selector=body,
            detail=detail,
            offline=True,
            delay=1,
            workers=1,
            fetched_at=fetched_at,
            source_format='html',
        ),
        [url],
    )
    entries = [json.loads(line) for line in (folder / 'index.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    return entries[-1]


class PublicReleaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_cjk_multi_span_quote_joining(self):
        snap = self.root / 'snap_cjk'
        html = (
            '<main><h1>张伟教授</h1><p class="job">教授</p>'
            '<section><h2>Research</h2>'
            '<p>张伟长期从事机器学习理论研究。近年来重点推进深度神经网络优化方法。同时兼任学院教学委员会委员。</p>'
            '</section></main>'
        )
        meta = _collect_local(snap, 'https://cjk.example.edu/zhangwei', html, ['main', 'h1', '.job'])
        roster = {
            'school': 'Example University',
            'standard': '2.0',
            'scope': '测试院系',
            'failures': '无',
            'coverage': [['计算机学院', 'https://cjk.example.edu/zhangwei', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_zw',
                'name': '张伟',
                'raw_name': '张伟教授',
                'type': '教师',
                'unit': '计算机学院',
                'identity': '官方个人页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://cjk.example.edu/zhangwei',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://cjk.example.edu/zhangwei',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '姓名与个人页一致'}],
            }],
        }
        write(snap / 'roster.json', roster)
        batch = packets(snap, roster)
        pkt = batch['p_zw']
        comp = compact(pkt)
        self.assertGreaterEqual(len(comp['spans']), 3)

        first = {
            'token': pkt['token'],
            'author': 'assessor-a',
            'items': [{
                'label': '机器学习',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'spans': [0, 1],
                'topic': '机器学习理论与深度神经网络优化',
                'reason': '连续两句明确陈述本人机器学习理论与优化方法研究',
            }],
        }
        accepted, pending = classify(pkt, first, None, {'机器学习'})
        self.assertEqual(len(accepted), 1)
        self.assertEqual(pending, [])
        self.assertEqual(accepted[0]['quote'], '张伟长期从事机器学习理论研究。近年来重点推进深度神经网络优化方法。')

        # Non-contiguous spans [0, 2] must still fail verbatim text verification
        bad_first = {
            'token': pkt['token'],
            'author': 'assessor-a',
            'items': [{
                'label': '机器学习',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'spans': [0, 2],
                'topic': '机器学习理论',
                'reason': '跳跃拼接两句',
            }],
        }
        accepted_bad, pending_bad = classify(pkt, bad_first, None, {'机器学习'})
        self.assertEqual(accepted_bad, [])
        self.assertTrue(any('本人块内无原文' in msg for msg in pending_bad))

    def test_scoped_explicit_email_excludes_colleagues_heading(self):
        html_no_own_email = (
            '<article><h1>Alice Smith</h1><p class="role">Professor</p>'
            '<p>Research on solid-state batteries.</p>'
            '<h2>Colleagues</h2><p><a href="mailto:bob@example.edu">Bob Lee</a></p>'
            '</article>'
        )
        res1 = extract(html_no_own_email, 'https://example.edu/alice', re.compile(''), ['article', 'h1', '.role'], detail=True)
        self.assertEqual(res1['people'][0]['mailto'], [])
        self.assertEqual(res1['people'][0]['state'], '候选')

        html_with_own_email = (
            '<article><h1>Alice Smith</h1><p class="role">Professor</p>'
            '<p><a href="mailto:alice@example.edu">Email Alice</a></p>'
            '<h2>Team</h2><p><a href="mailto:teammate@example.edu">Teammate</a></p>'
            '</article>'
        )
        res2 = extract(html_with_own_email, 'https://example.edu/alice', re.compile(''), ['article', 'h1', '.role'], detail=True)
        self.assertEqual(res2['people'][0]['mailto'], ['alice@example.edu'])
        self.assertEqual(res2['people'][0]['state'], '候选')

        html_attr_encoded = (
            '<article><h1>Pete Santago</h1><p class="role">Professor</p>'
            '<p><span class="wfu-ep" data-u="cHM=" data-d="d2Z1LmVkdQ=="></span></p>'
            '<h2>Colleagues</h2><p><span class="wfu-ep" data-user="bob" data-domain="wfu.edu"></span></p>'
            '</article>'
        )
        res3 = extract(html_attr_encoded, 'https://cs.wfu.edu/people/pete', re.compile(''), ['article', 'h1', '.role'], detail=True)
        self.assertEqual(res3['people'][0]['mailto'], ['ps@wfu.edu'])
        self.assertEqual(res3['people'][0]['state'], '候选')

    def test_comment_lines_unsupported_encoding_and_restriction_cache(self):
        with self.assertRaises(ValueError):
            decompress_body(b'fake-brotli-bytes', 'br')

        history = RequestHistory()
        history.add({
            'url': 'https://blocked.example.edu/people',
            'status': 200,
            'input': 'abc.html',
            'sha256': '0' * 64,
            'restriction': 'just a moment...',
            'state': '访问受限',
        })
        self.assertNotIn('https://blocked.example.edu/people', history.cache)
        self.assertEqual(history.access('https://blocked.example.edu/people'), '访问受限')

        url_list = self.root / 'urls.txt'
        url_list.write_text('# comment line\n\nhttps://offline.example.edu/p1 # inline note\n', encoding='utf-8')
        snap = self.root / 'snap_list'
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'collect.py'), '--list', str(url_list), '--out', str(snap), '--offline'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        entries = [json.loads(line) for line in (snap / 'index.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['url'], 'https://offline.example.edu/p1')
        self.assertEqual(entries[0]['state'], '未请求')

    def test_fast_mode_end_to_end_audit_gate_and_reuse_block(self):
        snap = self.root / 'snap_fast'
        html = (
            '<main><h1>Dr. Grace Hopper</h1><p class="job">Associate Professor</p>'
            '<p><a href="mailto:grace@example.edu">grace@example.edu</a></p>'
            '<section><h2>Research</h2>'
            '<p>She develops novel compiler algorithms and formal verification systems. '
            'She also investigates robotics motion planning for autonomous manipulators.</p>'
            '</section></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/grace', html, ['main', 'h1', '.job'])
        roster = {
            'school': 'Example University',
            'standard': '2.0',
            'scope': 'CS Department',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/grace', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_grace',
                'name': 'Grace Hopper',
                'type': '教师',
                'unit': 'School of Computing',
                'identity': '官方页面核实',
                'email': 'grace@example.edu',
                'email_status': '官方明确公开',
                'home': 'https://example.edu/grace',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/grace',
                'next': '后续如需正式发布可补独立双盲复核',
                'sources': [{'file': meta['file'], 'block': 0, 'match': '姓名与邮箱匹配'}],
            }],
        }
        write(snap / 'roster.json', roster)
        batch = packets(snap, roster)
        pkt = batch['p_grace']

        # Multi-label single-session assessment (blocked by strict greenlight, allowed by --fast)
        decision = {
            'p_grace': {
                'token': pkt['token'],
                'author': 'single-session-ai',
                'items': [
                    {
                        'label': '计算机科学',
                        'level': '高',
                        'focus': '本人研究',
                        'kind': '本人研究陈述',
                        'span': 0,
                        'topic': '编译器算法与形式化验证系统',
                        'reason': '本人研究陈述明确提出新型编译器算法与形式化验证研究',
                    },
                    {
                        'label': '机械工程',
                        'level': '中',
                        'focus': '本人研究',
                        'kind': '本人研究陈述',
                        'span': 1,
                        'topic': '自主机械臂运动规划与动力学控制',
                        'reason': '本人研究陈述独立提及自主机械臂运动规划方向',
                    },
                ],
            }
        }
        write(snap / 'decision.json', decision)

        stage = self.root / 'stage_fast'
        report = deliver(snap, stage, fast=True)
        self.assertEqual(report['模式'], 'fast_candidate')
        self.assertEqual(report['快照检查']['逐标签复核']['快速模式初判项'], 2)

        csv_files = list(stage.glob('*.csv'))
        self.assertEqual(len(csv_files), 1)
        self.assertIn('_初判候选_', csv_files[0].name)

        wb = load_workbook(csv_files[0].with_suffix('.xlsx'), read_only=True)
        try:
            summary_text = '\n'.join(str(v) for row in wb['汇总'].values for v in row if v is not None)
            self.assertIn('单会话快速模式', summary_text)
        finally:
            wb.close()

        # Standard verify must fail on fast-mode output; fast verify must succeed
        with self.assertRaises(ValidationError):
            verify(snap, stage, fast=False)
        v_ok = verify(snap, stage, fast=True)
        self.assertEqual(v_ok['mode'], 'fast_candidate')
        self.assertEqual(v_ok['labels'], 2)

        # Strict --gate must return 3 on fast_candidate output; --gate --allow-fast must return 0
        strict_gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_files[0]), '--snapshot', str(stage), '--gate'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(strict_gate.returncode, 3)

        fast_gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_files[0]), '--snapshot', str(stage), '--gate', '--allow-fast'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(fast_gate.returncode, 0)

        # approve_stage and reuse must never accept fast_candidate cards
        approved_res = approve_stage(stage)
        self.assertEqual(approved_res['approved'], 0)
        with self.assertRaises(ValidationError):
            approve_stage(stage, keys=['p_grace'])

        # Fast mode still enforces context requirement for risky quotes
        bad_context_decision = {
            'token': pkt['token'],
            'author': 'single-session-ai',
            'items': [{
                'label': '机械工程',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '游戏机制',
                'contribution': '分析品牌与游戏机制',
                'topic': '游戏机制分析',
                'reason': '误判测试',
                'quote': 'She develops novel compiler algorithms',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        # Inject a risky context test with real quote
        pkt_risk = dict(pkt, evidence=[dict(pkt['evidence'][0], text=pkt['evidence'][0]['text'] + ' Study of game mechanics.')])
        bad_context_decision['items'][0]['quote'] = 'Study of game mechanics.'
        acc_risk, pend_risk = classify(pkt_risk, bad_context_decision, None, {'机械工程'}, fast=True)
        self.assertEqual(acc_risk, [])
        self.assertTrue(any('需语境复核' in p for p in pend_risk))

    def test_init_roster_approve_and_merge_reused_helpers(self):
        snap = self.root / 'snap_helper'
        html = (
            '<main><h1>Prof. Alan Turing, PhD</h1><p class="job">Professor</p>'
            '<p><a href="mailto:alan@example.edu">alan@example.edu</a></p>'
            '<section><h2>Research</h2><p>He researches computability theory and cryptographic algorithms.</p></section></main>'
        )
        _collect_local(snap, 'https://example.edu/alan', html, ['main', 'h1', '.job'], detail=True)

        summary = init_roster(snap, school='Example University')
        self.assertEqual(summary['people'], 1)
        draft = json.loads((snap / 'roster.draft.json').read_text(encoding='utf-8'))
        self.assertEqual(draft['school'], 'Example University')
        p0 = draft['people'][0]
        self.assertEqual(p0['name'], 'Alan Turing')
        self.assertEqual(p0['raw_name'], 'Prof. Alan Turing, PhD')
        self.assertEqual(p0['email'], 'alan@example.edu')
        self.assertEqual(p0['home'], 'https://example.edu/alan')

        # Finalize roster and run standard greenlight export -> approve -> reuse -> merge_reused
        draft['scope'] = 'Math Dept'
        draft['people'][0]['unit'] = 'Department of Mathematics'
        write(snap / 'roster.json', draft)
        batch = packets(snap, draft)
        key = p0['key']
        pkt = batch[key]
        write(snap / 'decision.json', {
            key: {
                'token': pkt['token'],
                'author': 'primary-ai',
                'items': [{
                    'label': '计算机科学',
                    'level': '高',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'span': 0,
                    'topic': '可计算性理论与密码算法',
                    'reason': '本人研究陈述明确研究可计算性理论与密码算法',
                }],
            }
        })
        stage1 = self.root / 'stage1'
        deliver(snap, stage1)

        approved = approve_stage(stage1)
        self.assertEqual(approved['approved'], 1)

        reused = reuse(
            batch,
            json.loads((stage1 / 'cards.json').read_text(encoding='utf-8')),
            json.loads((stage1 / 'approved.json').read_text(encoding='utf-8')),
            {'计算机科学'},
        )
        self.assertIn(key, reused)

        snap2 = self.root / 'snap2'
        snap2.mkdir()
        write(snap2 / 'reused.json', reused)
        merged = merge_reused(snap2)
        self.assertEqual(merged['decision'], 1)
        self.assertTrue((snap2 / 'decision.json').is_file())

        # Second merge on same key must fail without overwriting
        with self.assertRaises(ValidationError):
            merge_reused(snap2)

    def test_adjudication_reject_all_populates_pending_without_token_churn(self):
        snap = self.root / 'snap_rej'
        html = (
            '<main><h1>Cody Test</h1><p class="job">Adjunct Professor</p>'
            '<p><a href="mailto:cody@example.edu">cody@example.edu</a></p>'
            '<section><h2>Bio</h2><p>He administers a cluster and has general areas of interest in AI.</p></section></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/cody', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Example University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/cody', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_cody',
                'name': 'Cody Test',
                'type': '兼职教师',
                'unit': 'School of Computing',
                'identity': '官方页核实',
                'email': 'cody@example.edu',
                'email_status': '官方明确公开',
                'home': 'https://example.edu/cody',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/cody',
                'next': '待补查论文或项目',
                'sources': [{'file': meta['file'], 'block': 0, 'match': '姓名与邮箱匹配'}],
            }],
        }
        write(snap / 'roster.json', roster)
        batch = packets(snap, roster)
        pkt = batch['p_cody']
        first = {
            'p_cody': {
                'token': pkt['token'],
                'author': 'primary-a',
                'items': [{
                    'label': '人工智能',
                    'level': '中',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'source': 0,
                    'role': '本人',
                    'time': '当前',
                    'object': '人工智能',
                    'contribution': '兴趣领域提及人工智能',
                    'topic': '人工智能',
                    'reason': '正文提及人工智能兴趣',
                    'quote': 'He administers a cluster and has general areas of interest in AI.',
                    'limit': '无明显局限',
                    'result': '通过',
                }],
            }
        }
        second = {'p_cody': {'token': pkt['token'], 'author': 'reviewer-b', 'items': []}}
        from review import fingerprint
        adj = {
            'p_cody': {
                'author': 'judge-c',
                'token': fingerprint([pkt, first['p_cody'], second['p_cody']]),
                'items': {
                    '人工智能': {'result': '拒绝', 'reason': '仅列泛化兴趣，无本人研究证据'},
                },
            }
        }
        write(snap / 'decision.json', first)
        write(snap / 'review.json', second)
        write(snap / 'adjudication.json', adj)
        stage = self.root / 'stage_rej'
        report = deliver(snap, stage)
        self.assertEqual(report['非空方向行'], 0)
        v = verify(snap, stage)
        self.assertEqual(v['unresolved'], 0)
        self.assertEqual(v['pending'], 1)

    def test_bio_passages_precision_greenlight_cross_source_and_sharding(self):
        # 1. Detail bio paragraph with research statement is prioritized in passages, and View Publications stub is dropped
        detail_html = (
            '<main><h1>Dr. Ada Lovelace</h1><p class="job">Professor</p>'
            '<p>Dr. Lovelace is a Professor of Computer Science. Her research focuses on formal verification '
            'of distributed protocols. She also investigates secure operating system kernels.</p>'
            '<h2>Publications</h2><p>View Publications</p>'
            '<h2>Research</h2><ul><li>Formal Verification</li></ul></main>'
        )
        res = extract(detail_html, 'https://example.edu/ada', re.compile(''), ['main', 'h1', '.job'], detail=True)
        passages = res['people'][0]['passages']
        self.assertTrue(any('formal verification' in p for p in passages))
        self.assertFalse(any(p.strip().lower() == 'view publications' for p in passages))

        # 2. Precision greenlight passes non-overlapping, risk-free multi-label high-confidence items;
        #    --strict-review still blocks multi-label items; overlapping quotes are always blocked.
        snap = self.root / 'snap_prec'
        dir_html = (
            '<div class="card"><h3>Ada Lovelace</h3><p class="role">Professor</p>'
            '<p>Research Interests: Formal Verification, Operating System Security</p></div>'
        )
        m_dir = _collect_local(snap, 'https://example.edu/people', dir_html, ['.card', 'h3', '.role'], detail=False)
        m_det = _collect_local(snap, 'https://example.edu/ada', detail_html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Example University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/people', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_ada',
                'name': 'Ada Lovelace',
                'type': '教师',
                'unit': 'School of Computing',
                'identity': '目录与详情一致',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/ada',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/ada',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [
                    {'file': m_dir['file'], 'block': 0, 'match': '目录页'},
                    {'file': m_det['file'], 'block': 0, 'match': '详情页'},
                ],
            }],
        }
        write(snap / 'roster.json', roster)
        batch = packets(snap, roster)
        pkt = batch['p_ada']

        # Two separate non-overlapping high-confidence quotes -> precision greenlight PASSES, strict_review BLOCKS
        clean_multi = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [
                {
                    'label': '计算机科学',
                    'level': '高',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'source': 1,
                    'role': '本人',
                    'time': '当前',
                    'object': '分布式协议形式化验证',
                    'contribution': '开展分布式协议形式化验证理论研究',
                    'topic': '分布式协议形式化验证',
                    'reason': '详情页明确陈述研究分布式协议形式化验证',
                    'quote': 'Her research focuses on formal verification of distributed protocols.',
                    'limit': '无明显局限',
                    'result': '通过',
                },
                {
                    'label': '网络安全',
                    'level': '高',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'source': 1,
                    'role': '本人',
                    'time': '当前',
                    'object': '安全操作系统内核防护机制',
                    'contribution': '研究安全操作系统内核隔离与防护机制',
                    'topic': '安全操作系统内核',
                    'reason': '详情页独立陈述研究安全操作系统内核',
                    'quote': 'She also investigates secure operating system kernels.',
                    'limit': '无明显局限',
                    'result': '通过',
                },
            ],
        }
        from review import merge_parts, needs_double_review, write_shards
        self.assertFalse(needs_double_review(pkt, clean_multi, {'计算机科学', '网络安全'}, strict=False))
        self.assertTrue(needs_double_review(pkt, clean_multi, {'计算机科学', '网络安全'}, strict=True))

        # 3. Cross-source dual-verified agreement (source=0 vs source=1, same label & level) passes without adjudication
        first_src0 = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [{
                'label': '计算机科学',
                'level': '高',
                'focus': '本人研究',
                'kind': '个人研究字段',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '形式化验证',
                'contribution': '目录研究字段明确列出形式化验证',
                'topic': '形式化验证',
                'reason': '目录研究兴趣列示形式化验证',
                'quote': 'Research Interests: Formal Verification, Operating System Security',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        peer_src1 = {
            'token': pkt['token'],
            'author': 'reviewer-b',
            'items': [clean_multi['items'][0]],
        }
        accepted_cs, pending_cs = classify(pkt, first_src0, peer_src1, {'计算机科学', '网络安全'})
        self.assertEqual(pending_cs, [])
        self.assertEqual(len(accepted_cs), 1)
        self.assertEqual(accepted_cs[0]['source'], 1)  # prefers richer detail source

        # 4. Sharding & merging parts for large schools
        big = {f'k{i:02d}': {'token': f't{i}'} for i in range(5)}
        shard_paths = write_shards(snap, big, 'blind', 2)
        self.assertEqual(len(shard_paths), 3)
        for idx in range(3):
            chunk = {f'k{j:02d}': {'token': f't{j}', 'author': 'a', 'items': []}
                     for j in range(idx * 2, min(5, (idx + 1) * 2))}
            write(snap / 'shards' / f'decision_{idx + 1:02d}.json', chunk)
        merged = merge_parts(snap, 'decision')
        self.assertEqual(merged['shards'], 3)
        self.assertEqual(merged['total'], 5)
        with self.assertRaises(ValidationError):
            merge_parts(snap, 'decision')

    def test_redteam_p0_strict_review_propagates_across_export_gate_verify_and_reuse(self):
        snap = self.root / 'snap_strict'
        html = (
            '<main><h1>Dr. Ada Strict</h1><p class="job">Professor</p>'
            '<p>Her research focuses on formal verification of distributed protocols. '
            'She also investigates secure operating system kernels.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/ada-strict', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Strict University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/ada-strict', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_ada',
                'name': 'Ada Strict',
                'type': '教师',
                'unit': 'School of Computing',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/ada-strict',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/ada-strict',
                'next': '补双盲复核',
                'gaps': {'邮箱': '未公开', '学科方向': '待严格双盲复核'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        batch = packets(snap, roster)
        pkt = batch['p_ada']
        write(snap / 'decision.json', {
            'p_ada': {
                'token': pkt['token'],
                'author': 'primary-a',
                'items': [
                    {
                        'label': '计算机科学',
                        'level': '高',
                        'focus': '本人研究',
                        'kind': '本人研究陈述',
                        'source': 0,
                        'role': '本人',
                        'time': '当前',
                        'object': '分布式协议形式化验证',
                        'contribution': '研究分布式协议形式化验证方法',
                        'topic': '分布式协议形式化验证',
                        'reason': '个人页明确研究分布式协议形式化验证',
                        'quote': 'Her research focuses on formal verification of distributed protocols.',
                        'limit': '无明显局限',
                        'result': '通过',
                    },
                    {
                        'label': '网络安全',
                        'level': '高',
                        'focus': '本人研究',
                        'kind': '本人研究陈述',
                        'source': 0,
                        'role': '本人',
                        'time': '当前',
                        'object': '安全操作系统内核防护',
                        'contribution': '研究安全操作系统内核隔离与攻击防护',
                        'topic': '安全操作系统内核',
                        'reason': '个人页独立研究安全操作系统内核',
                        'quote': 'She also investigates secure operating system kernels.',
                        'limit': '无明显局限',
                        'result': '通过',
                    },
                ],
            }
        })

        # Running review.py --needs-review --strict-review persists review_policy.json
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'review.py'), str(snap), '--compact', '--needs-review', '--strict-review'],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(proc.stdout.strip(), '1')
        self.assertTrue((snap / 'review_policy.json').is_file())

        # Exporting WITHOUT review.json (even without re-passing --strict-review) MUST NOT auto-greenlight!
        stage = self.root / 'stage_strict_incomplete'
        report = deliver(snap, stage)
        self.assertEqual(report['模式'], 'strict')
        self.assertEqual(report['标签项'], 0)
        self.assertEqual(report['快照检查']['逐项未决人数'], 1)
        self.assertEqual(verify(snap, stage)['unresolved'], 1)

        csv_path = next(stage.glob('*.csv'))
        gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path), '--snapshot', str(stage), '--gate'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(gate.returncode, 3)

        # --fast must be rejected when strict review policy is active
        with self.assertRaises(ValidationError):
            deliver(snap, self.root / 'stage_strict_fast_conflict', fast=True)

        # Even if someone exported under precision mode first, strict audit/approve/reuse must reject multi-label greenlight
        (snap / 'review_policy.json').unlink()
        stage_prec = self.root / 'stage_prec'
        deliver(snap, stage_prec)
        csv_prec = next(stage_prec.glob('*.csv'))
        strict_audit = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_prec), '--snapshot', str(stage_prec), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(strict_audit.returncode, 3)
        with self.assertRaises(ValidationError):
            approve_stage(stage_prec, keys=['p_ada'], strict_review=True)

    def test_redteam_p0_short_quote_cannot_bypass_course_context_or_greenlight(self):
        snap = self.root / 'snap_course'
        html = (
            '<main><h1>Dr. Clara Historian</h1><p class="job">Associate Professor</p>'
            '<p>She teaches a course on distributed protocols. '
            'Her research focuses on medieval history.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/clara', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Context University',
            'standard': '2.0',
            'scope': 'History Dept',
            'failures': '无',
            'coverage': [['History', 'https://example.edu/clara', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_clara',
                'name': 'Clara Historian',
                'type': '教师',
                'unit': 'Faculty of Arts',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/clara',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/clara',
                'next': '复核语境',
                'gaps': {'邮箱': '未公开', '学科方向': '待核查'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_clara']

        # Attack: truncate "She teaches a course on distributed protocols." to just "distributed protocols"
        short_quote_decision = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [{
                'label': '计算机科学',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '分布式协议',
                'contribution': '研究分布式协议',
                'topic': '分布式协议',
                'reason': '误把授课摘成短语',
                'quote': 'distributed protocols',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        from review import needs_double_review
        # Must NOT greenlight
        self.assertTrue(needs_double_review(pkt, short_quote_decision, {'计算机科学', '历史学'}))
        acc, pend = classify(pkt, short_quote_decision, None, {'计算机科学', '历史学'})
        self.assertEqual(acc, [])
        self.assertTrue(pend)

        # Even in --fast mode, full-sentence recovery detects "teaches a course on" and demands context review
        acc_fast, pend_fast = classify(pkt, short_quote_decision, None, {'计算机科学', '历史学'}, fast=True)
        self.assertEqual(acc_fast, [])
        self.assertTrue(any('职称、院系和授课不能单独证明研究' in p for p in pend_fast))

        # Full-sentence true research ("Her research focuses on medieval history.") still cleanly passes greenlight
        true_decision = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [{
                'label': '历史学',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '中世纪历史',
                'contribution': '研究中世纪历史',
                'topic': '中世纪历史',
                'reason': '本人研究陈述明确聚焦中世纪历史',
                'quote': 'Her research focuses on medieval history.',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        self.assertFalse(needs_double_review(pkt, true_decision, {'计算机科学', '历史学'}))

    def test_redteam_p0_gate_blocks_missing_audit_artifacts(self):
        snap = self.root / 'snap_missing_audit'
        html = (
            '<main><h1>Dr. Grace Gate</h1><p class="job">Professor</p>'
            '<p>Her research focuses on compiler algorithms and quantum mechanics.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/grace-gate', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Gate University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/grace-gate', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_g',
                'name': 'Grace Gate',
                'type': '教师',
                'unit': 'School of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/grace-gate',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/grace-gate',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_g']
        write(snap / 'decision.json', {
            'p_g': {
                'token': pkt['token'],
                'author': 'single-ai',
                'items': [{
                    'label': '计算机科学',
                    'level': '高',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'source': 0,
                    'role': '本人',
                    'time': '当前',
                    'object': '编译器算法',
                    'contribution': '研究编译器算法',
                    'topic': '编译器算法',
                    'reason': '个人页明确研究编译器算法',
                    'quote': 'Her research focuses on compiler algorithms and quantum mechanics.',
                    'limit': '无明显局限',
                    'result': '通过',
                }],
            }
        })
        stage = self.root / 'stage_fast_gate'
        deliver(snap, stage, fast=True)
        csv_path = next(stage.glob('*.csv'))

        # Without --snapshot: --gate MUST fail (exit 3)
        no_snap = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path), '--gate'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(no_snap.returncode, 3)

        # Delete label_reviews.json: --gate MUST still fail (exit 3) even with or without --allow-fast
        (stage / 'label_reviews.json').unlink()
        missing_idx = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path), '--snapshot', str(stage), '--gate'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(missing_idx.returncode, 3)
        self.assertIn('缺少逐标签复核索引', missing_idx.stdout)

        missing_idx_allow_fast = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path), '--snapshot', str(stage), '--gate', '--allow-fast'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(missing_idx_allow_fast.returncode, 3)

    def test_redteam_p1_excel_full_verify_custom_vocab_and_fast_filename(self):
        snap = self.root / 'snap_p1'
        html = (
            '<main><h1>Dr. Euler Vocab</h1><p class="job">Professor</p>'
            '<p>His research focuses on algebraic topology.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/euler', html, ['main', 'h1', '.job'], detail=True)
        custom_vocab = self.root / 'custom_3col.csv'
        custom_vocab.write_text('编号,专业方向,备注\n01,拓扑学,纯数学方向\n02,应用统计,统计方向\n', encoding='utf-8-sig')
        roster = {
            'school': 'Vocab University',
            'standard': '2.0',
            'revision_tag': '自定义试跑',
            'scope': 'Math Dept',
            'failures': '无',
            'coverage': [['Math', 'https://example.edu/euler', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_e',
                'name': 'Euler Vocab',
                'type': '教师',
                'unit': 'Faculty of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/euler',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/euler',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster, custom_vocab)['p_e']
        write(snap / 'decision.json', {
            'p_e': {
                'token': pkt['token'],
                'author': 'single-ai',
                'items': [{
                    'label': '拓扑学',
                    'level': '高',
                    'focus': '本人研究',
                    'kind': '本人研究陈述',
                    'source': 0,
                    'role': '本人',
                    'time': '当前',
                    'object': '代数拓扑',
                    'contribution': '研究代数拓扑理论',
                    'topic': '代数拓扑',
                    'reason': '个人页明确研究代数拓扑',
                    'quote': 'His research focuses on algebraic topology.',
                    'limit': '无明显局限',
                    'result': '通过',
                }],
            }
        })

        stage = self.root / 'stage_p1'
        deliver(snap, stage, vocab=custom_vocab, fast=True)

        # P1-6: custom revision_tag under --fast MUST still include 初判候选
        csv_path = next(stage.glob('*.csv'))
        self.assertIn('自定义试跑_初判候选_', csv_path.name)

        # P1-5: 3-column custom vocab keeps original 备注 in col C and puts COUNTIF(B2) in col D
        xlsx_path = csv_path.with_suffix('.xlsx')
        wb = load_workbook(xlsx_path, data_only=False)
        try:
            ws_tags = wb['学科分类']
            self.assertEqual([ws_tags.cell(1, c).value for c in range(1, 5)], ['编号', '专业方向', '备注', '人数（多标签分别计）'])
            self.assertEqual(ws_tags.cell(2, 3).value, '纯数学方向')
            self.assertIn(',B2)', ws_tags.cell(2, 4).value)
        finally:
            wb.close()

        # Verify passes before tampering
        verify(snap, stage, vocab=custom_vocab, fast=True)

        # P1-4a: Tamper 汇总 B2 from formula to 999 -> verify MUST fail!
        wb = load_workbook(xlsx_path)
        wb['汇总']['B2'] = 999
        wb.save(xlsx_path)
        wb.close()
        with self.assertRaisesRegex(ValidationError, '汇总'):
            verify(snap, stage, vocab=custom_vocab, fast=True)

        # P1-4b: Restore via fresh export, then delete 待核查清单 sheet -> verify MUST fail!
        stage2 = self.root / 'stage_p1_del'
        deliver(snap, stage2, vocab=custom_vocab, fast=True)
        xlsx_path2 = next(stage2.glob('*.xlsx'))
        wb2 = load_workbook(xlsx_path2)
        del wb2['待核查清单']
        wb2.save(xlsx_path2)
        wb2.close()
        with self.assertRaisesRegex(ValidationError, '工作表缺失'):
            verify(snap, stage2, vocab=custom_vocab, fast=True)

    def test_redteam_p1_supplement_auto_detects_empty_ai_decision_without_manual_gap(self):
        from supplement import plan_from_roster
        snap = self.root / 'snap_sup'
        html = (
            '<div class="card"><h3><a href="https://example.edu/no-research">Noel Blank</a></h3>'
            '<p class="role">Assistant Professor</p></div>'
        )
        meta = _collect_local(snap, 'https://example.edu/dir', html, ['.card', 'h3', '.role'], detail=False)
        roster = {
            'school': 'Sup University',
            'standard': '2.0',
            'scope': 'Dept',
            'failures': '无',
            'coverage': [['Dept', 'https://example.edu/dir', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_noel',
                'name': 'Noel Blank',
                'type': '教师',
                'unit': 'Faculty of Arts',
                'identity': '目录页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/dir',
                'next': '补查详情页',
                # Deliberately NO gaps["学科方向"] in roster!
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '目录页块 0'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_noel']
        # AI primary decision is empty []
        write(snap / 'decision.json', {
            'p_noel': {'token': pkt['token'], 'author': 'primary-a', 'items': []},
        })
        history = RequestHistory(snap / 'index.jsonl')
        plan, candidates = plan_from_roster(snap, roster, history)
        self.assertIn('p_noel', plan)
        self.assertIn('为空', plan['p_noel']['reason'])
        self.assertEqual(candidates['p_noel'], ['https://example.edu/no-research'])

    def test_redteam_p0_manual_short_passages_cannot_bypass_context_or_greenlight(self):
        from review import expanded_quote_contexts, needs_double_review

        snap = self.root / 'snap_manual_passage'
        html = (
            '<main><h1>Dr. Clara Historian</h1><p class="job">Associate Professor</p>'
            '<p>She teaches a course on distributed protocols. '
            'Her research focuses on medieval history.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/clara-manual', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Manual Passage University',
            'standard': '2.0',
            'scope': 'History Dept',
            'failures': '无',
            'coverage': [['History', 'https://example.edu/clara-manual', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_clara',
                'name': 'Clara Historian',
                'type': '教师',
                'unit': 'Faculty of Arts',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/clara-manual',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/clara-manual',
                'next': '复核语境',
                'gaps': {'邮箱': '未公开', '学科方向': '待核查'},
                'sources': [{
                    'file': meta['file'],
                    'block': 0,
                    'match': '详情页',
                    'passages': ['distributed protocols', 'Her research focuses on medieval history.'],
                }],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_clara']
        self.assertTrue(pkt['evidence'][0]['manual_passages'])

        short_decision = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [{
                'label': '计算机科学',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '分布式协议',
                'contribution': '研究分布式协议',
                'topic': '分布式协议',
                'reason': '误把授课短片段当研究',
                'quote': 'distributed protocols',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        self.assertTrue(needs_double_review(pkt, short_decision, {'计算机科学', '历史学'}))
        acc, pend = classify(pkt, short_decision, None, {'计算机科学', '历史学'})
        self.assertEqual(acc, [])
        self.assertTrue(pend)

        acc_fast, pend_fast = classify(pkt, short_decision, None, {'计算机科学', '历史学'}, fast=True)
        self.assertEqual(acc_fast, [])
        self.assertTrue(any('职称、院系和授课不能单独证明研究' in p for p in pend_fast))

        # Synthetic manual_passages without extracted_passages still falls back to full text
        synthetic_ev = {
            'text': 'She teaches a course on distributed protocols. Her research focuses on medieval history.',
            'passages': ['distributed protocols'],
            'manual_passages': True,
        }
        self.assertEqual(
            expanded_quote_contexts(synthetic_ev, 'distributed protocols'),
            ['She teaches a course on distributed protocols.'],
        )

        # Legitimate full-sentence research quote under manual_passages still passes greenlight
        true_decision = {
            'token': pkt['token'],
            'author': 'primary-a',
            'items': [{
                'label': '历史学',
                'level': '高',
                'focus': '本人研究',
                'kind': '本人研究陈述',
                'source': 0,
                'role': '本人',
                'time': '当前',
                'object': '中世纪历史',
                'contribution': '研究中世纪历史',
                'topic': '中世纪历史',
                'reason': '个人页明确聚焦中世纪历史',
                'quote': 'Her research focuses on medieval history.',
                'limit': '无明显局限',
                'result': '通过',
            }],
        }
        self.assertFalse(needs_double_review(pkt, true_decision, {'计算机科学', '历史学'}))

    def test_redteam_p0_empty_cards_and_zero_tag_missing_artifacts_blocked_by_gate(self):
        snap = self.root / 'snap_empty_cards'
        html = (
            '<main><h1>Dr. Ada Gate</h1><p class="job">Professor</p>'
            '<p>Her research focuses on compiler algorithms and algebraic topology.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/ada-gate', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Empty Card University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/ada-gate', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_ada',
                'name': 'Ada Gate',
                'type': '教师',
                'unit': 'School of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/ada-gate',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/ada-gate',
                'next': '复核',
                'gaps': {'邮箱': '未公开', '学科方向': '待核查'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_ada']
        write(snap / 'decision.json', {
            'p_ada': {
                'token': pkt['token'],
                'author': 'primary-a',
                'items': [
                    {
                        'label': '计算机科学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                        'source': 0, 'role': '本人', 'time': '当前', 'object': '编译器算法',
                        'contribution': '研究编译器算法', 'topic': '编译器算法', 'reason': '研究编译器算法',
                        'quote': 'Her research focuses on compiler algorithms and algebraic topology.',
                        'limit': '无明显局限', 'result': '通过',
                    },
                    {
                        'label': '数学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                        'source': 0, 'role': '本人', 'time': '当前', 'object': '代数拓扑',
                        'contribution': '研究代数拓扑', 'topic': '代数拓扑', 'reason': '研究代数拓扑',
                        'quote': 'Her research focuses on compiler algorithms and algebraic topology.',
                        'limit': '无明显局限', 'result': '通过',
                    },
                ],
            }
        })
        stage_multi = self.root / 'stage_multi_empty_cards'
        deliver(snap, stage_multi)
        csv_multi = next(stage_multi.glob('*.csv'))

        # Tamper cards.json to empty {} -> --gate --strict-review MUST fail (exit 3)
        (stage_multi / 'cards.json').write_text('{}', encoding='utf-8')
        empty_cards_res = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_multi),
             '--snapshot', str(stage_multi), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(empty_cards_res.returncode, 3)

        # Tamper cards.json to malformed object without decision -> MUST fail (exit 3)
        (stage_multi / 'cards.json').write_text('{"p_ada": {}}', encoding='utf-8')
        malformed_res = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_multi),
             '--snapshot', str(stage_multi), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(malformed_res.returncode, 3)

        # All-blank CSV (0 tags, with unresolved person)
        (snap / 'decision.json').write_text(json.dumps({
            'p_ada': {'token': pkt['token'], 'author': 'primary-a', 'items': []},
        }, ensure_ascii=False), encoding='utf-8')
        stage_blank = self.root / 'stage_blank_unresolved'
        deliver(snap, stage_blank)
        csv_blank = next(stage_blank.glob('*.csv'))

        # Without --snapshot -> MUST fail (exit 3)
        no_snap_blank = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_blank), '--gate'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(no_snap_blank.returncode, 3)

        # Delete cards.json and label_reviews.json -> MUST fail (exit 3)
        (stage_blank / 'cards.json').unlink()
        (stage_blank / 'label_reviews.json').unlink()
        missing_both = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_blank),
             '--snapshot', str(stage_blank), '--gate'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(missing_both.returncode, 3)

        # Legitimate 0-tag batch (double-blind both empty, 0 unresolved) MUST pass --gate
        write(snap / 'review.json', {
            'p_ada': {'token': pkt['token'], 'author': 'reviewer-b', 'items': []},
        })
        stage_blank_ok = self.root / 'stage_blank_clean'
        deliver(snap, stage_blank_ok)
        csv_blank_ok = next(stage_blank_ok.glob('*.csv'))
        clean_blank_gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_blank_ok),
             '--snapshot', str(stage_blank_ok), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(clean_blank_gate.returncode, 0, clean_blank_gate.stdout + clean_blank_gate.stderr)

    def test_redteam_p0_double_blind_wrong_person_in_label_reviews_blocked_by_gate(self):
        snap = self.root / 'snap_wrong_person'
        html = (
            '<main><h1>Dr. Alan Double</h1><p class="job">Professor</p>'
            '<p>His research focuses on compiler verification and formal logic.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/alan-double', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Double Blind University',
            'standard': '2.0',
            'scope': 'CS Dept',
            'failures': '无',
            'coverage': [['CS', 'https://example.edu/alan-double', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_alan',
                'name': 'Alan Double',
                'type': '教师',
                'unit': 'School of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/alan-double',
                'first': '2026-12-30',
                'checked': '2026-12-30',
                'channels': 'https://example.edu/alan-double',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_alan']
        items = [
            {
                'label': '计算机科学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                'source': 0, 'role': '本人', 'time': '当前', 'object': '编译器验证',
                'contribution': '研究编译器验证方法', 'topic': '编译器验证', 'reason': '明确研究编译器验证',
                'quote': 'His research focuses on compiler verification and formal logic.',
                'limit': '无明显局限', 'result': '通过', 'context': '独立核验编译器验证贡献',
            },
            {
                'label': '数学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                'source': 0, 'role': '本人', 'time': '当前', 'object': '形式逻辑',
                'contribution': '研究形式逻辑理论', 'topic': '形式逻辑', 'reason': '明确研究形式逻辑',
                'quote': 'His research focuses on compiler verification and formal logic.',
                'limit': '无明显局限', 'result': '通过', 'context': '独立核验形式逻辑贡献',
            },
        ]
        write(snap / 'decision.json', {'p_alan': {'token': pkt['token'], 'author': 'primary-a', 'items': items}})
        write(snap / 'review.json', {'p_alan': {'token': pkt['token'], 'author': 'reviewer-b', 'items': items}})
        stage = self.root / 'stage_db_ok'
        deliver(snap, stage, strict_review=True)
        csv_path = next(stage.glob('*.csv'))

        ok_gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path),
             '--snapshot', str(stage), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(ok_gate.returncode, 0, ok_gate.stdout + ok_gate.stderr)

        # Tamper person key on one double-blind review index record to a nonexistent person
        idx_path = stage / 'label_reviews.json'
        reviews = json.loads(idx_path.read_text(encoding='utf-8'))
        reviews[0]['person'] = 'ghost_person'
        idx_path.write_text(json.dumps(reviews, ensure_ascii=False, indent=2), encoding='utf-8')

        bad_gate = subprocess.run(
            [sys.executable, str(ROOT / 'work/scholar_audit.py'), str(csv_path),
             '--snapshot', str(stage), '--gate', '--strict-review'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_gate.returncode, 3)
        report = json.loads(bad_gate.stdout)
        self.assertEqual(report['快照检查']['逐标签复核']['无效索引条数'], 1)
        self.assertEqual(report['快照检查']['逐标签复核']['未匹配或重复项'], 1)

    def test_redteam_p1_verify_previous_checks_changes_sheet_integrity(self):
        snap = self.root / 'snap_rev_changes'
        html = (
            '<main><h1>Dr. Emmy Rev</h1><p class="job">Professor</p>'
            '<p>Her research focuses on abstract algebra.</p></main>'
        )
        meta = _collect_local(snap, 'https://example.edu/emmy-rev', html, ['main', 'h1', '.job'], detail=True)
        roster = {
            'school': 'Revision University',
            'standard': '2.0',
            'scope': 'Math Dept',
            'failures': '无',
            'coverage': [['Math', 'https://example.edu/emmy-rev', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_emmy',
                'name': 'Emmy Rev',
                'type': '教师',
                'unit': 'Faculty of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/emmy-rev',
                'first': '2026-12-29',
                'checked': '2026-12-29',
                'channels': 'https://example.edu/emmy-rev',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'notes': '初版',
                'sources': [{'file': meta['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap / 'roster.json', roster)
        pkt = packets(snap, roster)['p_emmy']
        dec = {
            'p_emmy': {
                'token': pkt['token'],
                'author': 'primary-a',
                'items': [{
                    'label': '数学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                    'source': 0, 'role': '本人', 'time': '当前', 'object': '抽象代数',
                    'contribution': '研究抽象代数理论', 'topic': '抽象代数', 'reason': '个人页明确研究抽象代数',
                    'quote': 'Her research focuses on abstract algebra.',
                    'limit': '无明显局限', 'result': '通过',
                }],
            }
        }
        write(snap / 'decision.json', dec)
        stage1 = self.root / 'stage_rev_v1'
        deliver(snap, stage1)

        # Create revision updating notes with roster.changes metadata
        roster['people'][0]['notes'] = '修订说明'
        roster['changes'] = {'p_emmy': ['补充备注', 'https://example.edu/emmy-rev', '2026-12-30']}
        (snap / 'roster.json').write_text(json.dumps(roster, ensure_ascii=False, indent=2), encoding='utf-8')
        pkt2 = packets(snap, roster)['p_emmy']
        dec['p_emmy']['token'] = pkt2['token']
        (snap / 'decision.json').write_text(json.dumps(dec, ensure_ascii=False, indent=2), encoding='utf-8')

        stage2 = self.root / 'stage_rev_v2'
        deliver(snap, stage2, previous=stage1)
        xlsx2 = next(stage2.glob('*.xlsx'))

        # Clean CLI --verify --previous passes
        ok_cli = subprocess.run(
            [sys.executable, str(ROOT / 'deliver.py'), str(snap), str(stage2),
             '--verify', '--previous', str(stage1)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(ok_cli.returncode, 0, ok_cli.stdout + ok_cli.stderr)

        # Tamper 新值 in 本次变更 -> BOTH verify(..., previous=stage1) and verify(...) MUST fail
        wb = load_workbook(xlsx2)
        wb['本次变更']['E2'] = '篡改后的新值'
        wb.save(xlsx2)
        wb.close()
        with self.assertRaises(ValidationError):
            verify(snap, stage2, previous=stage1)
        with self.assertRaises(ValidationError):
            verify(snap, stage2)

        # Delete entire 本次变更 sheet -> --verify --previous MUST fail
        stage3 = self.root / 'stage_rev_v3'
        deliver(snap, stage3, previous=stage1)
        xlsx3 = next(stage3.glob('*.xlsx'))
        wb3 = load_workbook(xlsx3)
        del wb3['本次变更']
        wb3.save(xlsx3)
        wb3.close()
        bad_cli = subprocess.run(
            [sys.executable, str(ROOT / 'deliver.py'), str(snap), str(stage3),
             '--verify', '--previous', str(stage1)],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(bad_cli.returncode, 0)

    def test_redteam_p1_supplement_with_old_stage_respects_current_empty_and_new_people(self):
        from supplement import plan_from_roster

        snap_old = self.root / 'snap_sup_old'
        html = (
            '<main><h1>Dr. Noel Reclass</h1><p class="job">Professor</p>'
            '<p>His research focuses on algebraic geometry.</p></main>'
        )
        meta_old = _collect_local(snap_old, 'https://example.edu/noel-old', html, ['main', 'h1', '.job'], detail=True)
        roster_old = {
            'school': 'Sup Stage University',
            'standard': '2.0',
            'scope': 'Math Dept',
            'failures': '无',
            'coverage': [['Math', 'https://example.edu/noel-old', '已提取', 1, '无', '无']],
            'people': [{
                'key': 'p_noel',
                'name': 'Noel Reclass',
                'type': '教师',
                'unit': 'Faculty of Science',
                'identity': '官方页核实',
                'email': '',
                'email_status': '已读页面未公开',
                'home': 'https://example.edu/noel-old',
                'first': '2026-12-29',
                'checked': '2026-12-29',
                'channels': 'https://example.edu/noel-old',
                'next': '无',
                'gaps': {'邮箱': '未公开'},
                'sources': [{'file': meta_old['file'], 'block': 0, 'match': '详情页'}],
            }],
        }
        write(snap_old / 'roster.json', roster_old)
        pkt_old = packets(snap_old, roster_old)['p_noel']
        write(snap_old / 'decision.json', {
            'p_noel': {
                'token': pkt_old['token'],
                'author': 'primary-a',
                'items': [{
                    'label': '数学', 'level': '高', 'focus': '本人研究', 'kind': '本人研究陈述',
                    'source': 0, 'role': '本人', 'time': '当前', 'object': '代数几何',
                    'contribution': '研究代数几何理论', 'topic': '代数几何', 'reason': '研究代数几何',
                    'quote': 'His research focuses on algebraic geometry.',
                    'limit': '无明显局限', 'result': '通过',
                }],
            }
        })
        old_stage = self.root / 'stage_sup_old'
        deliver(snap_old, old_stage)

        # New batch: p_noel now has empty AI decision, and p_new is newly added without decision
        snap_new = self.root / 'snap_sup_new'
        html_dir = (
            '<div class="card"><h3><a href="https://example.edu/noel-new">Noel Reclass</a></h3>'
            '<p class="role">Professor</p></div>'
            '<div class="card"><h3><a href="https://example.edu/new-person">New Scholar</a></h3>'
            '<p class="role">Assistant Professor</p></div>'
        )
        meta_new = _collect_local(snap_new, 'https://example.edu/dir-new', html_dir, ['.card', 'h3', '.role'], detail=False)
        roster_new = {
            'school': 'Sup Stage University',
            'standard': '2.0',
            'scope': 'Math Dept',
            'failures': '无',
            'coverage': [['Math', 'https://example.edu/dir-new', '已提取', 2, '无', '无']],
            'people': [
                {
                    'key': 'p_noel', 'name': 'Noel Reclass', 'type': '教师', 'unit': 'Faculty of Science',
                    'identity': '目录页核实', 'email': '', 'email_status': '已读页面未公开',
                    'first': '2026-12-30', 'checked': '2026-12-30', 'channels': 'https://example.edu/dir-new',
                    'next': '补查详情页', 'gaps': {'邮箱': '未公开'},
                    'sources': [{'file': meta_new['file'], 'block': 0, 'match': '目录页块 0'}],
                },
                {
                    'key': 'p_new', 'name': 'New Scholar', 'type': '教师', 'unit': 'Faculty of Science',
                    'identity': '目录页核实', 'email': '', 'email_status': '已读页面未公开',
                    'first': '2026-12-30', 'checked': '2026-12-30', 'channels': 'https://example.edu/dir-new',
                    'next': '补查详情页', 'gaps': {'邮箱': '未公开'},
                    'sources': [{'file': meta_new['file'], 'block': 1, 'match': '目录页块 1'}],
                },
            ],
        }
        write(snap_new / 'roster.json', roster_new)
        pkts_new = packets(snap_new, roster_new)
        write(snap_new / 'decision.json', {
            'p_noel': {'token': pkts_new['p_noel']['token'], 'author': 'primary-a', 'items': []},
        })
        history = RequestHistory(snap_new / 'index.jsonl')
        plan, candidates = plan_from_roster(snap_new, roster_new, history, stage=old_stage)
        self.assertIn('p_noel', plan)
        self.assertIn('为空', plan['p_noel']['reason'])
        self.assertIn('p_new', plan)
        self.assertEqual(candidates['p_noel'], ['https://example.edu/noel-new'])
        self.assertEqual(candidates['p_new'], ['https://example.edu/new-person'])

        # Missing cards.json in --stage should error explicitly
        with self.assertRaises(ValidationError):
            plan_from_roster(snap_new, roster_new, history, stage=self.root / 'nonexistent_stage')

    def test_bracketed_obfuscated_email_extraction_and_false_positive_guards(self):
        from collect import text_emails

        self.assertEqual(text_emails('Email: {alice} @example.edu'), ['alice@example.edu'])
        self.assertEqual(text_emails('Contact: {alice.smith}@cs.example.edu.'), ['alice.smith@cs.example.edu'])
        self.assertEqual(text_emails('Mail: [bob] @ cs.example.edu'), ['bob@cs.example.edu'])
        self.assertEqual(text_emails('Mail: {carol} [at] cs [dot] example [dot] edu'), ['carol@cs.example.edu'])
        self.assertEqual(text_emails('Mail: dave @ {example.edu}'), ['dave@example.edu'])
        self.assertEqual(text_emails('Mail: ({eve} @ {cs.example.edu})'), ['eve@cs.example.edu'])

        # False-positive guards: plain prose with spaces around @, mismatched brackets, multi-user brace lists, assets
        self.assertEqual(text_emails('Seminar @ cs.example.edu on Friday'), [])
        self.assertEqual(text_emails('Broken: {alice] @example.edu'), [])
        self.assertEqual(text_emails('Authors: {alice, bob} @example.edu'), [])
        self.assertEqual(text_emails('Icon: {logo}@example.png'), [])

        # End-to-end HTML extraction on a detail page
        html = (
            '<main><h1>Dr. Alice Bracket</h1><p class="job">Professor</p>'
            '<p>Email: {alice} @example.edu</p>'
            '<p>Her research focuses on distributed databases.</p></main>'
        )
        res = extract(html, 'https://example.edu/alice', re.compile(''), ['main', 'h1', '.job'], detail=True)
        self.assertEqual(res['people'][0]['mailto'], ['alice@example.edu'])

    def test_doctor_readiness_check(self):
        report = doctor.check_environment()
        self.assertTrue(report['ok'])
        self.assertGreaterEqual(report['vocab_labels'], 100)
        self.assertTrue(report['openpyxl_ok'])


if __name__ == '__main__':
    unittest.main()
