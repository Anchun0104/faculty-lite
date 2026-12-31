"""Plan the next reviewed source per person and reuse the shared collection index."""
import argparse
import json
import re
from pathlib import Path
from types import SimpleNamespace

from collect import RequestHistory, link, run, sha
from review import load, matches_person_name, require, write


RESULTS = {'充分','不足','低置信','冲突','身份待核','不可用'}


def next_sources(people, history, attempted=()):
    if isinstance(history,dict):
        entries = history
        history = RequestHistory()
        for url,meta in entries.items():
            history.add({**meta,'url':url})
    pending, rows = {}, {}
    for key, person in people.items():
        require(key.strip() and person['reason'].strip(),'缺人员键或补查原因')
        items = person['sources']
        require(all(type(s['tier']) is int and 1<=s['tier']<=5 for s in items),'来源级别异常')
        trail = rows[key] = dict(reason=person['reason'],status='尚未完成',sources=[])
        conflict = person['reason']=='冲突'
        identity = person['reason']=='身份待核'
        sufficient = review_needed = False
        eligible, seen, inspected = [], {}, set()
        for source in sorted(items,key=lambda s:s['tier']):
            url, tier, channel, match = (source[k] for k in ('url','tier','channel','match'))
            require(link('',url)==url and channel.strip() and match.strip(),'缺已核查来源、渠道或本人绑定依据')
            if url in seen:
                require(seen[url]==source,'同一人员的重复来源有冲突')
                continue
            seen[url]=source
            meta = history.entries.get(url,{})
            access = history.access(url)
            progress = access
            if meta.get('file') and meta.get('state')!='访问受限':
                progress = {'待检查正文':'已取页面，正文待核','正文为空':'正文为空',
                            '边界待核':'身份待核','已提取':'已获得正文待判定'}.get(meta['state'],meta['state'])
            elif url in history.cache and not meta.get('restriction'):
                progress = '解析待修' if meta.get('state')=='解析失败' else '已存原页待解析'
            elif tier==1 and not meta:
                progress = '既有材料缺失'
            task = {**source,'snapshot':meta.get('file'),'date':meta.get('fetched_at'),
                    'access':meta.get('state','尚未请求'),'http_status':meta.get('status'),
                    'progress':progress,'attempts':history.attempts[url]}
            task.update({k:meta[k] for k in ('reason','error','redirect','until','attempted_at') if k in meta})
            trail['sources'].append(task)
            decision = source.get('assessment')
            if decision is not None:
                require(decision['result'] in RESULTS and decision['by'].strip() and decision['reason'].strip(),
                        '缺实际补查判断或原因')
                if decision['result']!='不可用':
                    require(meta.get('file') and meta['file']==decision.get('file')
                            and type(decision.get('block')) is int
                            and 0<=decision['block']<meta['people'],'补查判断须绑定当前本人块')
                outcome = decision['result']
                task['progress']={'充分':'证据充分','不足':'证据不足'}.get(outcome,outcome)
                conflict = outcome=='冲突' or (conflict and (outcome=='不可用' or decision.get('resolved_conflict') is not True))
                identity = outcome=='身份待核' or (identity and (outcome=='不可用' or decision.get('resolved_identity') is not True))
                sufficient |= outcome=='充分'
                if outcome=='不足':
                    inspected.add(channel)
                continue
            if progress in ('已获得正文待判定','已取页面，正文待核'):
                review_needed=True
            if (tier>1 and url not in attempted and progress in
                    ('可以继续访问','可重试失败','已存原页待解析')):
                config = (tuple(source.get('template',())),source.get('body'),source.get('detail',True))
                eligible.append((progress=='可重试失败',url,config))
        trail['unresolved']=[s for s,present in (('存在冲突',conflict),('身份待核',identity)) if present]
        if sufficient and not trail['unresolved']:
            trail['status']='候选证据充分'
        elif (person.get('scope_complete') is True and not trail['unresolved'] and len(inspected)>=2
              and all(task['progress']=='证据不足' for task in trail['sources'])):
            trail['status']='适用渠道已查完'
        elif eligible and not review_needed:
            _,url,config = min(eligible,key=lambda item:item[0])
            require(url not in pending or pending[url]==config,'同页模板冲突，须先核定')
            pending[url]=config
    return rows,pending


