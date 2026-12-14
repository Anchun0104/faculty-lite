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
        node = SubElement(self.stack[-1], tag, {k:v for k,v in attrs if v})
        if tag not in 'area base br col embed hr img input link meta param source track wbr'.split():
            self.stack.append(node)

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


def content(node):
    return clean(' '.join(node.itertext()))


def matches(node, selector):
    tag, _, cls = selector.partition('.')
    return (not tag or node.tag == tag) and (not cls or cls in node.get('class','').split())


def extract(body, base, pattern, template=None):
    page = Page()
    page.feed(body)
    page.close()
    for node in page.root.iter():
        if node.tag in ('script','style','noscript','template','nav','footer'):
            tail = node.tail
            node.clear()
            node.tail = tail
    links, mail, people, text = {}, [], [], []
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
        names = [x for x in node.iter() if matches(x, name_sel)]
        titles = [x for x in node.iter() if matches(x, title_sel)]
        if not template and node.tag == 'tr' and not names:
            cells = node.findall('td')
            names, titles = cells[:1], cells[1:2]
        name = content(names[0]) if len(names)==1 else ''
        title = ''
        if len(titles)==1:
            t = titles[0]
            title = clean(t.text or '') if t.tag=='p' and t.find('small') is not None else content(t)
        urls = {link(base,a.get('href','')) for n in names for a in n.iter('a')} - {''}
        contacts = [a.get('href')[7:].split('?')[0] for a in node.iter('a')
                    if a.get('href','').lower().startswith('mailto:')]
        ambiguous = not name or len(urls)>1 or len(titles)>1 or len(set(contacts))>1
        people.append(dict(block=len(people), name=name, title='' if ambiguous else title,
                           url=next(iter(urls)) if urls and not ambiguous else '',
                           mailto=[] if ambiguous else contacts, text=content(node),
                           state='边界待核' if ambiguous else '候选'))
    return dict(links=links, text=text, mailto=list(dict.fromkeys(mail)), people=people)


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
    folder = args.out
    folder.mkdir(parents=True, exist_ok=True)
    index = folder/'index.jsonl'
    cache, pauses, seen = {}, {}, {}
    attempts = Counter()
    if index.exists():
        for line in index.read_text(encoding='utf-8-sig').splitlines():
            entry = json.loads(line)
            if not link('',entry['url']):
                continue
            host = urlsplit(entry['url']).hostname
            if entry.get('requested'):
                attempts[entry['url']] += 1
            if 'until' in entry:
                pauses[host] = max(pauses.get(host,0),entry['until'])
            if entry.get('status') in (401,403):
                pauses[host]=float('inf')
            if entry.get('file') and entry.get('sha256'):
                cache[entry['url']] = entry
    counts = Counter()
    opener = build_opener(ReviewRedirect)
    last = 0
    parser_hash = sha(Path(__file__).read_bytes())
    for url in urls:
        start = time.perf_counter()
        meta = dict(url=url,final_url=url,status=None,fetched_at=None,requested=False)
        try:
            if not link('',url):
                raise ValueError('invalid public URL')
            host = urlsplit(url).hostname
            if args.html:
                raw = args.html.read_bytes()
                meta.update(original=str(args.html),encoding=args.encoding)
            elif url in cache:
                old = cache[url]
                path = (folder/old['input']).resolve()
                if not path.is_relative_to(folder.resolve()):
                    raise ValueError('external cache path')
                raw = path.read_bytes()
                if sha(raw)!=old['sha256']:
                    raise ValueError('cache checksum mismatch')
                meta.update(status=old['status'],final_url=old['final_url'],fetched_at=old['fetched_at'],
                            encoding=old.get('encoding',args.encoding),cached=True)
            elif attempts[url]>=3:
                meta.update(state='未请求',reason='已达三次请求上限')
                continue
            elif pauses.get(host,0)>time.time() or args.offline:
                meta.update(state='未请求',reason='等待或访问限制' if host in pauses else '离线未命中')
                continue
            else:
                time.sleep(max(0,last+1-time.monotonic()))
                meta['requested']=True
                try:
                    with opener.open(Request(url,headers={'User-Agent':'Faculty-Lite/2.0'}),timeout=25) as res:
                        meta.update(status=res.status,final_url=res.url,fetched_at=datetime.now(timezone.utc).isoformat(),
                                    encoding=res.headers.get_content_charset() or args.encoding)
                        if res.status!=200 or res.headers.get_content_type() not in ('text/html','application/xhtml+xml'):
                            raise ValueError('check response type or partial body')
                        raw=res.read(16_000_001)
                        if len(raw)>16_000_000:
                            raise ValueError('over 16 MB')
                finally:
                    last=time.monotonic()
            meta.update(sha256=sha(raw),input=sha(raw)+'.html')
            if not meta.get('cached'):
                save(folder/meta['input'],raw)
            parse=time.perf_counter()
            config = parser_hash + repr((args.template,args.match.pattern))
            meta['parser'] = config
            if meta.get('cached') and old.get('parser')==config:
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
                result=extract(raw.decode(meta['encoding']),meta['final_url'],args.match,args.template)
            meta.update(parse_ms=round((time.perf_counter()-parse)*1000,3),people=len(result['people']),
                        template=args.template,blocks=len(result['text']))
            meta['state']='已提取' if result['people'] or (args.detail and result['text']) else '待检查正文或模板'
            meta['pending']=sum(p['state']!='候选' for p in result['people'])
            if meta['pending']:
                meta['state']='边界待核'
            counts['人员块']+=meta['people']
            counts['待核块']+=meta['pending']
            if result['people']:
                signature=tuple((p['name'],p['title'],p['url']) for p in result['people'])
                if signature in seen:
                    meta.update(state='疑似重复分页',previous=seen[signature])
                seen[signature]=url
            stable = {k:meta[k] for k in ('url','final_url','input','sha256','encoding','template','fetched_at','status')}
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
            if e.code in (401,403,429,503) or e.headers.get('Retry-After'):
                pauses[host]=pause_until(e.headers.get('Retry-After',''),time.time())
                meta.update(state='访问受限',until=pauses[host])
                if e.code in (401,403,429,503):
                    pauses[host]=float('inf')
            e.close()
        except (OSError,ValueError,LookupError,HTTPException,KeyError) as exc:
            meta.update(state='失败',error=str(exc))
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
    parser.add_argument('--offline',action='store_true')
    parser.add_argument('--detail',action='store_true')
    parser.add_argument('--template',nargs=3,metavar=('BLOCK','NAME','TITLE'))
    parser.add_argument('--match',type=re.compile,default=re.compile(''))
    parser.add_argument('--encoding',default='utf-8-sig')
    args=parser.parse_args()
    if args.list and args.html:
        parser.error('--html requires one URL')
    lines=args.list.read_text(encoding='utf-8-sig').splitlines() if args.list else [args.url]
    urls=list(dict.fromkeys(v.strip().split('#')[0] for v in lines if v.strip()))
    if not urls:
        parser.error('empty input')
    return run(args,urls)


if __name__=='__main__':
    raise SystemExit(main())
