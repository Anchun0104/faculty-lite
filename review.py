"""Build blind packets and join two independent assessments to verified local sources."""
import json
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import date
from functools import lru_cache
from pathlib import Path

from collect import extract, sha
from work.scholar_audit import RULES, VOCAB, digest, context_review


class ValidationError(ValueError):
    """Raised when evidence, roster, or assessment validation fails."""


def require(ok, message):
    if not ok:
        raise ValidationError(message)


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def fingerprint(obj):
    return sha(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode())


def write(path, obj):
    with path.open('x', encoding='utf8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


PREFIX_AFFIX_RE = re.compile(
    r'^(?:(?:prof\.?|professor|(?:associate|assistant|adjunct|visiting|emerit(?:us|a|i)|clinical|research|full|chair)\s+prof(?:essor|\.)?|'
    r'dr\.?|mr\.?|ms\.?|mrs\.?|miss|mx\.?|sir|dame|rev\.?|ir\.?|ing\.?)\s+)+',
    re.I,
)
UNAMBIGUOUS_SUFFIX_RE = re.compile(
    r'(?:[,\s]+(?:ph\.?\s*d\.?|d\.?\s*phil\.?|ed\.?\s*d\.?|m\.?\s*sc\.?|b\.?\s*sc\.?|'
    r'm\.?\s*b\.?\s*a\.?|f\.?\s*r\.?\s*s\.?|f\.?\s*b\.?\s*a\.?|f\.?\s*a\.?\s*a\.?|f\.?\s*r\.?\s*c\.?\s*p\.?|esq\.?))+$',
    re.I,
)
DOTTED_SUFFIX_RE = re.compile(
    r'(?:[,\s]+(?:m\.d\.?|j\.d\.?|m\.a\.?|b\.a\.?))+$',
    re.I,
)
COMMA_UPPER_SUFFIX_RE = re.compile(r',\s*(?:MD|JD|MA|BA)$')
CJK_SUFFIX_RE = re.compile(
    r'(?:[\s,，·]+|(?:(?<=[\u4e00-\u9fff])))(?:讲席教授|特聘教授|荣休教授|名誉教授|客座教授|兼职教授|副教授|助理教授|教授|副研究员|助理研究员|研究员|副教授|讲师|院士|博士)+$'
)
NON_RESEARCH_HINT = re.compile(
    r'\b(?:ph\.?d\.?|m\.?sc\.?|b\.?sc\.?|bachelor|master|doctoral|dissertation|thesis|teaches|teaching|courses?\s+(?:in|on)|'
    r'professor\s+of|department\s+of|school\s+of|faculty\s+of|team\s+(?:with|has)\s+expertise|award|prize|fellowship|'
    r'formerly|previously|prior\s+to|used\s+to|retired\s+from|administrator|curriculum|syllabus|'
    r'(?:using|uses?|used|apply(?:ing)?|applies|employ(?:s|ing)?)\s+(?:\w+\s+){0,3}(?:machine\s+learning|deep\s+learning|ai|python|matlab|software|tools?|methods?|techniques?)|'
    r'(?:machine\s+learning|deep\s+learning|ai|llm|data|software|simulation)[- ]based|'
    r'funded|grant|projects?|co-?author(?:ed)?|et\s+al\.|vol\.|pp\.)\b|'
    r'博士学位|硕士学位|学士学位|任教于|讲授课程|团队专长|获奖|资助项目|主持项目|参与项目|曾任|曾从事|此前|系统管理员|(?:利用|使用|运用)(?:机器学习|深度学习|人工智能|软件|工具)',
    re.I,
)
QUOTE_TRANSLATE = str.maketrans({
    '\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"',
    '\xa0': ' ', '\u200b': '', '\u00ad': '',
})


def strip_affixes(name):
    prev = None
    cur = ' '.join((name or '').split()).strip(' ,;')
    while cur and cur != prev:
        prev = cur
        cur = PREFIX_AFFIX_RE.sub('', cur).strip(' ,;')
        cur = UNAMBIGUOUS_SUFFIX_RE.sub('', cur).strip(' ,;')
        cur = DOTTED_SUFFIX_RE.sub('', cur).strip(' ,;')
        m = COMMA_UPPER_SUFFIX_RE.search(cur)
        if m:
            head = cur[:m.start()].strip()
            if head and not (len(head.split()) == 1 and head.isupper()):
                cur = head.strip(' ,;')
        cjk_stripped = CJK_SUFFIX_RE.sub('', cur).strip(' ,;，·')
        if cjk_stripped:
            cur = cjk_stripped
    return cur


def _name_tokens(name):
    folded = ''.join(ch for ch in unicodedata.normalize('NFKD', strip_affixes(name))
                     if not unicodedata.combining(ch))
    return set(re.findall(r'\w+', folded.casefold()))


def name_variants(name):
    cleaned = strip_affixes(name)
    variants = {' '.join(cleaned.casefold().split())}
    if cleaned.count(',') == 1:
        surname, given = [part.strip() for part in cleaned.split(',')]
        if surname and given:
            variants.add(' '.join(f'{given} {surname}'.casefold().split()))
    return {v for v in variants if v}


def matches_person_name(person, source, block_name):
    expected = source.get('raw_name') or person.get('raw_name')
    if expected:
        allowed = {expected} if isinstance(expected, str) else set(expected)
        if block_name not in allowed:
            return False
        p_tokens = _name_tokens(person['name'])
        b_tokens = _name_tokens(block_name)
        if not p_tokens or not b_tokens:
            return False
        if p_tokens <= b_tokens or b_tokens <= p_tokens:
            return True
        common = p_tokens & b_tokens
        if len(common) >= 2:
            return True
        if len(common) == 1:
            p_rest, b_rest = p_tokens - common, b_tokens - common
            return ((bool(p_rest) and all(len(t) == 1 and any(u.startswith(t) for u in b_rest) for t in p_rest))
                    or (bool(b_rest) and all(len(t) == 1 and any(u.startswith(t) for u in p_rest) for t in b_rest)))
        return False
    if block_name == person['name']:
        return True
    return bool(name_variants(person['name']) & name_variants(block_name))


def normalize_quote_text(text):
    return ' '.join((text or '').translate(QUOTE_TRANSLATE).split())


def quote_in_text(quote, text):
    if not isinstance(quote, str) or not quote.strip():
        return False
    if quote in text:
        return True
    norm_q = normalize_quote_text(quote)
    return bool(norm_q) and norm_q in normalize_quote_text(text)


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
        detail_urls = set()
        for idx, source in enumerate(person['sources']):
            meta, blocks = page(source['file'])
            i = source['block']
            require(type(i) is int and 0<=i<len(blocks), '人员块越界')
            block = blocks[i]
            require(block['state']=='候选' and matches_person_name(person, source, block['name']), '姓名不符或多人块')
            require(source['match'].strip(), '缺本人关联')
            url = meta['final_url']
            location = (url,meta['sha256'],i)
            require(location not in used['block'], '人员块重复归属')
            used['block'][location] = key
            if idx > 0 or meta.get('detail'):
                detail_urls.add(url)
            evidence.append(dict(source_url=url,sha256=meta['sha256'],fetched=meta['fetched_at'],
                                 match=source['match'],**block))
            if 'passages' in source:
                spans=source['passages']
                require(isinstance(spans,list) and spans and all(
                    isinstance(s,str) and s.strip() and s in block['text'] for s in spans),
                    '所选证据段无法定位')
                if evidence[-1].get('passages'):
                    evidence[-1]['extracted_passages'] = evidence[-1]['passages']
                evidence[-1]['passages']=spans
                evidence[-1]['manual_passages']=True
        if len(evidence)>1:
            require(all(e['match'].strip() for e in evidence), '多档案未核实')
        require(evidence and person['type'].strip() and person['unit'].strip(), '缺身份信息')
        email, home = person.get('email',''), person.get('home','')
        if email:
            require(any(email.casefold() in {m.casefold() for m in e['mailto']} for e in evidence), '邮箱不在本人块')
        if home:
            require(home in detail_urls, '缺本人详情页')
        for field, value in [('email',email),('home',home),('id',person.get('id',''))]:
            if value:
                require(value.casefold() not in used[field], '跨人冲突 '+field)
                used[field][value.casefold()] = key
        result[key] = dict(key=key,school=roster['school'],name=person['name'],evidence=evidence,
                           token=fingerprint([version,roster['school'],person,evidence]))
    return result


def sentence_boundaries(text):
    boundaries = [0]
    for boundary in re.finditer(r'(?<=[.!?])\s+(?=\S)|(?<=[。！？])\s*',text):
        end = boundary.start()
        if re.search(r'(?:\b(?:Dr|Prof|Mr|Ms|Mrs|St|Jr|Sr|vs|etc|al|Fig|No|Dept|Univ|e\.g|i\.e|E\.g|I\.e)|\b[A-Z]|\b(?:[A-Z][a-z]?\.)+[A-Z][a-z]?)\.$',
                     text[max(0,end-24):end]):
            continue
        boundaries.append(boundary.end())
    boundaries.append(len(text))
    return boundaries


def split_sentences(text):
    text = (text or '').strip()
    if not text:
        return []
    bounds = sentence_boundaries(text)
    return [s for a, b in zip(bounds, bounds[1:]) if (s := text[a:b].strip())]


POLICY_FILE = 'review_policy.json'


def save_review_policy(folder, mode):
    require(mode in ('strict', 'precision'), '复核模式须为 strict 或 precision')
    path = folder / POLICY_FILE
    tmp = folder / f'.{POLICY_FILE}.tmp'
    tmp.write_text(json.dumps({'mode': mode}, ensure_ascii=False, indent=2), encoding='utf8')
    tmp.replace(path)
    return path


def resolve_strict_mode(folder=None, roster=None, explicit=False):
    if explicit:
        return True
    if isinstance(roster, dict) and str(roster.get('review_mode', '')).strip().casefold() == 'strict':
        return True
    if folder is not None:
        policy_path = Path(folder) / POLICY_FILE
        if policy_path.is_file():
            policy = load(policy_path)
            if isinstance(policy, dict) and str(policy.get('mode', '')).strip().casefold() == 'strict':
                return True
    return False


def sentence_context(text, quote):
    boundaries = sentence_boundaries(text)
    for match in re.finditer(re.escape(quote),text):
        left = max(p for p in boundaries if p<=match.start())
        right = min(p for p in boundaries if p>=match.end())
        yield text[left:right].strip()


def _find_sentence_matches(text, quote):
    if not text or not quote:
        return []
    hits = list(dict.fromkeys(s for s in sentence_context(text, quote) if s))
    if hits:
        return hits
    norm_text = normalize_quote_text(text)
    norm_quote = normalize_quote_text(quote)
    if norm_quote and norm_quote in norm_text:
        return list(dict.fromkeys(s for s in sentence_context(norm_text, norm_quote) if s))
    return []


def expanded_quote_contexts(evidence_item, quote):
    """Recover full sentences containing quote from extracted paragraphs or full block text."""
    hits = []
    if isinstance(evidence_item, dict):
        candidate_passages = (
            evidence_item.get('extracted_passages')
            if evidence_item.get('manual_passages')
            else evidence_item.get('passages')
        ) or ()
        for p in candidate_passages:
            if isinstance(p, str) and quote_in_text(quote, p):
                hits.extend(_find_sentence_matches(p, quote))
        if not hits:
            text = evidence_item.get('text', '')
            if isinstance(text, str):
                hits.extend(_find_sentence_matches(text, quote))
    elif isinstance(evidence_item, str):
        hits.extend(_find_sentence_matches(evidence_item, quote))
    unique = list(dict.fromkeys(hits))
    return unique or ([quote] if isinstance(quote, str) and quote.strip() else [])


def packet_spans(packet):
    spans, seen = [], set()
    for i, e in enumerate(packet['evidence']):
        blocks = e.get('passages', [])
        if e.get('manual_passages'):
            blocks = [s for quote in blocks for s in sentence_context(e['text'], quote)]
        else:
            blocks = blocks[:3]
        if not blocks:
            blocks = [e['text']]
        for block in dict.fromkeys(blocks):
            for sent in split_sentences(block):
                if (i, sent) not in seen and quote_in_text(sent, e['text']):
                    seen.add((i, sent))
                    spans.append([i, sent])
    return spans


CJK_CHAR_RE = re.compile(r'[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]')


def _join_span_texts(parts, source_text=None):
    if len(parts) == 1:
        return parts[0]
    spaced = ' '.join(parts)
    if source_text is not None:
        if quote_in_text(spaced, source_text):
            return spaced
        tight = ''.join(parts)
        if quote_in_text(tight, source_text):
            return tight
        return spaced
    out = [parts[0]]
    for part in parts[1:]:
        prev_ch = out[-1][-1] if out[-1] else ''
        next_ch = part[0] if part else ''
        sep = '' if (CJK_CHAR_RE.match(prev_ch) and CJK_CHAR_RE.match(next_ch)) else ' '
        out.append(sep + part)
    return ''.join(out)


def expand_span_item(raw_item, spans, evidence=None):
    if not isinstance(raw_item, dict) or ('span' not in raw_item and 'spans' not in raw_item):
        return raw_item
    idxs = [raw_item['span']] if 'span' in raw_item else raw_item['spans']
    require(isinstance(idxs, list) and idxs and all(type(x) is int and 0 <= x < len(spans) for x in idxs),
            '句索引越界或无效')
    src = spans[idxs[0]][0]
    require(all(spans[x][0] == src for x in idxs), '跨来源句索引须分开引用')
    source_text = evidence[src]['text'] if evidence and 0 <= src < len(evidence) else None
    quote = _join_span_texts([spans[x][1] for x in idxs], source_text)
    item = dict(raw_item)
    item.setdefault('source', src)
    item.setdefault('quote', quote)
    item.setdefault('role', '本人')
    item.setdefault('time', '未注明')
    item.setdefault('result', '通过')
    topic = item.get('topic', '').strip() if isinstance(item.get('topic'), str) else ''
    reason = item.get('reason', '').strip() if isinstance(item.get('reason'), str) else ''
    item.setdefault('object', topic)
    item.setdefault('contribution', reason)
    if item.get('level') in ('高', '中'):
        item.setdefault('limit', '无明显局限')
    return item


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
    indexed_spans = packet_spans(packet)
    hints = {str(idx): '疑似学历/授课/职务/团队/工具/项目线索，不可单作当前研究依据'
             for idx, (_, sent) in enumerate(indexed_spans) if NON_RESEARCH_HINT.search(sent)}
    out = dict(token=packet['token'],name=packet['name'],school=packet['school'],
               texts=texts,sources=sources,spans=indexed_spans)
    if hints:
        out['hints'] = hints
    return out


ORDER_PENDING = '，须裁决排序'


def order_conflict(left, right):
    if left and right and left[0]!=right[0]:
        return '主方向分歧'
    if [t for t in left if t in right]!=[t for t in right if t in left]:
        return '次方向分歧'
    return ''


def validate_single_check(check, label, scope, packet, contributions, side_key):
    require(isinstance(check, dict), '复核项结构异常')
    require(check.get('level') in ('高','中','低'), '等级无效')
    require(check.get('result')=='通过' and check.get('kind') in ('本人研究陈述','个人研究字段','本人项目','连续成果'),
            '证据资格待核')
    require(all(isinstance(check.get(k), str) and check[k].strip()
                for k in ('role','topic','reason','quote','limit','time')), '缺复核信息')
    n = check.get('source')
    require(type(n) is int and 0<=n<len(packet['evidence']), '来源越界')
    e = packet['evidence'][n]
    require(quote_in_text(check['quote'], e['text']), '本人块内无原文')
    require(check.get('focus')=='本人研究', '工具、背景或本人贡献待核')
    require(isinstance(check.get('object'),str) and check['object'].strip(), '缺研究对象')
    require(isinstance(check.get('contribution'),str), '缺研究贡献')
    claim = ' '.join(check['contribution'].casefold().split()).strip(' .。!！')
    require(claim and claim not in contributions[side_key], '缺独立研究贡献或与前项重复')
    full_contexts = expanded_quote_contexts(e, check['quote'])
    risks = set()
    for ctx_text in dict.fromkeys([check['quote'], *full_contexts]):
        risks.update(context_review(scope, label, ctx_text))
    if label!=next(iter(scope)) and any(
            t!=label and v.get('source')==n and isinstance(v.get('quote'),str)
            and v['quote'].strip() and (quote_in_text(v['quote'], check['quote']) or quote_in_text(check['quote'], v['quote']))
            for t,v in scope.items()):
        risks.add('摘录重叠，须区分每项贡献')
    if check['kind']=='连续成果':
        works = check.get('works')
        require(isinstance(works, list) and all(isinstance(w, dict) for w in works), '未核实独立成果')
        for work in works:
            require(all(k in work and str(work[k]).strip() for k in ('id','title','year','role','type')),'成果信息不足')
            j = work.get('source')
            require(type(j) is int and 0<=j<len(packet['evidence']) and
                    quote_in_text(work['title'], packet['evidence'][j]['text']),'成果题名无法定位')
        require(len({w['id'] for w in works})>=2 and len({w['title'] for w in works})>=2,'未核实独立成果')
    if check['kind'] in ('本人项目','连续成果'):
        require(check['level']!='高' and isinstance(check.get('details'), str) and check['details'].strip(),
                '项目或成果需另核角色与连续性')
    if check['level']=='低':
        require(check['limit'] not in ('无','无局限','无明显局限'), '缺推断限制')
    return claim, risks


def classify(packet, first, second, labels, ruling=None, adjudication=None, fast=False, strict_greenlight=False):
    accepted, pending = [], []
    spans = packet_spans(packet)
    evidence = packet['evidence']
    if second is None:
        require(adjudication is None and ruling is None, '单判记录不能直接附裁决')
        require(isinstance(first, dict) and first.get('token')==packet['token']
                and isinstance(first.get('author'), str) and first['author'].strip(), '身份、证据或版本已变化')
        raw_items = first.get('items')
        require(isinstance(raw_items, list) and len(raw_items)<=3, '标签数量异常')
        if not raw_items:
            return [], ['初判空白，须独立复核或补查']
        tags = [v.get('label') if isinstance(v, dict) else None for v in raw_items]
        valid = {}
        for i, tag in enumerate(tags):
            if not isinstance(tag, str) or tag not in labels or tags.count(tag) > 1:
                pending.append(f'初判第{i+1}项标签无效或重复')
            else:
                try:
                    valid[tag] = expand_span_item(raw_items[i], spans, evidence)
                except ValidationError as exc:
                    pending.append(f'{tag} {exc}')
        if fast:
            contributions = defaultdict(set)
            for label, item in valid.items():
                try:
                    claim, risks = validate_single_check(item, label, valid, packet, contributions, 'decision')
                    if risks:
                        require(isinstance(item.get('context'), str) and item['context'].strip(),
                                '需语境复核：' + '、'.join(sorted(risks)))
                    contributions['decision'].add(claim)
                    accepted.append(item)
                except ValidationError as exc:
                    pending.append(f'{label} {exc}')
            return accepted, pending
        if pending or not valid:
            return [], pending
        if strict_greenlight and len(valid) > 1:
            return [], ['多方向记录须独立双盲复核']
        contributions = defaultdict(set)
        greenlight_items = []
        for label, item in valid.items():
            try:
                claim, risks = validate_single_check(item, label, valid, packet, contributions, 'decision')
            except ValidationError as exc:
                return [], [f'{label} {exc}']
            if item['level'] != '高' or item['kind'] not in ('本人研究陈述', '个人研究字段'):
                return [], [f'{label} 中低置信度或项目成果记录须独立双盲复核']
            full_contexts = expanded_quote_contexts(evidence[item['source']], item['quote'])
            if risks or any(NON_RESEARCH_HINT.search(s) for s in [item['quote'], *full_contexts]):
                return [], [f'{label} 存在语境或干扰线索，须独立双盲复核']
            norm_q = normalize_quote_text(item['quote'])
            if any(len(norm_q) < len(normalize_quote_text(s)) * 0.85 for s in full_contexts):
                return [], [f'{label} 摘录未覆盖完整原句语境，须独立双盲复核']
            contributions['decision'].add(claim)
            greenlight_items.append(item)
        return greenlight_items, []

    sides = []
    for side,record in zip(('初判','复核'),(first,second)):
        require(isinstance(record, dict) and record.get('token')==packet['token']
                and isinstance(record.get('author'), str) and record['author'].strip(), '身份、证据或版本已变化')
        items = record.get('items')
        require(isinstance(items,list) and len(items)<=3, '标签数量异常')
        tags = [v.get('label') if isinstance(v,dict) else None for v in items]
        valid = {}
        for i,tag in enumerate(tags):
            if not isinstance(tag,str) or tag not in labels or tags.count(tag)>1:
                pending.append(f'{side}第{i+1}项标签无效或重复')
            else:
                try:
                    valid[tag] = expand_span_item(items[i], spans, evidence)
                except ValidationError as exc:
                    pending.append(f'{tag} {exc}')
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
            disc_item = expand_span_item(discovery['item'], spans, evidence)
            require(author and author not in authors and author!=judge and disc_item['label']==label
                    and d['discovery_token']==fingerprint(discovery),
                    '新增方向须独立提出并复核')
            candidates[label] = disc_item
    for label in candidates:
        d = decisions.get(label)
        if d and d['result']!='通过':
            if d['result']=='补证':
                pending.append(label+' 补证 '+d['reason'])
            continue
        try:
            if d:
                valid = d.get('valid')
                require(isinstance(valid,list) and valid and len(set(valid))==len(valid)
                        and set(valid)<=({'discovery'} if 'discovery' in d
                                         else {'decision','review'}), '须指定独立验真的来源')
                sources = {'decision':proposed,'review':other,'discovery':candidates}
                require(all(label in sources[n] for n in valid), '裁决引用了未提出该项的一方')
                checks = [(name,sources[name][label]) for name in valid]
                require('level' in d and 'reason' in d, '缺裁决等级或理由')
                item = dict(checks[0][1],level=d['level'],reason=d['reason'])
                if d['level']=='低':
                    require(isinstance(d.get('limit'), str) and d['limit'].strip(), '须说明裁决推断局限')
                if 'limit' in d:
                    item['limit'] = d['limit']
                checks.append(('final',item))
            else:
                require(label in proposed, '初判缺失')
                require(label in other, '复核缺失')
                item,peer = proposed[label],other[label]
                require(peer.get('level')==item.get('level'), '等级不一致或无效')
                checks = [('decision',item),('review',peer)]
                if item.get('source') == 0 and isinstance(peer.get('source'), int) and peer['source'] > 0:
                    item = peer
            claims = []
            risks = set()
            for i,check in checks:
                scope = candidates if d else (proposed if i=='decision' else other)
                claim, item_risks = validate_single_check(check, label, scope, packet, contributions, i)
                claims.append((i, claim))
                risks.update(item_risks)
            if risks:
                require(all(isinstance(v.get('context'),str) and v['context'].strip()
                            for _,v in checks), '需语境复核：'+'、'.join(sorted(risks)))
            final = claims[-1][1] if d else claims[0][1]
            require(final not in contributions['final'], '与已通过贡献重复')
            for i,claim in claims:
                contributions[i].add(claim)
            contributions['final'].add(final)
            accepted.append(item)
        except ValidationError as exc:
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


def needs_double_review(packet, first_record, labels, strict=False):
    if not first_record:
        return True
    try:
        accepted, pending = classify(packet, first_record, None, labels, strict_greenlight=strict)
    except ValidationError as exc:
        key = packet.get('key', '')
        raise ValidationError(f'{key}: {exc}' if key else str(exc)) from exc
    return not accepted or bool(pending)


def reuse(batch, cards, approved, labels, strict_greenlight=False):
    reused = {}
    for key,packet in batch.items():
        card = cards.get(key)
        if (not card or 'decision' not in card or card.get('mode') == 'fast_candidate'
                or card['packet'] != packet or card['pending']
                or 'unranked' in card or 'unresolved' in card):
            continue
        if approved.get(key) != fingerprint(card):
            continue
        card_strict = strict_greenlight or card.get('review_mode') == 'strict'
        items,pending = classify(packet,card['decision'],card.get('review'),labels,
                                 card.get('order'),card.get('adjudication'),strict_greenlight=card_strict)
        if items and not pending and all(v['level']!='低' for v in items):
            reused[key] = {k:card[k] for k in ('decision','review','adjudication','order') if k in card}
    return reused


def _slug(text):
    folded = ''.join(ch for ch in unicodedata.normalize('NFKD', text or '') if not unicodedata.combining(ch))
    parts = re.findall(r'[a-zA-Z0-9\u4e00-\u9fff]+', folded.casefold())
    return '_'.join(parts)[:32] or 'person'


def init_roster(folder, school='', standard='2.0'):
    index_path = folder / 'index.jsonl'
    require(index_path.is_file(), '快照目录缺少 index.jsonl')
    latest = {}
    for line in index_path.read_text(encoding='utf-8-sig').splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        url = item.get('url')
        if url and item.get('file') and item.get('state') != '疑似重复分页':
            latest[url] = item
    people, coverage, skipped = [], [], 0
    today = date.today().isoformat()
    for meta in latest.values():
        file = meta['file']
        require(re.fullmatch(r'[0-9a-f]{64}\.json', file), '解析快照文件名异常')
        raw = (folder / file).read_bytes()
        require(sha(raw) + '.json' == file, '解析快照哈希不符')
        page = json.loads(raw.decode('utf-8-sig'))
        fetched = (meta.get('fetched_at') or '')[:10]
        try:
            date.fromisoformat(fetched)
        except ValueError:
            fetched = today
        kept_here = 0
        for block in page.get('people', []):
            if block.get('state') != '候选':
                skipped += 1
                continue
            kept_here += 1
            raw_name = block.get('name', '').strip()
            clean_name = strip_affixes(raw_name) or raw_name
            key = f'p{len(people) + 1:03d}_{_slug(clean_name)}'
            mailto = block.get('mailto') or []
            email = mailto[0] if len(mailto) == 1 else ''
            entry = {
                'key': key,
                'name': clean_name,
                'type': '教师',
                'unit': '<请核实并填写学院名称>',
                'department': '',
                'identity': f"核对官方页面 {meta['final_url']} block {block['block']}",
                'email': email,
                'email_status': '官方明确公开' if email else '已读页面未公开',
                'first': fetched,
                'checked': fetched,
                'channels': meta['final_url'],
                'next': '核对身份、单位与缺失字段后冻结名册',
                'sources': [{
                    'file': file,
                    'block': block['block'],
                    'match': f"name={raw_name}; url={meta['final_url']}",
                }],
            }
            if clean_name != raw_name:
                entry['raw_name'] = raw_name
            if meta.get('detail'):
                entry['home'] = meta['final_url']
            gaps = {}
            if not email:
                gaps['邮箱'] = '首轮采集未提取到本人公开邮箱，待核查'
            if not (block.get('title') or '').strip():
                gaps['职称'] = '首轮采集未提取到具体职称，待核查'
            if gaps:
                entry['gaps'] = gaps
            people.append(entry)
        coverage.append([
            '<请填写单位>',
            meta['final_url'],
            meta.get('state', ''),
            kept_here,
            '待核实排除范围',
            f'非候选块 {sum(b.get("state") != "候选" for b in page.get("people", []))} 条待核'
            if any(b.get('state') != '候选' for b in page.get('people', [])) else '无',
        ])
    draft = {
        'school': school.strip() or '<请填写学校英文名称>',
        'standard': standard,
        'scope': '<请填写实际采集范围>',
        'failures': '无',
        'coverage': coverage,
        'people': people,
    }
    out = folder / 'roster.draft.json'
    write(out, draft)
    return dict(draft=str(out), files=len(latest), people=len(people), skipped_blocks=skipped)


def merge_reused(folder):
    reused_path = folder / 'reused.json'
    require(reused_path.is_file(), '缺少 reused.json')
    reused = load(reused_path)
    require(isinstance(reused, dict), 'reused.json 格式须为对象')
    targets = ('decision', 'review', 'adjudication', 'order')
    existing = {}
    additions = {name: {} for name in targets}
    for name in targets:
        path = folder / f'{name}.json'
        data = load(path) if path.is_file() else {}
        require(isinstance(data, dict), f'{name}.json 格式须为对象')
        existing[name] = data
    for key, bundle in reused.items():
        require(isinstance(bundle, dict), f'reused.json 中 {key} 格式异常')
        for name in targets:
            if name in bundle:
                require(key not in existing[name], f'{name}.json 已存在键 {key}，禁止覆盖')
                additions[name][key] = bundle[name]
    merged_counts = {}
    for name in targets:
        if additions[name]:
            combined = {**existing[name], **additions[name]}
            path = folder / f'{name}.json'
            tmp = folder / f'.{name}.json.tmp'
            tmp.write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding='utf8')
            tmp.replace(path)
        merged_counts[name] = len(additions[name])
    return merged_counts


