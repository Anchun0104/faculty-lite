"""Create a new local delivery directory. Recheck the evidence on every export."""
import argparse
import csv
import json
import re
import sys
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from review import (
    ORDER_PENDING,
    ValidationError,
    classify,
    load,
    packets,
    quote_in_text,
    require,
    resolve_strict_mode,
    write,
)
from work.scholar_audit import RULES, VOCAB, audit, columns, digest, read_table

GENERIC_TITLES = {'faculty', 'academic staff', 'research staff', 'staff', 'academic personnel', 'people'}
CHANGES_HEADER = ['人员键', '学校', '字段', '旧值', '新值', '原因', '证据 URL', '变更日期']


def resolve_title(person, sources):
    if 'title' in person:
        chosen = (person['title'] or '').strip()
        if chosen:
            parts = [s.strip() for s in re.split(r'[；/]', chosen) if s.strip()]
            require(parts and all(any(quote_in_text(part, f"{e['title']} {e['text']}") for e in sources)
                                  for part in parts), '核定职称在本人证据中无依据')
        return chosen
    primary = sources[0]['title']
    if primary and primary.strip().casefold() not in GENERIC_TITLES:
        return primary
    return next((e['title'] for e in sources[1:]
                 if e['title'] and e['title'].strip().casefold() not in GENERIC_TITLES), primary)


def change_meta(roster, key, field):
    records = roster.get('changes')
    require(isinstance(records, dict) and key in records, f'人员 {key} 字段 {field} 变更缺少 roster.changes 记录')
    entry = records[key]
    if isinstance(entry, dict):
        entry = entry.get(field, entry.get('*'))
    require(isinstance(entry, list) and len(entry) == 3 and all(isinstance(v, str) for v in entry),
            f'人员 {key} 字段 {field} 变更记录格式须为 [原因, 证据URL, 变更日期]')
    return entry