def _stage_card_gap(card):
    if not isinstance(card, dict):
        return ''
    if card.get('unresolved'):
        return '；'.join(str(x) for x in card['unresolved'])
    if card.get('unranked'):
        return '存在排序待裁决方向，须完成排序裁决或补查'
    row = card.get('row') or []
    tags = (row[12] if len(row) > 12 else '').strip()
    level = (row[14] if len(row) > 14 else '').strip()
    if not tags:
        return '学科方向为空，须补查本人研究证据'
    if level == '低':
        return '存在低置信度学科方向，须补查更强研究证据'
    return ''


def _inferred_subject_gaps(folder, roster, vocab=None, stage=None):
    from review import ValidationError, classify, packets, resolve_strict_mode
    from work.scholar_audit import VOCAB, read_table

    inferred = {}
    stage_cards = None
    if stage is not None:
        cards_path = stage / 'cards.json'
        require(cards_path.is_file(), '阶段目录缺少 cards.json')
        stage_cards = load(cards_path)
        require(isinstance(stage_cards, dict), '阶段目录 cards.json 格式异常')

    dec_path = folder / 'decision.json'
    if not dec_path.is_file():
        if stage_cards is not None:
            for person in roster.get('people', []):
                key = person['key']
                if person.get('identity_pending'):
                    inferred[key] = '身份待核 ' + str(person['identity_pending'])
                elif key not in stage_cards:
                    inferred[key] = '阶段证据卡未覆盖该人员，须核查并补查'
                else:
                    gap = _stage_card_gap(stage_cards[key])
                    if gap:
                        inferred[key] = gap
        return inferred

    first = load(dec_path)
    if not isinstance(first, dict):
        return inferred
    second = load(folder / 'review.json') if (folder / 'review.json').is_file() else {}
    judgments = load(folder / 'adjudication.json') if (folder / 'adjudication.json').is_file() else {}
    orders = load(folder / 'order.json') if (folder / 'order.json').is_file() else {}
    vocab_path = vocab or VOCAB
    strict_mode = resolve_strict_mode(folder, roster)

    batch = None
    labels = None
    try:
        batch = packets(folder, roster, vocab_path)
        table = read_table(vocab_path)
        labels = {r[table[0].index('专业方向')] for r in table[1:]}
    except (ValidationError, ValueError, KeyError):
        batch = None

    for person in roster.get('people', []):
        key = person['key']
        if person.get('identity_pending'):
            inferred[key] = '身份待核 ' + str(person['identity_pending'])
            continue
        rec = first.get(key)
        if not isinstance(rec, dict):
            inferred[key] = '尚未完成学科方向初判，须核查并补查'
            continue
        raw_items = rec.get('items')
        if isinstance(raw_items, list) and not raw_items and key not in judgments:
            inferred[key] = 'AI初判学科方向为空，须补查本人研究证据'
            continue
        if batch is not None and key in batch:
            try:
                items, pending = classify(
                    batch[key], rec, second.get(key), labels,
                    orders.get(key), judgments.get(key), strict_greenlight=strict_mode,
                )
            except ValidationError as exc:
                inferred[key] = f'分类校验未通过（{exc}），须补查或复核'
                continue
            if pending:
                inferred[key] = '；'.join(pending)
                continue
            if not items:
                inferred[key] = '分类结果为空，须补查本人研究证据'
                continue
            if any(v.get('level') == '低' for v in items):
                inferred[key] = '存在低置信度学科方向，须补查更强研究证据'
                continue
        elif isinstance(raw_items, list) and any(isinstance(v, dict) and v.get('level') == '低' for v in raw_items):
            inferred[key] = 'AI初判存在低置信度学科方向，须补查更强研究证据'
            continue

        if stage_cards is not None and key in stage_cards and batch is not None and key in batch:
            stage_card = stage_cards[key]
            if (isinstance(stage_card, dict)
                    and isinstance(stage_card.get('packet'), dict)
                    and stage_card['packet'].get('token') == batch[key]['token']
                    and stage_card.get('decision') == rec
                    and stage_card.get('review') == second.get(key)
                    and stage_card.get('adjudication') == judgments.get(key)
                    and stage_card.get('order') == orders.get(key)):
                gap = _stage_card_gap(stage_card)
                if gap:
                    inferred[key] = gap
    return inferred


