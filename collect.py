"""Faculty Lite 2.0. Read reviewed public HTML links or replay local snapshots."""
import argparse
import hashlib
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from xml.etree.ElementTree import Element, SubElement


def sha(data):
    return hashlib.sha256(data).hexdigest()


def link(base, href):
    try:
        url = urldefrag(urljoin(base, href))[0]
        u = urlsplit(url)
        if href and u.scheme in ('http', 'https') and u.hostname and u.username is None:
            return url
    except ValueError:
        pass
    return ''


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = Element('root')
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        if tag in BLOCK_TAGS - {'br'}:
            peers, stop = {
                'li': ('li', 'ul ol'), 'dt': ('dt dd', 'dl'), 'dd': ('dt dd', 'dl'),
                'td': ('td th', 'tr'), 'th': ('td th', 'tr'), 'tr': ('tr', 'table'),
            }.get(tag, ('p', 'body'))
            for i in range(len(self.stack)-1, 0, -1):
                opening = self.stack[i].tag
                if opening in stop.split():
                    break
                if opening in peers.split():
                    del self.stack[i:]
                    break
        node = SubElement(self.stack[-1], tag, {k:v if v is not None else '' for k,v in attrs})
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        parent = self.stack[-1]
        if len(parent):
            parent[-1].tail = (parent[-1].tail or '') + data
        else:
            parent.text = (parent.text or '') + data


def clean(s):
    return ' '.join(s.split())


VOID_TAGS = set('area base br col embed hr img input link meta param source track wbr'.split())
HEADINGS = set('h1 h2 h3 h4 h5 h6'.split())
BLOCK_TAGS = HEADINGS | set('address article aside blockquote br dd div dl dt figcaption figure li main ol p section table td th tr ul'.split())
REGION = re.compile(r'\b(?:research|biograph(?:y|ical)|bio|interests?|expertise|projects?|publications?|scholarship)\b', re.I)
UNRELATED = re.compile(r'^(?:courses?|teaching|team|colleagues?|related|recommended|contact|news)(?:\s|:|$)', re.I)
NONRESEARCH = re.compile(r'^(?:(?:academic|administrative|professional) appointments?|professional education|boards|program affiliations|links|advisees)(?:\s|,|:|$)', re.I)


def content(node, evidence=False):
    return clean(content_raw(node,evidence))


def content_raw(node, evidence=False):
    parts = [node.text or '']
    excluded = 7
    for child in node:
        if evidence and child.tag in HEADINGS:
            rank = int(child.tag[1])
            if rank<=excluded:
                excluded = rank if UNRELATED.match(content(child)) else 7
        if excluded<7:
            continue
        value = content_raw(child,evidence)
        spaced = child.tag in BLOCK_TAGS or child.get('href','').lower().startswith('mailto:')
        parts.append(f' {value} ' if spaced else value)
        parts.append(child.tail or '')
    return ''.join(parts)


def matches(node, selector):
    if ',' in selector:
        return any(matches(node,s.strip()) for s in selector.split(',') if s.strip())
    if '#' in selector:
        tag, _, ident = selector.partition('#')
        return (not tag or node.tag==tag) and node.get('id')==ident
    tag, _, cls = selector.partition('.')
    return (not tag or node.tag == tag) and (not cls or cls in node.get('class','').split())


def ignored(node):
    return (node.tag in ('script','style','noscript','template','nav','footer','aside','head')
            or 'hidden' in node.attrib or node.get('aria-hidden') == 'true'
            or node.get('role') in ('navigation','complementary','contentinfo','banner')
            or any(re.fullmatch(r'(?:related|recommend(?:ed|ations)?|team|colleagues|courses)(?:[-_](?:people|content|list|members|section|profiles))*', c, re.I)
                   for c in node.get('class','').split()))