def assemble(root, vocab, fast=False, strict_review=False):
    roster = load(root/'roster.json')
    effective_strict = resolve_strict_mode(root, roster, strict_review)
    require(not (fast and effective_strict), '严格双盲模式（--strict-review / review_policy.json）与单会话快速模式（--fast）不能同时使用')
    batch = packets(root,roster,vocab)
    table = read_table(vocab)
    labels = {r[table[0].index('专业方向')] for r in table[1:]}
    first = load(root/'decision.json')
    second = load(root/'review.json') if (root/'review.json').exists() else {}
    require(batch and set(first)==set(batch) and isinstance(second, dict) and set(second)<=set(batch),
            '冻结名册与判定不一致')

    def rulings(name):
        path = root/name
        records = load(path) if path.exists() else {}
        require(isinstance(records,dict) and records.keys()<=batch.keys() and
                all(isinstance(v,dict) for v in records.values()), '裁决与名册不符')
        return records

    orders = rulings('order.json')
    judgments = rulings('adjudication.json')
    rows, reviews, issues, cards = [], [], [], {}
    for i,p in enumerate(roster['people'],2):
        key = p['key']
        packet = batch[key]
        sources = packet['evidence']
        entry = sources[0]
        actual_title = resolve_title(p, sources)
        peer = second.get(key)
        items, pending = classify(packet,first[key],peer,labels,orders.get(key),judgments.get(key),
                                  fast=fast,strict_greenlight=effective_strict)
        card = (dict(packet=packet,decision=first[key],review=peer,pending=pending)
                if peer is not None else dict(packet=packet,decision=first[key],pending=pending))
        if fast and peer is None:
            card['mode'] = 'fast_candidate'
        if effective_strict:
            card['review_mode'] = 'strict'
        if key in judgments:
            card['adjudication'] = judgments[key]
        if p.get('identity_pending'):
            pending.append('身份待核 '+p['identity_pending'])
            items = []
        if pending:
            card['unresolved'] = pending.copy()
        if key in orders:
            card['order'] = orders[key]
        if any(issue.endswith(ORDER_PENDING) for issue in pending):
            card['unranked'] = sorted(v['label'] for v in items)
            items = []
        basis, urls = [], []
        if peer is not None:
            review_ref = 'review.json#'+key
        elif fast:
            review_ref = 'fast_single_pass#'+key
        else:
            review_ref = 'tiered_greenlight#'+key
        for v in items:
            e = sources[v['source']]
            url = e['source_url']
            urls.append(url)
            reason = v['reason']
            if v['level']=='低':
                reason = '推断，'+reason.removeprefix('推断')+'，'+v['limit']
                pending.append(v['label']+' 低置信度，'+v['limit'])
            require(not re.search('[｜\r\n]',reason), '短理由不能分行或包含分隔符')
            basis.append('｜'.join([v['label'],v['level'],reason]))
            reviews.append(dict(row=i,person=key,label=v['label'],level=v['level'],
                                decision='decision.json#'+key,review=review_ref,
                                evidence=e['sha256'],locator=f"{url} block {e['block']}",result='通过'))
            if key in judgments and v['label'] in judgments[key]['items']:
                reviews[-1]['adjudication'] = 'adjudication.json#'+key
        email = p.get('email','')
        email_url = next((e['source_url'] for e in sources
                          if email and email.casefold() in {m.casefold() for m in e['mailto']}),'')
        level = min((v['level'] for v in items),key=['低','中','高'].index,default='待核查')
        gaps = p.get('gaps', {})
        for field,missing in [('邮箱',not email),('职称',not actual_title),
                              ('学科方向',not items and 'unranked' not in card and 'unresolved' not in card)]:
            if missing:
                if field == '学科方向' and field not in gaps and key in judgments:
                    rejected = [f"{t}（{d['reason']}）" for t, d in judgments[key]['items'].items()
                                if d.get('result') == '拒绝']
                    if rejected:
                        pending.append('学科方向 独立裁决拒绝全部候选：' + '；'.join(rejected))
                        continue
                require(field in gaps, f'人员 {key} 缺少 gaps[{field}] 说明')
                pending.append(field+' '+gaps[field])
        if actual_title and actual_title.strip().casefold() in GENERIC_TITLES and '职称' in gaps:
            pending.append('职称 '+gaps['职称'])
        for issue in pending:
            issues.append([key,p['name'],issue,p['channels'],p['checked'],p['next']])
        if pending:
            require(p['channels'].strip() and p['next'].strip(),'缺补查记录')
        for field in ('first','checked'):
            date.fromisoformat(p[field])
        require(p['first']<=p['checked'], '核查日期异常')
        faculty = '' if p['unit'].strip().casefold()==roster['school'].strip().casefold() else p['unit']
        row = [p['name'],actual_title,p['type'],roster['school'],faculty,p.get('department',''),
               p.get('campus',''),email,email_url,'官方明确公开' if email else p['email_status'],
               p.get('home',''),'；'.join(dict.fromkeys(v['topic'] for v in items)),
               '；'.join(v['label'] for v in items),'\n'.join(basis),level,'\n'.join(dict.fromkeys(urls)),
               p.get('id',''),entry['source_url'],p['first'],p['checked'],p.get('notes','')]
        rows.append(row)
        cards[key] = dict(card,row=row)
    return rows,reviews,issues,cards,roster,table


def safe(rows):
    for row in rows:
        for value in row:
            if isinstance(value,str):
                require(len(value)<=32767 and not value.lstrip().startswith(('=','+','-','@')), '公式风险或单元格过长')


def _normalize_sheet_rows(raw_rows, width):
    out = []
    for r in raw_rows:
        vals = ['' if v is None else v for v in r]
        if len(vals) < width:
            vals.extend([''] * (width - len(vals)))
        out.append(vals[:width])
    return out