def approve_stage(stage, keys=None, vocab=VOCAB, strict_review=False):
    from work.scholar_audit import read_table
    cards_path = stage / 'cards.json'
    require(cards_path.is_file(), '阶段目录缺少 cards.json')
    cards = load(cards_path)
    require(isinstance(cards, dict), 'cards.json 格式异常')
    table = read_table(vocab)
    labels = {r[table[0].index('专业方向')] for r in table[1:]}
    target_keys = list(cards.keys()) if keys is None else list(keys)
    approved = {}
    for key in target_keys:
        require(key in cards, f'cards.json 中不存在人员键 {key}')
        card = cards[key]
        eligible = (
            card.get('mode') != 'fast_candidate'
            and 'decision' in card
            and not card.get('pending')
            and 'unranked' not in card
            and 'unresolved' not in card
        )
        if eligible:
            card_strict = strict_review or card.get('review_mode') == 'strict'
            items, pending = classify(
                card['packet'], card['decision'], card.get('review'),
                labels, card.get('order'), card.get('adjudication'),
                strict_greenlight=card_strict,
            )
            eligible = bool(items) and not pending and all(v['level'] != '低' for v in items)
        if not eligible:
            if keys is not None:
                raise ValidationError(f'人员 {key} 未通过独立验收复用门槛（快速模式、未决、空白、低置信度或未满足严格双盲不可登记）')
            continue
        approved[key] = fingerprint(card)
    out = stage / 'approved.json'
    write(out, approved)
    return dict(approved=len(approved), total=len(target_keys), path=str(out))


