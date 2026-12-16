"""Build blind packets and join two independent assessments to verified local sources."""
import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from collect import extract, sha
from work.scholar_audit import RULES, VOCAB, digest, context_review


def require(ok, message):
    if not ok:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def fingerprint(obj):
    return sha(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode())


def write(path, obj):
    with path.open('x', encoding='utf8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def packets(folder, roster, vocab=VOCAB):
    index = {}
    for line in (folder/'index.jsonl').read_text(encoding='utf-8-sig').splitlines():
        item = json.loads(line)
        if item.get('file'):
            index[item['file']] = item

    @lru_cache(maxsize=None)
    def page(file):
        require(file in index, '未登记快照')
        meta = index[file]
        require(re.fullmatch(r'[0-9a-f]{64}\.json',file),'解析快照异常')
        data=(folder/file).read_bytes()
        require(sha(data)+'.json'==file,'解析快照异常')
        saved=json.loads(data.decode('utf-8-sig'))
        require(all(saved.get(k)==meta.get(k) for k in ('url','final_url','sha256','template','encoding',
                                                        'detail','source_format','body_selector')), '索引与快照不符')
        path = (folder/meta['input']).resolve()
        require(path.is_relative_to(folder.resolve()), '快照路径越界')
        raw = path.read_bytes()
        require(sha(raw)==meta['sha256'], '原页哈希异常')
        data = extract(raw.decode(meta['encoding']),meta['final_url'],re.compile(''),meta['template'],
                       meta.get('detail',False),meta.get('source_format','html'),meta.get('body_selector'))
        require(data['people']==saved['people'],'解析版本不符，请重跑缓存')
        return meta, data['people']

    version = [digest(RULES),digest(vocab),digest(Path(__file__).with_name('collect.py')),
               digest(Path(__file__)),digest(RULES.parent/'work/scholar_audit.py'),roster['standard']]
    require(roster['standard'] and roster['school'].strip(), '缺判定版本或学校')
    used = defaultdict(dict)
    result = {}
    for person in roster['people']:
        used['names'].setdefault(person['name'].casefold(),[]).append(person)
    for group in used['names'].values():
        if len(group)>1:
            require(all(p.get('distinct','').strip() for p in group),'同名待核，缺区分依据')
    for person in roster['people']:
        key = person['key']
        require(key.strip() and key not in result and person['identity'].strip(), '身份键或核对依据异常')
        evidence = []
        for source in person['sources']:
            meta, blocks = page(source['file'])
            i = source['block']
            require(type(i) is int and 0<=i<len(blocks), '人员块越界')
            block = blocks[i]
            require(block['state']=='候选' and block['name']==person['name'], '姓名不符或多人块')
            require(source['match'].strip(), '缺本人关联')
            url = meta['final_url']
            location = (url,meta['sha256'],i)
            require(location not in used['block'], '人员块重复归属')
            used['block'][location] = key
            evidence.append(dict(source_url=url,sha256=meta['sha256'],fetched=meta['fetched_at'],
                                 match=source['match'],**block))
            if 'passages' in source:
                spans=source['passages']
                require(isinstance(spans,list) and spans and all(
                    isinstance(s,str) and s.strip() and s in block['text'] for s in spans),
                    '所选证据段无法定位')
                evidence[-1]['passages']=spans
                evidence[-1]['manual_passages']=True
        if len(evidence)>1:
            require(all(e['match'].strip() for e in evidence), '多档案未核实')
        require(evidence and person['type'].strip() and person['unit'].strip(), '缺身份信息')
        email, home = person.get('email',''), person.get('home','')
        if email:
            require(any(email in e['mailto'] for e in evidence), '邮箱不在本人块')
        if home:
            require(any(home==e['source_url'] for e in evidence[1:]),
                    '缺本人详情页')
        for field, value in [('email',email),('home',home),('id',person.get('id',''))]:
            if value:
                require(value.casefold() not in used[field], '跨人冲突 '+field)
                used[field][value.casefold()] = key
        result[key] = dict(key=key,school=roster['school'],name=person['name'],evidence=evidence,
                           token=fingerprint([version,roster['school'],person,evidence]))
    return result


def sentence_context(text, quote):
    boundaries = [0]
    for boundary in re.finditer(r'(?<=[.!?])\s+(?=[A-Z0-9])|(?<=[。！？])\s*',text):
        end = boundary.start()
        if re.search(r'(?:\b(?:Dr|Prof|Mr|Ms|Mrs|St|Jr|Sr|vs|etc|al|Fig|No)|\b[A-Z]|\b(?:[A-Z][a-z]?\.)+[A-Z][a-z]?)\.$',
                     text[max(0,end-24):end]):
            continue
        boundaries.append(boundary.end())
    boundaries.append(len(text))
    for match in re.finditer(re.escape(quote),text):
        left = max(p for p in boundaries if p<=match.start())
        right = min(p for p in boundaries if p>=match.end())
        yield text[left:right].strip()


def compact(packet):
    texts, sources = [], []
    for i,e in enumerate(packet['evidence']):
        spans = e.get('passages',[])
        if e.get('manual_passages'):
            spans = [s for quote in spans for s in sentence_context(e['text'],quote)]
        else:
            spans = spans[:3]
        if not spans:
            spans = [e['text']]
        indices=[]
        for span in dict.fromkeys(spans):
            if span not in texts:
                texts.append(span)
            indices.append(texts.index(span))
        sources.append([i,indices,e['source_url'],e['block']])
    return dict(token=packet['token'],name=packet['name'],school=packet['school'],
                texts=texts,sources=sources)


ORDER_PENDING = '，须裁决排序'


def order_conflict(left, right):
    if left and right and left[0]!=right[0]:
        return '主方向分歧'
    if [t for t in left if t in right]!=[t for t in right if t in left]:
        return '次方向分歧'
    return ''


def classify(packet, first, second, labels, ruling=None, adjudication=None):
    accepted, pending = [], []
    sides = []
    for side,record in zip(('初判','复核'),(first,second)):
        require(record['token']==packet['token'] and record['author'].strip(), '身份、证据或版本已变化')
        items = record['items']
        require(isinstance(items,list) and len(items)<=3, '标签数量异常')
        tags = [v.get('label') if isinstance(v,dict) else None for v in items]
        valid = {}
        for i,tag in enumerate(tags):
            if not isinstance(tag,str) or tag not in labels or tags.count(tag)>1:
                pending.append(f'{side}第{i+1}项标签无效或重复')
            else:
                valid[tag] = items[i]
        sides.append(valid)
    require(first['author'].strip().casefold()!=second['author'].strip().casefold(), '不能自审')
    proposed,other = sides
    order_issue = order_conflict(list(proposed),list(other))
    decisions = {}
    inputs = [first,second]
    authors = {r['author'].strip().casefold() for r in inputs}
    if adjudication is not None:
        judge = adjudication['author'].strip().casefold()
        decisions = adjudication['items']
        require(judge and judge not in authors and adjudication['token']==fingerprint([packet,*inputs])
                and isinstance(decisions,dict) and decisions and decisions.keys()<=labels,
                '逐项裁决无效或已过期')
        inputs.append(adjudication)
    contributions = defaultdict(set)
    candidates = proposed | other
    for label,d in decisions.items():
        require(d['result'] in ('通过','拒绝','补证') and d['reason'].strip(), '缺裁决结论或理由')
        if label not in candidates or 'discovery' in d:
            discovery = d['discovery']
            author = discovery['author'].strip().casefold()
            require(author and author not in authors and author!=judge and discovery['item']['label']==label
                    and d['discovery_token']==fingerprint(discovery),
                    '新增方向须独立提出并复核')
            candidates[label] = discovery['item']
    for label in candidates:
        d = decisions.get(label)
        if d and d['result']!='通过':
            if d['result']=='补证':
                pending.append(label+' 补证 '+d['reason'])
            continue
        try:
            if d:
                valid = d['valid']
                require(isinstance(valid,list) and valid and len(set(valid))==len(valid)
                        and set(valid)<=({'discovery'} if 'discovery' in d
                                         else {'decision','review'}), '须指定独立验真的来源')
                sources = {'decision':proposed,'review':other,'discovery':candidates}
                require(all(label in sources[n] for n in valid), '裁决引用了未提出该项的一方')
                checks = [(name,sources[name][label]) for name in valid]
                item = dict(checks[0][1],level=d['level'],reason=d['reason'])
                if d['level']=='低':
                    require(d.get('limit','').strip(), '须说明裁决推断局限')
                if 'limit' in d:
                    item['limit'] = d['limit']
                checks.append(('final',item))
            else:
                require(label in proposed, '初判缺失')
                require(label in other, '复核缺失')
                item,peer = proposed[label],other[label]
                require(peer['level']==item['level'], '等级不一致或无效')
                require(item['source']==peer['source'], '证据来源不同，须裁决')
                checks = [('decision',item),('review',peer)]
            claims = []
            risks = set()
            for i,check in checks:
                require(check['level'] in ('高','中','低'), '等级无效')
                require(check['result']=='通过' and check['kind'] in ('本人研究陈述','个人研究字段','本人项目','连续成果'),
                        '证据资格待核')
                require(all(check[k].strip() for k in ('role','topic','reason','quote','limit','time')), '缺复核信息')
                n = check['source']
                require(type(n) is int and 0<=n<len(packet['evidence']), '来源越界')
                e = packet['evidence'][n]
                require(check['quote'] in e['text'], '本人块内无原文')
                require(check.get('focus')=='本人研究', '工具、背景或本人贡献待核')
                require(isinstance(check.get('object'),str) and check['object'].strip(), '缺研究对象')
                require(isinstance(check.get('contribution'),str), '缺研究贡献')
                claim = ' '.join(check['contribution'].casefold().split()).strip(' .。!！')
                require(claim and claim not in contributions[i], '缺独立研究贡献或与前项重复')
                claims.append((i,claim))
                scope = candidates if d else (proposed if i=='decision' else other)
                risks.update(context_review(scope,label,check['quote']))
                if label!=next(iter(scope)) and any(
                        t!=label and v.get('source')==n and isinstance(v.get('quote'),str)
                        and v['quote'].strip() and (v['quote'] in check['quote'] or check['quote'] in v['quote'])
                        for t,v in scope.items()):
                    risks.add('摘录重叠，须区分每项贡献')
                if check['kind']=='连续成果':
                    works=check['works']
                    require(len({w['id'] for w in works})>=2 and len({w['title'] for w in works})>=2,'未核实独立成果')
                    for work in works:
                        require(all(str(work[k]).strip() for k in ('id','title','year','role','type')),'成果信息不足')
                        j=work['source']
                        require(type(j) is int and 0<=j<len(packet['evidence']) and
                                work['title'] in packet['evidence'][j]['text'],'成果题名无法定位')
                if check['kind'] in ('本人项目','连续成果'):
                    require(check['level']!='高' and check['details'].strip(), '项目或成果需另核角色与连续性')
                if check['level']=='低':
                    require(check['limit'] not in ('无','无局限','无明显局限'), '缺推断限制')
            if risks:
                require(all(isinstance(v.get('context'),str) and v['context'].strip()
                            for _,v in checks), '需语境复核：'+'、'.join(sorted(risks)))
            final = claims[-1][1] if d else claims[0][1]
            require(final not in contributions['final'], '与已通过贡献重复')
            for i,claim in claims:
                contributions[i].add(claim)
            contributions['final'].add(final)
            accepted.append(item)
        except (KeyError,ValueError,TypeError,AttributeError) as exc:
            pending.append(label+' '+str(exc))
    require(len(accepted)<=3, '裁决保留项超过三项')
    kept = [v['label'] for v in accepted]
    if accepted and any(not r['items'] or not isinstance(r['items'][0],dict)
                        or r['items'][0].get('label')!=kept[0] for r in (first,second)):
        order_issue = order_issue or '原主方向未通过'
    if decisions and len(kept)>1 and (kept!=list(proposed) or kept!=list(other)):
        order_issue = order_issue or '保留集合变化'
    if decisions and ruling is not None and len(kept)>1:
        order_issue = order_issue or '独立裁决更正排序'
    if decisions and not accepted and not pending:
        order_issue = ''
    if ruling is not None:
        require(not pending, '逐项未决不能裁决排序')
        by_label = {v['label']:v for v in accepted}
        require(order_issue and accepted and ruling.get('token')==fingerprint(inputs)
                and all(isinstance(ruling.get(k),str) and ruling[k].strip() for k in ('author','reason'))
                and ruling['author'].strip().casefold() not in authors
                and isinstance(ruling.get('labels'),list) and len(ruling['labels'])==len(by_label)
                and all(t in ruling['labels'] for t in by_label),
                '排序裁决无效或已过期')
        accepted = [by_label[t] for t in ruling['labels']]
    elif order_issue:
        pending.insert(0,order_issue+(ORDER_PENDING if accepted else '，无共同通过项'))
    return accepted,pending


def reuse(batch, cards, approved, labels):
    reused = {}
    for key,packet in batch.items():
        card = cards.get(key)
        if (not card or card['packet'] != packet or card['pending']
                or 'unranked' in card or 'unresolved' in card):
            continue
        if approved.get(key) != fingerprint(card):
            continue
        items,pending = classify(packet,card['decision'],card['review'],labels,card.get('order'),card.get('adjudication'))
        if items and not pending and all(v['level']!='低' for v in items):
            reused[key] = {k:card[k] for k in ('decision','review','adjudication','order') if k in card}
    return reused


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    parser.add_argument('--vocab',type=Path,default=VOCAB)
    parser.add_argument('--compact',action='store_true')
    parser.add_argument('--reuse',type=Path,help='已独立验收的阶段目录，含 approved.json')
    args=parser.parse_args()
    root=args.folder
    batch=packets(root,load(root/'roster.json'),args.vocab)
    if args.reuse:
        from work.scholar_audit import read_table
        table=read_table(args.vocab)
        labels={r[table[0].index('专业方向')] for r in table[1:]}
        reused=reuse(batch,load(args.reuse/'cards.json'),load(args.reuse/'approved.json'),labels)
        write(root/'reused.json',reused)
        batch={k:p for k,p in batch.items() if k not in reused}
    write(root/'blind.json',{k:compact(p) for k,p in batch.items()} if args.compact else batch)
    print(len(batch))