def sections(node, active=False):
    paragraphs, selected = [], []
    level = 7
    for child in node:
        if child.tag in HEADINGS:
            heading = content(child)
            rank = int(child.tag[1])
            if active is None and rank>level:
                continue
            omit = UNRELATED.match(heading) or NONRESEARCH.match(heading)
            if omit or REGION.search(heading) or rank<=level:
                active = bool(REGION.search(heading))
                level = rank
            if omit:
                active = None
            continue
        if active is None:
            continue
        field = ' '.join(child.get(key,'') for key in ('id','class','itemprop'))
        branch = bool(active or REGION.search(field.replace('_',' ').replace('-',' ')))
        item = child.tag=='li' and not any(n is not child for n in child.iter('li'))
        paragraph = child.tag in ('p','dd','blockquote') and not any(c.tag in BLOCK_TAGS-{'br'} for c in child)
        if item or paragraph:
            value = content(child,True)
            if value:
                paragraphs.append(value)
                if branch:
                    selected.append(value)
        else:
            full, relevant = sections(child, branch)
            paragraphs.extend(full)
            selected.extend(relevant)
            if not full and branch and not any(x.tag in BLOCK_TAGS for x in child) and content(child):
                selected.append(content(child))
    return paragraphs, list(dict.fromkeys(selected))


def structured_people(data):
    if isinstance(data,list):
        for obj in data:
            yield from structured_people(obj)
    elif isinstance(data,dict):
        types = data.get('@type')
        if types == 'Person' or isinstance(types,list) and 'Person' in types:
            yield data
        for field in ('@graph','mainEntity','itemListElement','item'):
            if field in data:
                yield from structured_people(data[field])


def next_links(root, base):
    current = urlsplit(base)
    for a in root.iter('a'):
        url = link(base,a.get('href',''))
        if not url or url==base:
            continue
        target = urlsplit(url)
        if target.netloc.casefold()!=current.netloc.casefold():
            continue
        rel = a.get('rel','').casefold().split()
        label = clean(a.get('aria-label',a.get('title',content(a)))).casefold()
        if 'next' in rel or (target.path.rstrip('/')==current.path.rstrip('/')
                             and label in ('next','next page','下一页','próxima','próxima página')):
            yield url