def write_shards(folder, data, prefix, shard_size):
    require(type(shard_size) is int and shard_size >= 1, '--shard 须为正整数')
    shard_dir = folder / 'shards'
    shard_dir.mkdir(parents=True, exist_ok=True)
    items = list(data.items())
    paths = []
    for idx in range(0, len(items), shard_size):
        chunk = dict(items[idx:idx + shard_size])
        path = shard_dir / f'{prefix}_{len(paths) + 1:02d}.json'
        write(path, chunk)
        paths.append(str(path))
    return paths


def merge_parts(folder, target_name):
    require(target_name in ('decision', 'review', 'adjudication', 'order'),
            '合并目标须为 decision、review、adjudication 或 order')
    shard_dir = folder / 'shards'
    require(shard_dir.is_dir(), '缺少 shards 目录')
    part_files = sorted(shard_dir.glob(f'{target_name}_*.json'))
    require(part_files, f'shards 目录下未找到 {target_name}_*.json 分片文件')
    dest = folder / f'{target_name}.json'
    combined = load(dest) if dest.is_file() else {}
    require(isinstance(combined, dict), f'{target_name}.json 格式须为对象')
    added = 0
    for part in part_files:
        chunk = load(part)
        require(isinstance(chunk, dict), f'{part.name} 格式须为对象')
        for key, value in chunk.items():
            require(key not in combined, f'分片 {part.name} 中存在重复键 {key}，禁止覆盖')
            combined[key] = value
            added += 1
    tmp = folder / f'.{target_name}.json.tmp'
    tmp.write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding='utf8')
    tmp.replace(dest)
    return dict(target=str(dest), shards=len(part_files), added=added, total=len(combined))