def build_workbook_spec(rows, issues, roster, table, vocab, changes=None, fast=False):
    from openpyxl.utils import get_column_letter

    label_col_idx = table[0].index('专业方向') + 1
    label_col_letter = get_column_letter(label_col_idx)
    count_col_idx = len(table[0]) + 1
    tag_widths = [
        24 if j == label_col_idx else (64 if j == 2 and len(table[0]) == 2 else 28)
        for j in range(1, len(table[0]) + 1)
    ] + [24]
    tag_formulas = [
        f'=COUNTIF(学者信息!M:M,{label_col_letter}{i})+COUNTIF(学者信息!M:M,{label_col_letter}{i}&"；*")'
        f'+COUNTIF(学者信息!M:M,"*；"&{label_col_letter}{i})+COUNTIF(学者信息!M:M,"*；"&{label_col_letter}{i}&"；*")'
        for i in range(2, len(table) + 1)
    ]
    tag_expected = [list(r) + [f] for r, f in zip(table[1:], tag_formulas)]

    classify_note = (
        '单会话快速模式（初判候选版，已过单判原文与语境硬门槛，未经独立双盲复核）'
        if fast else '按主线逐项复核，完整依据见本地证据卡'
    )
    rules_rows = [
        ['学校', roster['school']],
        ['官方入口', rows[0][17]],
        ['规则 SHA256', digest(RULES)],
        ['词表 SHA256', digest(vocab)],
        ['收录', '核实当前教学或研究职责'],
        ['邮箱', '本人公开地址'],
        ['分类', classify_note],
        ['日期', '首次采集及实际核查日期'],
        ['范围', roster['scope']],
    ]

    bound = max(10000, len(rows) + 1000)
    high_mid_formula = (
        f'IF(B2=0,0,SUMPRODUCT(--((ISNUMBER(FIND("｜高｜",学者信息!N2:N{bound}))'
        f'+ISNUMBER(FIND("｜中｜",学者信息!N2:N{bound})))>0))/B2)'
    )
    metrics = {
        '人数': 'COUNTA(学者信息!A:A)-1',
        '邮箱完整率': 'IF(B2=0,0,(COUNTA(学者信息!H:H)-1)/B2)',
        '方向非空率': 'IF(B2=0,0,(COUNTA(学者信息!M:M)-1)/B2)',
        '至少一项高中置信度': high_mid_formula,
        **{v: f'COUNTIF(学者信息!O:O,"{v}")' for v in ('高', '中', '低', '待核查')},
        '90%目标人数': 'ROUNDUP(B2*0.9,0)',
    }
    boundary_note = (
        '单会话快速模式（初判候选版），未经独立双盲复核，不得作为正式验收交付'
        if fast else '非空率不代表有效填充率，须另核语义及覆盖'
    )
    summary_static = [
        ['待核查人数（导出时）', len({r[0] for r in issues})],
        ['访问失败情况', roster['failures']],
        ['验收边界', boundary_note],
    ]
    summary_expected = [[name, '=' + formula] for name, formula in metrics.items()] + summary_static

    spec = [
        dict(name='学者信息', header=columns(), data=rows, expected=rows,
             widths=[24, 32, 14, 32, 28, 28, 15, 32, 40, 18, 40, 44, 24, 50, 14, 40, 22, 40, 14, 14, 32]),
        dict(name='学科分类', header=table[0] + ['人数（多标签分别计）'], data=table[1:], expected=tag_expected,
             widths=tag_widths, formulas={(i, count_col_idx): f for i, f in enumerate(tag_formulas, 2)}),
        dict(name='覆盖说明', header=['单位', '入口', '状态', '数量', '排除范围', '缺口'],
             data=roster['coverage'], expected=roster['coverage'], widths=[24, 48, 24, 14, 32, 40]),
        dict(name='待核查清单', header=['人员键', '姓名', '问题及原因', '已查渠道及线索', '核查日', '下一步'],
             data=issues or [['', '无记录']], expected=issues or [['', '无记录']], widths=[20, 22, 44, 42, 16, 32]),
        dict(name='来源与规则', header=['项目', '说明'], data=rules_rows, expected=rules_rows, widths=[22, 75]),
        dict(name='汇总', header=['指标', '值'],
             data=[[name] for name in metrics] + summary_static, expected=summary_expected,
             widths=[30, 48],
             formulas={(i, 2): '=' + formula for i, formula in enumerate(metrics.values(), 2)},
             percent_rows={3, 4, 5}),
    ]
    if changes is not None:
        change_rows = changes or [['无变更']]
        spec.append(dict(name='本次变更', header=CHANGES_HEADER, data=change_rows,
                         expected=change_rows, widths=[22, 30, 20, 42, 42, 36, 48, 18]))
    return spec


def compute_changes(previous, cards, roster):
    old = load(previous / 'cards.json')
    require(isinstance(old, dict) and all(isinstance(c, dict) and isinstance(c.get('row'), list)
            and len(c['row']) == 21 for c in old.values()), '基线证据卡异常')
    require(all(c['row'][3] == roster['school'] for c in old.values()), '基线学校不符')
    changes = []
    for key in sorted(set(old) | set(cards)):
        before = old[key]['row'] if key in old else [''] * 21
        after = cards[key]['row'] if key in cards else [''] * 21
        for field, a, b in zip(columns(), before, after, strict=True):
            if a != b:
                changes.append([key, roster['school'], field, a, b, *change_meta(roster, key, field)])
    return changes