def plan_from_roster(folder, roster, history, vocab=None, stage=None):
    inferred_gaps = _inferred_subject_gaps(folder, roster, vocab=vocab, stage=stage)
    plan, bodies, suggestions = {}, {}, {}
    for person in roster['people']:
        key = person['key']
        reason = (person.get('gaps', {}).get('学科方向') or inferred_gaps.get(key) or '').strip()
        if not reason:
            continue
        sources = {}
        known_urls = set()
        candidates = suggestions[key] = []
        for source in person['sources']:
            file = source['file']
            require(file in history.files and re.fullmatch(r'[0-9a-f]{64}\.json',file),'未登记解析快照')
            if file not in bodies:
                data = (folder/file).read_bytes()
                require(sha(data)+'.json'==file,'解析快照异常')
                bodies[file] = json.loads(data)
            page = bodies[file]
            block = source['block']
            require(type(block) is int and 0<=block<len(page['people']),'人员块越界')
            row = page['people'][block]
            require(matches_person_name(person, source, row['name']) and row['state']=='候选','本人归属待核')
            meta = history.files[file]
            url = meta['url']
            final_url = meta.get('final_url') or url
            require(page['url']==url and page['sha256']==meta['sha256'],'解析快照与索引不符')
            known_urls.update((url, final_url))
            sources[final_url] = dict(url=final_url,tier=1,channel='既有快照',match=source['match'])
            if row['url'] and row['url'] not in (url, final_url):
                candidates.append(row['url'])
        suggestions[key] = list(dict.fromkeys(u for u in candidates if u not in known_urls))
        plan[key] = dict(reason=reason,sources=list(sources.values()))
    return plan,suggestions


def fetch_rounds(folder, plan, history, delay, workers=1):
    attempted=set()
    while True:
        rows,pending=next_sources(plan,history,attempted)
        if not pending:
            break
        groups={}
        for url,(template,body,detail) in pending.items():
            groups.setdefault((template,body,detail),[]).append(url)
        for (template,body,detail),urls in groups.items():
            run(SimpleNamespace(out=folder,html=None,encoding='utf-8-sig',match=re.compile(''),
                                template=list(template) if template else None,body_selector=body,
                                detail=detail,offline=False,delay=delay,workers=workers,
                                max_host_403=history.max_host_403),urls,history)
            attempted.update(urls)
    return next_sources(plan,history)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    parser.add_argument('plan',type=Path)
    parser.add_argument('report',type=Path)
    parser.add_argument('--roster',action='store_true',help='从名册与已核准人员块（自动结合 decision/review/adjudication 或 --stage）生成补查方案及待核入口')
    parser.add_argument('--stage',type=Path,help='配合 --roster 指定已导出阶段目录，从 cards.json 自动识别空白、未决及低置信度学者')
    parser.add_argument('--vocab',type=Path,help='配合 --roster 指定自定义词表路径')
    parser.add_argument('--fetch',action='store_true',help='仅请求方案中已核查许可的下一来源')
    parser.add_argument('--delay',type=float,default=1)
    parser.add_argument('--workers',type=int,default=1,help='跨不同域名并发抓取线程数（同域名始终串行限速）')
    parser.add_argument('--max-host-403',type=int,default=3,help='已正常响应过的域名连续 401/403 达到该次数才熔断整站')
    args=parser.parse_args()
    if not 1<=args.delay<float('inf'):
        parser.error('--delay must be at least one second')
    if not 1<=args.workers<=8:
        parser.error('--workers must be between 1 and 8')
    if args.max_host_403 < 1:
        parser.error('--max-host-403 must be at least 1')
    if args.report.exists():
        parser.error('请使用新的报告文件')
    if args.roster and args.fetch:
        parser.error('名册发现的入口须先核准')
    history=RequestHistory(args.folder/'index.jsonl',max_host_403=args.max_host_403)
    try:
        plan=load(args.plan)
        if args.roster:
            plan,candidates=plan_from_roster(args.folder,plan,history,vocab=args.vocab,stage=args.stage)
            write(args.report,dict(plan=plan,candidates=candidates))
            raise SystemExit(0)
        rows,pending=fetch_rounds(args.folder,plan,history,args.delay,args.workers) if args.fetch else next_sources(plan,history)
        write(args.report,dict(people=rows,next_urls=list(pending)))
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        import sys
        print(f'错误：{exc}', file=sys.stderr)
        raise SystemExit(2)