def extract(body, base, pattern, template=None, detail=False, source_format='html', body_selector=None):
    page = Page()
    if source_format == 'html':
        page.feed(body)
        page.close()
    titles = [content(n).casefold() for n in page.root.iter('title')]
    restriction = next((t for t in titles if re.fullmatch(
        r'access denied|request blocked|verify (?:that )?you are human|checking your browser(?:\s*[-–]\s*recaptcha)?'
        r'|just a moment\.{0,3}|sign in|log in',t)), '')
    if restriction:
        return dict(links={},text=[],mailto=[],people=[],pagination=[],suggested_templates=[],
                    restriction=restriction)
    structured = [body] if source_format == 'json' else [
        x.text or '' for x in page.root.iter('script') if x.get('type') == 'application/ld+json']
    pagination = list(dict.fromkeys(next_links(page.root,base)))
    for parent in page.root.iter():
        for node in list(parent):
            if ignored(node):
                tail = node.tail
                node.clear()
                node.tail = tail
    links, mail, people, text = {}, [], [], []
    candidates = []
    parents = {child:parent for parent in page.root.iter() for child in parent}
    table_fields = {}
    for node in page.root.iter():
        href = node.get('href','')
        if node.tag == 'a' and href.lower().startswith('mailto:'):
            mail.append(href[7:].split('?')[0])
        elif node.tag == 'a':
            url = link(base, href)
            if url and pattern.search(urlsplit(url).path):
                labels = links.setdefault(url, [])
                label = content(node)
                if label and label not in labels:
                    labels.append(label)
        if node.tag in ('p','li','dt','dd','h1','h2','h3','h4','tr','blockquote') or (
                node.tag in ('div','section','article','root') and
                (clean(node.text or '') or any(clean(x.tail or '') for x in node))):
            value = content(node)
            if value:
                text.append(value)
        if template:
            if not matches(node, template[0]):
                continue
            name_sel, title_sel = template[1:]
        elif node.tag == 'tr':
            if not list(node.iter('td')):
                continue
            name_sel, title_sel = '.link-name', '.type'
        elif matches(node,'.card-body'):
            name_sel, title_sel = ('.fn' if any(matches(x,'.fn') for x in node.iter()) else '.card-title'), '.title'
        elif matches(node,'.media-body'):
            name_sel, title_sel = '.media-heading', 'p'
        else:
            continue
        candidates.append((node, name_sel, title_sel))
    inferred = set()
    suggestions = []
    if not template and not candidates:
        if detail:
            scopes = [n for n in page.root.iter() if n.tag == 'main' or n.get('role') == 'main']
            if not scopes:
                scopes = list(page.root.iter('article'))
            if len(scopes) == 1 and len(list(scopes[0].iter('h1'))) == 1:
                candidates.append((scopes[0], 'h1', '.job-title'))
        else:
            for parent in page.root.iter():
                siblings = [n for n in parent if n.tag in ('li','div','article','section')]
                groups = {}
                for n in siblings:
                    headings = [h for h in n.iter() if h.tag in HEADINGS]
                    if len(headings)==1:
                        groups.setdefault((n.tag,n.get('class',''),headings[0].tag),[]).append(n)
                    elif n.tag == 'li' and sum(a.tag=='a' for a in n) == 1:
                        groups.setdefault(('li',n.get('class',''),'a'),[]).append(n)
                for (tag,cls,name_sel), group in groups.items():
                    if len(group) >= 2:
                        title_sel = '.job-title,.position,.person-title,.title'
                        candidates.extend((n,name_sel,title_sel) for n in group)
                        selector = tag+'.'+cls.split()[0] if cls.strip() else tag
                        suggestion = [selector,name_sel,title_sel]
                        if suggestion not in suggestions:
                            suggestions.append(suggestion)
            inferred.update(n for n, _, _ in candidates)
    scopes = {n for n, _, _ in candidates}
    for node, name_sel, title_sel in candidates:
        original = node
        if template and node.tag in HEADINGS and matches(node,name_sel):
            siblings = list(parents[node])
            boundary = int(node.tag[1])
            group = Element('section')
            group.append(node)
            for sibling in siblings[siblings.index(node)+1:]:
                if sibling in scopes or sibling.tag in HEADINGS and int(sibling.tag[1])<=boundary:
                    break
                group.append(sibling)
            node = group
        names = [x for x in node.iter() if matches(x, name_sel)]
        titles = [x for x in node.iter() if matches(x, title_sel)]
        if not template and node.tag == 'tr' and not names:
            table = parents[node]
            while table in parents and table.tag!='table':
                table = parents[table]
            if table not in table_fields:
                header = table.find('.//th/..')
                fields = [content(x).casefold().strip(':') for x in header] if header is not None else []
                name_at = next((i for i,s in enumerate(fields) if s in ('name','faculty name','full name')),0)
                title_at = [i for i,s in enumerate(fields) if s in ('title','position','role','job title')]
                table_fields[table] = (name_at,title_at if title_at else [1] if name_at!=1 else [])
            name_at,title_at = table_fields[table]
            cells = [x for x in node if x.tag in ('td','th')]
            names = cells[name_at:name_at+1]
            titles = [cells[i] for i in title_at if i<len(cells)]
        name = content(names[0]) if len(names)==1 else ''
        title = ''
        if titles:
            title = ' / '.join(dict.fromkeys(v for t in titles
                                if (v := clean(t.text or '') if t.tag=='p' and t.find('small') is not None else content(t))))
        urls = {link(base,a.get('href','')) for n in names for a in n.iter('a')} - {''}
        contacts = [a.get('href')[7:].split('?')[0] for a in node.iter('a')
                    if a.get('href','').lower().startswith('mailto:')]
        contact_conflict = len(set(contacts))>1
        ambiguous = (not name or len(names)!=1 or len(urls)>1 or (contact_conflict and not (detail and body_selector))
                     or any(child is not original and child in scopes for child in node.iter()))
        scoped = [x for x in node.iter() if matches(x,body_selector)] if body_selector else [node]
        passages = []
        for scope in scoped:
            _, extracts = sections(scope, bool(body_selector))
            passages.extend(extracts or ([content(scope)] if body_selector and not len(scope) and content(scope) else []))
        value = content(node,True) if not body_selector else clean(' '.join(content(s,True) for s in scoped))
        passages = list(dict.fromkeys(p for p in passages if p in value))
        people.append(dict(block=len(people), name=name, title='' if ambiguous else title,
                           url=next(iter(urls)) if urls and not ambiguous else '',
                           mailto=[] if ambiguous or contact_conflict else contacts, text=value,
                           passages=passages if not ambiguous else [],
                           state='边界待核' if ambiguous or node in inferred else '候选',
                           reason='推断模板待确认' if node in inferred else '姓名、链接或人员边界待核' if ambiguous
                           else '正文选择器未命中' if not scoped else '多个邮箱待核' if contact_conflict else ''))
    if not template and (source_format == 'json' or not people):
        for record in structured:
            try:
                data = json.loads(record)
            except json.JSONDecodeError:
                if source_format == 'json':
                    raise
                continue
            for p in structured_people(data):
                fields = {k: v for k,v in p.items() if isinstance(v,str)}
                name = clean(fields.get('name',''))
                title = clean(fields.get('jobTitle',''))
                description = clean(fields.get('description',''))
                people.append(dict(block=len(people),name=name,title=title,
                                   url=link(base,fields.get('url','')),mailto=[],
                                   text=clean(f'{name} {title} {description}'),
                                   passages=[description] if name and description else [],
                                   state='候选' if name else '边界待核'))
    return dict(links=links, text=text, mailto=list(dict.fromkeys(mail)), people=people,
                pagination=pagination,suggested_templates=suggestions)


class ReviewRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def pause_until(value, now):
    try:
        return max(now+60, now+int(value) if value.isdigit() else parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return now+60


def save(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('snapshot conflict or damaged file')
        return
    with path.open('xb') as f:
        f.write(data)


def run(args, urls):
    urls = list(dict.fromkeys(url.split('#',1)[0] for url in urls))
    folder = args.out
    folder.mkdir(parents=True, exist_ok=True)
    index = folder/'index.jsonl'
    cache, pauses, seen, latest = {}, {}, {}, {}
    attempts = Counter()
    previous_request = 0
    if index.exists():
        for line in index.read_text(encoding='utf-8-sig').splitlines():
            entry = json.loads(line)
            if not link('',entry['url']):
                continue
            if entry.get('requested') or entry['url'] not in latest:
                latest[entry['url']] = entry
            host = urlsplit(entry['url']).hostname
            if entry.get('requested'):
                attempts[entry['url']] += 1
                previous_request = max(previous_request,entry.get('request_finished',0))
            if 'until' in entry:
                pauses[host] = max(pauses.get(host,0),entry['until'])
            if entry.get('status') in (401,403):
                pauses[host]=float('inf')
            if entry.get('restriction'):
                pauses[host]=float('inf')
            if entry.get('input') and entry.get('sha256'):
                cache[entry['url']] = entry
            if entry.get('page_signature') and entry.get('state')!='疑似重复分页':
                seen.setdefault(entry['page_signature'],entry['url'])
    counts = Counter()
    opener = build_opener(ReviewRedirect)
    last = 0
    parser_hash = sha(Path(__file__).read_bytes())
    source_format = getattr(args,'source_format','html')
    for url in urls:
        start = time.perf_counter()
        meta = dict(url=url,final_url=url,status=None,fetched_at=None,requested=False)
        try:
            if not link('',url):
                raise ValueError('invalid public URL')
            host = urlsplit(url).hostname
            old = cache.get(url,{})
            if args.html:
                raw = args.html.read_bytes()
                date = getattr(args,'fetched_at',None)
                meta.update(original=str(args.html),encoding=args.encoding,
                            fetched_at=date,source_format=source_format)
                if (old.get('sha256')==sha(raw) and old.get('fetched_at')==date
                        and old.get('encoding')==args.encoding
                        and old.get('source_format','html')==source_format):
                    meta['cached']=True
                    path = (folder/old['input']).resolve()
                    if not path.is_relative_to(folder.resolve()) or path.read_bytes()!=raw:
                        raise ValueError('cache checksum mismatch')
            elif old:
                path = (folder/old['input']).resolve()
                if not path.is_relative_to(folder.resolve()):
                    raise ValueError('external cache path')
                raw = path.read_bytes()
                if sha(raw)!=old['sha256']:
                    raise ValueError('cache checksum mismatch')
                override = getattr(args,'encoding_override',None)
                meta.update(status=old['status'],final_url=old['final_url'],fetched_at=old['fetched_at'],
                            encoding=override if override is not None else old.get('encoding',args.encoding),cached=True,
                            source_format=old.get('source_format','html'))
            elif attempts[url]>=3:
                meta.update(state='未请求',reason='已达三次请求上限')
                continue
            elif pauses.get(host,0)>time.time() or args.offline:
                meta.update(state='未请求',reason='等待或访问限制' if host in pauses else '离线未命中')
                continue
            elif latest.get(url,{}).get('status')==404 and not getattr(args,'retry_failed',False):
                meta.update(state='未请求',reason='已有404，明确指定后可重试')
                continue
            else:
                delay = getattr(args,'delay',1)
                time.sleep(max(0,last+delay-time.monotonic(),previous_request+delay-time.time()))
                meta.update(requested=True,attempted_at=datetime.now(timezone.utc).isoformat())
                try:
                    with opener.open(Request(url,headers={'User-Agent':'Faculty-Lite/2.0'}),timeout=25) as res:
                        meta.update(status=res.status,final_url=res.url,fetched_at=datetime.now(timezone.utc).isoformat(),
                                    encoding=res.headers.get_content_charset() or args.encoding)
                        media=res.headers.get_content_type()
                        if res.status!=200 or media not in ('text/html','application/xhtml+xml','application/json','application/ld+json'):
                            raise ValueError('check response type or partial body')
                        meta['source_format']='html' if media in ('text/html','application/xhtml+xml') else 'json'
                        raw=res.read(16_000_001)
                        if len(raw)>16_000_000:
                            raise ValueError('over 16 MB')
                finally:
                    last=time.monotonic()
                    meta['request_finished']=time.time()
            key = sha(raw)
            meta.update(sha256=key,input=old['input'] if meta.get('cached')
                        else key+('.json.raw' if meta['source_format']=='json' else '.html'))
            if not meta.get('cached'):
                save(folder/meta['input'],raw)
            parse=time.perf_counter()
            body_selector = getattr(args,'body_selector',None)
            config = parser_hash + repr((args.template,args.match.pattern,args.match.flags,args.detail,body_selector,
                                         meta['encoding'],meta['source_format']))
            meta['parser'] = config
            if meta.get('cached') and old.get('parser')==config and old.get('file'):
                file = old['file']
                if not re.fullmatch('[0-9a-f]{64}[.]json',file):
                    raise ValueError('invalid parsed cache key')
                saved = (folder/file).read_bytes()
                if sha(saved)+'.json'!=file:
                    raise ValueError('parsed cache damaged')
                result = json.loads(saved)
                if result['url']!=url or result['sha256']!=meta['sha256']:
                    raise ValueError('parsed cache mismatch')
                meta['reused']=True
            else:
                result=extract(raw.decode(meta['encoding']),meta['final_url'],args.match,args.template,
                               args.detail,meta['source_format'],body_selector)
            meta.update(parse_ms=round((time.perf_counter()-parse)*1000,3),people=len(result['people']),
                        template=args.template,blocks=len(result['text']),detail=args.detail,body_selector=body_selector)
            meta['state']='已提取' if result['people'] else '待检查正文或模板'
            if not result['people']:
                meta['reason']='未找到匹配的人员块，检查模板及动态正文'
            if result.get('restriction'):
                meta.update(state='访问受限',reason='响应为登录或验证页',restriction=result['restriction'])
                pauses[host]=float('inf')
            meta['pending']=sum(p['state']!='候选' for p in result['people'])
            if meta['pending']:
                meta['state']='边界待核'
            counts['人员块']+=meta['people']
            counts['待核块']+=meta['pending']
            if args.detail and result['people'] and not meta['pending'] and not any(p['passages'] for p in result['people']):
                meta.update(state='待检查正文',reason='人员已定位，未提取到相关段落')
            if result['people'] and not args.detail:
                ordered=[(p['name'],p['title'],p['url']) for p in result['people']]
                signature=sha(json.dumps(ordered,ensure_ascii=False).encode())
                meta['page_signature']=signature
                if signature in seen and seen[signature]!=url:
                    meta.update(state='疑似重复分页',previous=seen[signature])
                seen.setdefault(signature,url)
            stable = {k:meta[k] for k in ('url','final_url','input','sha256','encoding','template','fetched_at',
                                         'status','detail','source_format','body_selector')}
            if meta.get('reused'):
                meta['file']=file
            else:
                data=json.dumps({**stable,**result},ensure_ascii=False).encode()
                meta['file']=sha(data)+'.json'
                save(folder/meta['file'],data)
        except HTTPError as e:
            meta.update(status=e.code,error=str(e),state='请求失败',fetched_at=datetime.now(timezone.utc).isoformat())
            if e.headers.get('Location'):
                meta['redirect']=link(url,e.headers['Location'])
                if 300<=e.code<400:
                    meta['state']='重定向待核'
            if e.code in (401,403,429,503) or e.headers.get('Retry-After'):
                pauses[host]=pause_until(e.headers.get('Retry-After',''),time.time())
                meta.update(state='访问受限',until=pauses[host])
                if e.code in (401,403,429,503):
                    pauses[host]=float('inf')
            e.close()
        except (OSError,ValueError,LookupError,HTTPException,KeyError,RecursionError) as exc:
            state = '解析失败' if 'input' in meta else '响应异常' if meta['status'] else (
                '请求失败' if meta['requested'] else '材料异常')
            meta.update(state=state,error=str(exc))
        finally:
            meta['ms']=round((time.perf_counter()-start)*1000,3)
            counts[meta.get('state','中断')]+=1
            counts['请求']+=meta['requested']
            counts['缓存']+=int(meta.get('cached',False))
            with index.open('a',encoding='utf8') as log:
                log.write(json.dumps(meta,ensure_ascii=False)+'\n')
    print(json.dumps(counts,ensure_ascii=False))
    return int(counts['已提取']!=len(urls))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument('url',nargs='?')
    source.add_argument('--list',type=Path)
    parser.add_argument('--out',required=True,type=Path)
    parser.add_argument('--html',type=Path)
    parser.add_argument('--format',dest='source_format',choices=('html','json'),default='html')
    parser.add_argument('--fetched-at',type=datetime.fromisoformat)
    parser.add_argument('--offline',action='store_true')
    parser.add_argument('--detail',action='store_true')
    parser.add_argument('--retry-failed',action='store_true')
    parser.add_argument('--delay',type=float,default=1)
    parser.add_argument('--template',nargs=3,metavar=('BLOCK','NAME','TITLE'))
    parser.add_argument('--body',dest='body_selector')
    parser.add_argument('--match',type=re.compile,default=re.compile(''))
    parser.add_argument('--encoding')
    args=parser.parse_args()
    args.encoding_override = args.encoding
    if args.encoding is None:
        args.encoding = 'utf-8-sig'
    if args.list and args.html:
        parser.error('--html requires one URL')
    if not 1<=args.delay<float('inf'):
        parser.error('--delay must be at least one second')
    if args.fetched_at:
        if not args.html or not args.fetched_at.tzinfo:
            parser.error('--fetched-at requires local input and timezone')
        args.fetched_at = args.fetched_at.isoformat()
    lines=args.list.read_text(encoding='utf-8-sig').splitlines() if args.list else [args.url]
    urls=list(dict.fromkeys(v.strip().split('#')[0] for v in lines if v.strip()))
    if not urls:
        parser.error('empty input')
    return run(args,urls)


if __name__=='__main__':
    raise SystemExit(main())