def verify_workbook(path, spec, allow_extra_changes=False, cards=None, roster=None):
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=False)
    try:
        expected_names = [s['name'] for s in spec]
        actual_names = list(book.sheetnames)
        if allow_extra_changes and '本次变更' in actual_names and '本次变更' not in expected_names:
            require(actual_names == expected_names + ['本次变更'], '工作簿工作表缺失或顺序异常')
            change_rows = _normalize_sheet_rows(book['本次变更'].values, len(CHANGES_HEADER))
            require(bool(change_rows) and change_rows[0] == CHANGES_HEADER,
                    '本次变更工作表表头异常')
            data_rows = change_rows[1:]
            require(bool(data_rows), '本次变更工作表缺少记录')
            no_change_row = ['无变更'] + [''] * (len(CHANGES_HEADER) - 1)
            if data_rows != [no_change_row]:
                col_index = {name: idx for idx, name in enumerate(columns())}
                seen_pairs = set()
                for row in data_rows:
                    key, school, field, old_val, new_val, reason, ev_url, chg_date = row
                    require(isinstance(key, str) and key.strip() and field in col_index,
                            '本次变更工作表存在非法人员键或字段名')
                    pair = (key, field)
                    require(pair not in seen_pairs, '本次变更工作表存在重复字段变更记录')
                    seen_pairs.add(pair)
                    require(old_val != new_val, '本次变更工作表存在无实际差异记录')
                    if roster is not None:
                        require(school == roster['school'], '本次变更工作表学校与当前名册不符')
                        require([reason, ev_url, chg_date] == change_meta(roster, key, field),
                                '本次变更工作表变更说明与 roster.changes 不一致')
                    if cards is not None:
                        expected_new = cards[key]['row'][col_index[field]] if key in cards else ''
                        require(new_val == expected_new,
                                f'本次变更工作表 {key} 字段 {field} 的新值与当前主表不一致')
        else:
            require(actual_names == expected_names, '工作簿工作表缺失或顺序异常')
        for s in spec:
            width = len(s['header'])
            actual = _normalize_sheet_rows(book[s['name']].values, width)
            expected = _normalize_sheet_rows([s['header'], *s['expected']], width)
            require(actual == expected, f"工作簿工作表 {s['name']} 与原始证据或公式不一致")
    finally:
        book.close()


def workbook(path, rows, issues, roster, table, vocab, changes, fast=False):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    spec = build_workbook_spec(rows, issues, roster, table, vocab, changes=changes, fast=fast)
    book = Workbook()
    book.remove(book.active)

    for s in spec:
        ws = book.create_sheet(s['name'])
        safe(s['data'])
        ws.append(s['header'])
        for row in s['data']:
            ws.append(row)
        for (r_idx, c_idx), formula in s.get('formulas', {}).items():
            ws.cell(r_idx, c_idx, formula)
        for r_idx in s.get('percent_rows', ()):
            ws.cell(r_idx, 2).number_format = '0.00%'
        for row in ws:
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical='top')
                if c.row == 1:
                    c.fill = PatternFill('solid', fgColor='164460')
                    c.font = Font(color='FFFFFF', bold=True)
                elif isinstance(c.value, str) and re.fullmatch(r'https?://\S+', c.value):
                    c.hyperlink = c.value
                    c.style = 'Hyperlink'
        for j, width in enumerate(s['widths'], 1):
            ws.column_dimensions[get_column_letter(j)].width = width
        ws.freeze_panes = 'B2'
        ws.auto_filter.ref = ws.dimensions

    book.save(path)
    verify_workbook(path, spec, allow_extra_changes=False)


def verify(root, out, vocab=VOCAB, previous=None, fast=False, strict_review=False):
    rows,reviews,issues,cards,roster,table = assemble(root,vocab,fast=fast,strict_review=strict_review)
    effective_strict = resolve_strict_mode(root, roster, strict_review)
    require(not any('unranked' in card for card in cards.values()), '尚有排序待裁决，禁止发布')
    csvs = [p for p in out.glob('*.csv') if p.with_suffix('.xlsx').is_file()] or list(out.glob('*.csv'))
    require(len(csvs) == 1, '输出目录主表 CSV 不唯一或缺失')
    path = csvs[0]
    require(load(out/'cards.json')==cards, '证据卡不一致')
    require(read_table(path)==[columns(),*rows], '主表与原始证据不一致')
    signature=digest(path)
    require(load(out/'label_reviews.json')==[dict(r,csv_sha256=signature) for r in reviews], '索引不一致')
    changes = compute_changes(previous, cards, roster) if previous else None
    spec = build_workbook_spec(rows, issues, roster, table, vocab, changes=changes, fast=fast)
    verify_workbook(path.with_suffix('.xlsx'), spec, allow_extra_changes=(previous is None),
                    cards=cards, roster=roster)
    return dict(rows=len(rows),labels=len(reviews),pending=len(issues),
                unresolved=sum('unresolved' in c for c in cards.values()),
                mode='fast_candidate' if fast else ('strict' if effective_strict else 'standard'))