if __name__=='__main__':
    import argparse
    from work.scholar_audit import read_table
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    parser.add_argument('--vocab',type=Path,default=VOCAB)
    parser.add_argument('--compact',action='store_true')
    parser.add_argument('--needs-review',action='store_true',help='筛出未通过精准风险绿通、需进入独立双盲复核的盲包')
    parser.add_argument('--strict-review',action='store_true',help='启用最严单向绿通（所有多方向强制双盲，并写入 review_policy.json 贯穿后续导出与审计）')
    parser.add_argument('--shard',type=int,help='按每片最多 N 人将盲包拆入 SNAP/shards/，便于大校并行处理')
    parser.add_argument('--merge-parts',choices=('decision','review','adjudication','order'),help='将 SNAP/shards/<name>_*.json 安全合并至 SNAP/<name>.json（禁止覆盖重名键）')
    parser.add_argument('--reuse',type=Path,help='已独立验收的阶段目录，含 approved.json')
    parser.add_argument('--init-roster',action='store_true',help='从 index.jsonl 已提取候选块生成 roster.draft.json 草稿')
    parser.add_argument('--school',default='',help='配合 --init-roster 预填学校英文名')
    parser.add_argument('--merge-reused',action='store_true',help='将 SNAP/reused.json 安全并入各判定与裁决文件（禁止覆盖重名键）')
    parser.add_argument('--approve',action='store_true',help='为已独立验收的阶段目录生成 approved.json 复用指纹')
    parser.add_argument('--keys',help='配合 --approve 仅登记指定人员键（英文逗号分隔）')
    args=parser.parse_args()
    root=args.folder
    try:
        if args.init_roster:
            print(json.dumps(init_roster(root, school=args.school), ensure_ascii=False))
            raise SystemExit(0)
        if args.merge_reused:
            print(json.dumps(merge_reused(root), ensure_ascii=False))
            raise SystemExit(0)
        if args.merge_parts:
            print(json.dumps(merge_parts(root, args.merge_parts), ensure_ascii=False))
            raise SystemExit(0)
        if args.approve:
            key_list = [k.strip() for k in args.keys.split(',') if k.strip()] if args.keys else None
            print(json.dumps(approve_stage(root, keys=key_list, vocab=args.vocab, strict_review=args.strict_review), ensure_ascii=False))
            raise SystemExit(0)
        roster=load(root/'roster.json')
        strict_mode=resolve_strict_mode(root, roster, args.strict_review)
        if args.strict_review:
            save_review_policy(root, 'strict')
        batch=packets(root,roster,args.vocab)
        table=read_table(args.vocab)
        labels={r[table[0].index('专业方向')] for r in table[1:]}
        if args.reuse:
            reused=reuse(batch,load(args.reuse/'cards.json'),load(args.reuse/'approved.json'),labels,
                         strict_greenlight=strict_mode)
            write(root/'reused.json',reused)
            batch={k:p for k,p in batch.items() if k not in reused}
        if args.needs_review:
            decisions=load(root/'decision.json') if (root/'decision.json').is_file() else {}
            existing=load(root/'review.json') if (root/'review.json').is_file() else {}
            target={k:p for k,p in batch.items()
                    if k not in existing and needs_double_review(p,decisions.get(k),labels,strict=strict_mode)}
            payload={k:compact(p) for k,p in target.items()} if args.compact else target
            write(root/'blind_review.json',payload)
            if args.shard:
                write_shards(root, payload, 'blind_review', args.shard)
            print(len(target))
        else:
            payload={k:compact(p) for k,p in batch.items()} if args.compact else batch
            write(root/'blind.json',payload)
            if args.shard:
                write_shards(root, payload, 'blind', args.shard)
            print(len(batch))
    except (ValidationError, ValueError, FileExistsError, FileNotFoundError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        raise SystemExit(2)