def deliver(root, out, vocab=VOCAB, previous=None, fast=False, strict_review=False):
    start=perf_counter()
    rows,reviews,issues,cards,roster,table = assemble(root,vocab,fast=fast,strict_review=strict_review)
    effective_strict = resolve_strict_mode(root, roster, strict_review)
    safe(rows)
    changes = compute_changes(previous, cards, roster) if previous else None
    if previous:
        base_tag = roster.get('revision_tag','学科复核').strip() or '学科复核'
        rev_tag = base_tag + ('_初判候选_' if fast and '初判候选' not in base_tag else '_')
    elif fast:
        custom_tag = roster.get('revision_tag','').strip()
        if not custom_tag:
            rev_tag = '初判候选_'
        elif '初判候选' in custom_tag:
            rev_tag = custom_tag + '_'
        else:
            rev_tag = custom_tag + '_初判候选_'
    else:
        custom_tag = roster.get('revision_tag','').strip()
        rev_tag = (custom_tag + '_') if custom_tag else ''
    suffix = ('_' + roster['version_suffix'].strip().lstrip('_')) if roster.get('version_suffix','').strip() else ''
    name=roster['school']+'_学者信息库_'+rev_tag+date.today().isoformat()+suffix
    require(not re.search(r'[\\/:*?"<>|]',name),'学校名包含非法路径字符')
    out.parent.mkdir(parents=True,exist_ok=True)
    require(not out.exists(),'输出目录已存在')
    with TemporaryDirectory(dir=out.parent) as tmp:
        stage=Path(tmp)/'result'
        stage.mkdir()
        path=stage/(name+'.csv')
        with path.open('x',encoding='utf-8-sig',newline='') as f:
            csv.writer(f).writerows([columns(),*rows])
        require(read_table(path)==[columns(),*rows],'CSV 回读不一致')
        signature=digest(path)
        write(stage/'label_reviews.json',[dict(r,csv_sha256=signature) for r in reviews])
        write(stage/'cards.json',cards)
        report=audit(path,vocab,stage,True,strict_review=effective_strict)
        check=report['快照检查']['逐标签复核']
        require(not check['未匹配或重复项'] and not check['无效索引条数'] and
                not any(report[k]['标签数'] for k in ('仅岗位依据','仅单位线索')), '复核索引或依据异常')
        blocking=set(report['异常线索'])-{'职称空白或泛称'}
        require(not blocking, '主表异常 '+str(blocking))
        workbook(path.with_suffix('.xlsx'),rows,issues,roster,table,vocab,changes,fast=fast)
        report['导出秒']=perf_counter()-start
        report['模式']='fast_candidate' if fast else ('strict' if effective_strict else 'standard')
        write(stage/'audit.json',report)
        stage.rename(out)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('out',type=Path)
    parser.add_argument('--verify',action='store_true')
    parser.add_argument('--fast',action='store_true',help='单会话快速模式：导出/核验初判候选版（未经独立双盲复核，文件名与汇总显式标注）')
    parser.add_argument('--strict-review',action='store_true',help='按最严双盲模式导出/核验（所有多方向强制独立双盲，与 --fast 互斥）')
    parser.add_argument('--previous',type=Path)
    parser.add_argument('--vocab',type=Path,default=VOCAB)
    args=parser.parse_args()
    try:
        if args.verify:
            check=verify(args.root,args.out,args.vocab,previous=args.previous,
                         fast=args.fast,strict_review=args.strict_review)
            print(check)
            raise SystemExit(3 if check['unresolved'] else 0)
        result=deliver(args.root,args.out,args.vocab,args.previous,fast=args.fast,strict_review=args.strict_review)
        print(json.dumps({k:result[k] for k in ('模式','数据行','标签项','非空占比','异常线索','重复线索')},ensure_ascii=False))
    except (ValidationError, ValueError, FileExistsError, FileNotFoundError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        raise SystemExit(2)
