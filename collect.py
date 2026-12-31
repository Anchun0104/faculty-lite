"""Faculty Lite 2.0. Read reviewed public HTML links or replay local snapshots."""
import argparse
import base64
import codecs
import hashlib
import json
import re
import threading
import time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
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
RESEARCH_STMT = re.compile(
    r'\b(?:research\s+(?:focuses?|interests?|areas?|includes?|lies?|examines?|investigates?|explores?|aims?|centers?|spans?|agenda|program)|'
    r'specializes?\s+in|work\s+(?:focuses?|examines?|investigates?|develops?)|'
    r'develops?\s+(?:novel|new|algorithms?|methods?|models?|frameworks?|systems?))\b|'
    r'研究方向|研究兴趣|主要研究|长期从事.{0,16}研究',
    re.I,
)
LINK_STUB = re.compile(
    r'^(?:(?:view|see)\s+(?:all\s+|more\s+on\s+)?(?:publications?|personal\s+site(?:\s+for\s+more\s+on\s+publications?)?|google\s+scholar|cv|website)\.?|select)$',
    re.I,
)
UNRELATED = re.compile(r'^(?:courses?|teaching|team|colleagues?|related|recommended|contact|news)(?:\s|:|$)', re.I)
NONRESEARCH = re.compile(r'^(?:(?:academic|administrative|professional) appointments?|professional education|boards|program affiliations|links|advisees)(?:\s|,|:|$)', re.I)
PERSON_FIELD = re.compile(r'(?:person|profile|biograph|directory|faculty|staff|name)',re.I)
PEOPLE_HEADING = re.compile(r'\b(?:faculty|staff|emerit\w*|academic personnel)\b',re.I)
JOB_TEXT = re.compile(r'\b(?:professor|lecturer|instructor|director|coordinator|researcher|research fellow|emerit\w*|chair|dean)\b',re.I)


EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b')
ASSET_EMAIL_TLD = {
    'png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'ico', 'bmp', 'tiff',
    'css', 'js', 'mjs', 'map', 'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx',
    'zip', 'gz', 'tar', 'mp3', 'mp4', 'wav', 'avi', 'mov', 'woff', 'woff2', 'ttf', 'eot',
}
OBFUSCATED_EMAIL_RE = re.compile(
    r'(?:(?P<lopen>[\{\[])\s*(?P<wlocal>[A-Za-z0-9._%+-]+)\s*(?P<lclose>[\}\]])|\b(?P<plocal>[A-Za-z0-9._%+-]+))'
    r'(?P<at>\s*(?:@|[\[\(\{]\s*(?:at|@)\s*[\]\)\}])\s*)'
    r'(?:(?P<dopen>[\{\[])\s*)?'
    r'(?P<domain>(?:[A-Za-z0-9-]+(?:\.|\s*[\[\(\{]\s*(?:dot|\.)\s*[\]\)\}]\s*))+[A-Za-z]{2,})\b'
    r'(?:\s*(?P<dclose>[\}\]]))?',
    re.I,
)
CONTACT_UNRELATED = re.compile(r'^(?:courses?|teaching|team|colleagues?|related|recommended|news)(?:\s|:|$)', re.I)
ATTR_RE = re.compile(r'\[([a-zA-Z0-9_:-]+)(?:([~|^$*]?=)(?:"([^"]*)"|\'([^\']*)\'|([^\]]*)))?\]')


def content(node, evidence=False, exclude_pattern=UNRELATED):
    return clean(content_raw(node, evidence, exclude_pattern))


def content_raw(node, evidence=False, exclude_pattern=UNRELATED):
    parts = [node.text or '']
    excluded = 7
    for child in node:
        if evidence and child.tag in HEADINGS:
            rank = int(child.tag[1])
            if rank<=excluded:
                excluded = rank if exclude_pattern.match(content(child)) else 7
        if excluded<7:
            continue
        value = content_raw(child, evidence, exclude_pattern)
        title_span = node.tag in HEADINGS and bool(
            re.search(r'(?:^|[-_])(?:title|prefix|salutation|honorific|role)(?:$|[-_])', child.get('class', ''), re.I)
        )
        spaced = child.tag in BLOCK_TAGS or child.get('href','').lower().startswith('mailto:') or title_span
        parts.append(f' {value} ' if spaced else value)
        parts.append(child.tail or '')
    return ''.join(parts)


def is_valid_email(addr):
    if not addr or not EMAIL_RE.fullmatch(addr):
        return False
    return addr.rsplit('.', 1)[-1].casefold() not in ASSET_EMAIL_TLD


def decode_cfemail(encoded):
    try:
        raw = bytes.fromhex(encoded.strip())
        if len(raw) > 2:
            addr = bytes(b ^ raw[0] for b in raw[1:]).decode('utf-8')
            if is_valid_email(addr):
                return addr
    except ValueError:
        pass
    return ''


def text_emails(value):
    found = [m for m in EMAIL_RE.findall(value or '') if is_valid_email(m)]
    pairs = {'{': '}', '[': ']'}
    for match in OBFUSCATED_EMAIL_RE.finditer(value or ''):
        lopen, lclose = match.group('lopen'), match.group('lclose')
        dopen, dclose = match.group('dopen'), match.group('dclose')
        if (lopen is not None) != (lclose is not None) or (lopen and pairs[lopen] != lclose):
            continue
        if (dopen is not None) != (dclose is not None) or (dopen and pairs[dopen] != dclose):
            continue
        local = match.group('wlocal') or match.group('plocal')
        at_tok = match.group('at')
        domain_part = match.group('domain')
        if lopen or dopen or any(ch in at_tok + domain_part for ch in '([{'):
            domain = re.sub(r'\s*[\[\(\{]\s*(?:dot|\.)\s*[\]\)\}]\s*', '.', domain_part, flags=re.I)
            candidate = f'{local}@{domain}'
            if is_valid_email(candidate):
                found.append(candidate)
    return found


def unique_emails(items):
    seen = {}
    for addr in items:
        cleaned = re.sub(r'^mailto:\s*', '', (addr or '').strip(), flags=re.I).split('?')[0].strip().rstrip('.,;:')
        if is_valid_email(cleaned):
            seen.setdefault(cleaned.casefold(), cleaned)
    return list(seen.values())


def decode_attr_email(node):
    for u_attr, d_attr in (('data-u', 'data-d'), ('data-user', 'data-domain')):
        u_raw = (node.get(u_attr) or '').strip()
        d_raw = (node.get(d_attr) or '').strip()
        if not u_raw or not d_raw:
            continue
        plain = f'{u_raw}@{d_raw}'
        if is_valid_email(plain):
            return plain
        try:
            u_dec = base64.b64decode(u_raw, validate=True).decode('utf-8').strip()
            d_dec = base64.b64decode(d_raw, validate=True).decode('utf-8').strip()
            candidate = f'{u_dec}@{d_dec}'
            if is_valid_email(candidate):
                return candidate
        except (ValueError, UnicodeDecodeError):
            continue
    return ''


def _explicit_emails(node, scoped=False, exclude_pattern=CONTACT_UNRELATED):
    found = []
    href = node.get('href', '')
    if node.tag == 'a' and href.lower().startswith('mailto:'):
        found.append(href[7:].split('?')[0])
    if node.get('data-cfemail'):
        decoded = decode_cfemail(node.get('data-cfemail', ''))
        if decoded:
            found.append(decoded)
    attr_email = decode_attr_email(node)
    if attr_email:
        found.append(attr_email)
    excluded = 7
    for child in node:
        if scoped and child.tag in HEADINGS:
            rank = int(child.tag[1])
            if rank <= excluded:
                excluded = rank if exclude_pattern.match(content(child)) else 7
        if excluded < 7:
            continue
        found.extend(_explicit_emails(child, scoped=scoped, exclude_pattern=exclude_pattern))
    return found


def node_emails(node, scoped=False):
    explicit = unique_emails(_explicit_emails(node, scoped=scoped, exclude_pattern=CONTACT_UNRELATED))
    if scoped and explicit:
        return explicit
    scan_text = content(node, evidence=scoped, exclude_pattern=CONTACT_UNRELATED)
    return unique_emails([*explicit, *text_emails(scan_text)])


def _split_selector_union(selector):
    parts, buf = [], []
    depth, quote = 0, None
    for ch in selector:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'") and depth > 0:
            quote = ch
            buf.append(ch)
        elif ch == '[':
            depth += 1
            buf.append(ch)
        elif ch == ']' and depth > 0:
            depth -= 1
            buf.append(ch)
        elif ch == ',' and depth == 0:
            part = ''.join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_selector_steps(selector):
    steps, buf = [], []
    depth, quote = 0, None
    for ch in selector.strip():
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'") and depth > 0:
            quote = ch
            buf.append(ch)
        elif ch == '[':
            depth += 1
            buf.append(ch)
        elif ch == ']' and depth > 0:
            depth -= 1
            buf.append(ch)
        elif depth == 0 and ch == '>':
            if buf:
                steps.append(''.join(buf))
                buf = []
            steps.append('>')
        elif depth == 0 and ch.isspace():
            if buf:
                steps.append(''.join(buf))
                buf = []
        else:
            buf.append(ch)
    if depth != 0 or quote is not None:
        return []
    if buf:
        steps.append(''.join(buf))
    return steps


def match_simple(node, selector):
    for m in ATTR_RE.finditer(selector):
        attr, op, dq, sq, raw = m.groups()
        val = dq if dq is not None else (sq if sq is not None else (raw or ''))
        actual = node.get(attr)
        if actual is None:
            return False
        if op == '=' and actual != val:
            return False
        if op == '^=' and not actual.startswith(val):
            return False
        if op == '$=' and not actual.endswith(val):
            return False
        if op == '*=' and val not in actual:
            return False
        if op == '~=' and val not in actual.split():
            return False
        if op == '|=' and actual != val and not actual.startswith(val + '-'):
            return False
    rest = ATTR_RE.sub('', selector).strip()
    if not rest:
        return bool(ATTR_RE.search(selector))
    classes = set(node.get('class', '').split())
    tokens = re.findall(r'[#.]?[a-zA-Z0-9_*-]+', rest)
    if ''.join(tokens) != rest:
        return False
    for tok in tokens:
        if tok.startswith('#'):
            if node.get('id') != tok[1:]:
                return False
        elif tok.startswith('.'):
            if tok[1:] not in classes:
                return False
        elif tok != '*' and node.tag != tok:
            return False
    return True


def matches(node, selector, parents=None):
    if not selector:
        return False
    union = _split_selector_union(selector)
    if len(union) > 1:
        return any(matches(node, s, parents) for s in union)
    steps = _split_selector_steps(union[0] if union else '')
    if not steps or not match_simple(node, steps[-1]):
        return False
    if len(steps) == 1:
        return True
    if parents is None:
        return False
    cur = node
    idx = len(steps) - 2
    while idx >= 0:
        if steps[idx] == '>':
            idx -= 1
            if idx < 0 or cur not in parents or not match_simple(parents[cur], steps[idx]):
                return False
            cur = parents[cur]
        else:
            anc = parents.get(cur)
            while anc is not None and not match_simple(anc, steps[idx]):
                anc = parents.get(anc)
            if anc is None:
                return False
            cur = anc
        idx -= 1
    return True


def ignored(node):
    return (node.tag in ('script','style','noscript','template','nav','footer','aside','head')
            or 'hidden' in node.attrib or node.get('aria-hidden') == 'true'
            or node.get('role') in ('navigation','complementary','contentinfo','banner')
            or re.search(r'\bbreadcrumbs?\b',' '.join(node.get(k,'') for k in ('class','id','aria-label')),re.I)
            or any(re.fullmatch(r'(?:related|recommend(?:ed|ations)?|team|colleagues|courses)(?:[-_](?:people|content|list|members|section|profiles))*', c, re.I)
                   for c in node.get('class','').split()))


def prune_ignored(parent):
    i = 0
    while i < len(parent):
        node = parent[i]
        if ignored(node):
            sep = ' ' if node.tag in BLOCK_TAGS else ''
            tail = (sep + node.tail) if node.tail else sep
            if tail:
                if i > 0:
                    parent[i - 1].tail = (parent[i - 1].tail or '') + tail
                else:
                    parent.text = (parent.text or '') + tail
            parent.remove(node)
        else:
            prune_ignored(node)
            i += 1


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


def profile_anchor(a):
    try:
        href = urlsplit(a.get('href',''))
    except ValueError:
        return False
    return bool(re.search(r'/(?:people|person|profiles?|faculty|staff|biograph(?:y|ies))/[^/]+/?$',href.path,re.I)
                or re.search(r'(?:^|&)(?:id|person|faculty|uid)=[^&]+',href.query,re.I))


def directory_candidates(root, candidates, explicit):
    inferred, suggestions, rich_titles = set(), [], {}
    covered = {n for node,_,_ in candidates for n in node.iter()}
    mains = [n for n in root.iter() if n.tag=='main' or n.get('role')=='main']
    scope = {n for main in mains for n in main.iter()} if mains else set(root.iter())

    title_sel = '.job-title,.position,.person-title,.title'
    if not explicit:
        for n in root.iter('article'):
            if n not in scope or n in covered:
                continue
            names = [h for h in n.iter() if h.tag in HEADINGS and
                     re.search(r'(?:^|[-_])name(?:\s|$)',h.get('class',''),re.I)]
            if len(names)==1 and PERSON_FIELD.search(n.get('class','')) and not covered.intersection(n.iter()):
                h = names[0]
                classes = [c for c in h.get('class','').split() if re.search(r'(?:^|[-_])name$',c,re.I)]
                roles = {c for node in n.iter() if node.tag in ('p','em','span','div') for c in node.get('class','').split()
                         if re.search(r'(?:^|[-_])(?:title|position|role)$',c,re.I)}
                role = ','.join('.'+r for r in sorted(roles)) if roles else title_sel
                name = '.'+classes[0]
                candidates.append((n,name,role))
                suggestion = ['article.'+n.get('class','').split()[0],name,role]
                if suggestion not in suggestions:
                    suggestions.append(suggestion)
                inferred.add(n)
                covered.update(n.iter())

    for parent in root.iter():
        if parent not in scope or parent in covered:
            continue
        groups = {}
        people_section = False
        for node in parent:
            if node.tag in HEADINGS:
                people_section = bool(PEOPLE_HEADING.search(content(node)))
            if node in covered or node.tag in HEADINGS:
                continue
            if people_section and node.tag in ('strong','b','p'):
                lead = node if node.tag in ('strong','b') else next(iter(node),None)
                if lead is not None and lead.tag=='a' and lead.get('href','').casefold().startswith('mailto:'):
                    lead = next(iter(lead),None)
                anchors = list(node.iter('a'))
                title = clean((lead.tail or '') if lead is not None else '')
                if (lead is not None and lead.tag in ('strong','b') and len(anchors)==1
                        and content(lead) and (JOB_TEXT.search(title) or profile_anchor(anchors[0])
                                               or anchors[0].get('href','').casefold().startswith('mailto:'))):
                    name_sel = lead.tag if lead is not node else 'a'
                    rich_titles[node]=title if JOB_TEXT.search(title) else ''
                    candidates.append((node,name_sel,title_sel))
                    inferred.add(node)
                    continue
            if explicit or node.tag not in ('li','div','article','section') or covered.intersection(node.iter()):
                continue
            headings = [h for h in node.iter() if h.tag in HEADINGS]
            anchors = [a for a in node if a.tag=='a']
            if len(headings)==1 and (PERSON_FIELD.search(node.get('class',''))
                                     or any(profile_anchor(a) for a in headings[0].iter('a'))
                                     or any(JOB_TEXT.search(content(c)) for c in node if c.tag in ('p','em'))):
                groups.setdefault((node.tag,node.get('class',''),headings[0].tag),[]).append(node)
            elif node.tag=='li' and len(anchors)==1 and profile_anchor(anchors[0]):
                groups.setdefault(('li',node.get('class',''),'a'),[]).append(node)
        for (tag,cls,name_sel), group in groups.items():
            if len(group)>=2:
                inferred.update(group)
                candidates.extend((n,name_sel,title_sel) for n in group)
                selector = tag+'.'+cls.split()[0] if cls.strip() else tag
                suggestion = [selector,name_sel,title_sel]
                if suggestion not in suggestions:
                    suggestions.append(suggestion)
    return inferred,suggestions,rich_titles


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
    prune_ignored(page.root)
    links, people, text = {}, [], []
    mail = node_emails(page.root, scoped=False)
    candidates = []
    parents = {child:parent for parent in page.root.iter() for child in parent}
    table_fields = {}
    for node in page.root.iter():
        href = node.get('href','')
        if node.tag == 'a' and not href.lower().startswith('mailto:'):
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
            if not matches(node, template[0], parents):
                continue
            name_sel, title_sel = template[1:]
        elif node.tag == 'tr':
            if not list(node.iter('td')):
                continue
            name_sel, title_sel = '.link-name', '.type'
        elif matches(node,'.card-body', parents):
            name_sel, title_sel = ('.fn' if any(matches(x,'.fn', parents) for x in node.iter()) else '.card-title'), '.title'
        elif matches(node,'.media-body', parents):
            name_sel, title_sel = '.media-heading', 'p'
        else:
            continue
        candidates.append((node, name_sel, title_sel))
    inferred = set()
    suggestions = []
    rich_titles = {}
    if detail:
        if not template and not candidates:
            scopes = [n for n in page.root.iter() if n.tag == 'main' or n.get('role') == 'main']
            if not scopes:
                scopes = list(page.root.iter('article'))
            if len(scopes) == 1 and len(list(scopes[0].iter('h1'))) == 1:
                candidates.append((scopes[0], 'h1', '.job-title'))
    else:
        inferred,suggestions,rich_titles = directory_candidates(page.root,candidates,bool(template))
    position = {n:i for i,n in enumerate(page.root.iter())}
    candidates.sort(key=lambda item:position[item[0]])
    scopes = {n for n, _, _ in candidates}
    for node, name_sel, title_sel in candidates:
        original = node
        local_parents = parents
        if template and node.tag in HEADINGS and matches(node,name_sel,parents):
            siblings = list(parents[node])
            boundary = int(node.tag[1])
            group = Element('section')
            group.append(node)
            for sibling in siblings[siblings.index(node)+1:]:
                if sibling in scopes or sibling.tag in HEADINGS and int(sibling.tag[1])<=boundary:
                    break
                group.append(sibling)
            node = group
            local_parents = {**parents, **{c: group for c in group}}
        names = [x for x in node.iter() if matches(x, name_sel, local_parents)]
        titles = [x for x in node.iter() if matches(x, title_sel, local_parents)]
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
        title = rich_titles.get(node,'')
        if titles:
            title = ' / '.join(dict.fromkeys(v for t in titles
                                if (v := clean(t.text or '') if t.tag=='p' and t.find('small') is not None else content(t))))
        urls = {link(base,a.get('href','')) for n in names for a in n.iter('a')} - {''}
        scoped = [x for x in node.iter() if matches(x,body_selector,local_parents)] if body_selector else [node]
        contacts = node_emails(node, scoped=True)
        if len(contacts) > 1 and detail and body_selector and scoped:
            scoped_contacts = unique_emails(addr for s in scoped for addr in node_emails(s, scoped=True))
            if len(scoped_contacts) == 1:
                contacts = scoped_contacts
        if len(contacts) > 1 and detail and base:
            b_host = (urlsplit(base).hostname or '').casefold().removeprefix('www.')
            org_contacts = [
                c for c in contacts
                if (eh := c.rsplit('@', 1)[-1].casefold()) and b_host
                and (eh == b_host or b_host.endswith('.' + eh) or eh.endswith('.' + b_host))
            ]
            if len(org_contacts) == 1:
                contacts = org_contacts
        contact_conflict = len(contacts)>1
        ambiguous = (not name or len(names)!=1 or len(urls)>1 or (contact_conflict and not (detail and body_selector))
                     or any(child is not original and child in scopes for child in node.iter()))
        passages = []
        for scope in scoped:
            full_paras, extracts = sections(scope, bool(body_selector))
            if detail and not body_selector:
                bio_hits = [p for p in full_paras if RESEARCH_STMT.search(p)]
                cleaned_extracts = [p for p in extracts if not LINK_STUB.fullmatch(p.strip())]
                passages.extend([*bio_hits, *cleaned_extracts])
            else:
                passages.extend(extracts or ([content(scope)] if body_selector and not len(scope) and content(scope) else []))
        value = content(node,True) if not body_selector else clean(' '.join(content(s,True) for s in scoped))
        if node in rich_titles and node.tag in ('strong','b') and title:
            value = clean(f'{value} {title}')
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
                name = clean(p['name']) if isinstance(p.get('name'), str) else ''
                raw_jobs = [p['jobTitle']] if isinstance(p.get('jobTitle'), str) else (
                    [v for v in p.get('jobTitle', []) if isinstance(v, str)] if isinstance(p.get('jobTitle'), list) else [])
                title = ' / '.join(dict.fromkeys(clean(v) for v in raw_jobs if clean(v)))
                description = clean(p['description']) if isinstance(p.get('description'), str) else ''
                raw_emails = [p['email']] if isinstance(p.get('email'), str) else (
                    [v for v in p.get('email', []) if isinstance(v, str)] if isinstance(p.get('email'), list) else [])
                p_emails = unique_emails([*raw_emails, *text_emails(description)])
                mail = unique_emails([*mail, *p_emails])
                email_conflict = len(p_emails) > 1
                raw_url = p['url'] if isinstance(p.get('url'), str) else ''
                people.append(dict(block=len(people),name=name,title=title,
                                   url=link(base,raw_url),mailto=[] if email_conflict or not name else p_emails,
                                   text=clean(f'{name} {title} {description}'),
                                   passages=[description] if name and description else [],
                                   state='候选' if name and not email_conflict else '边界待核',
                                   reason='多个邮箱待核' if email_conflict else ('' if name else '姓名、链接或人员边界待核')))
    return dict(links=links, text=text, mailto=unique_emails(mail), people=people,
                pagination=pagination,suggested_templates=suggestions)


META_CHARSET_RE = re.compile(
    rb'<meta\b[^>]*?\bcharset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)|'
    rb'<\?xml\b[^>]*?\bencoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']',
    re.I,
)
ENCODING_ALIASES = {
    'gb2312': 'gb18030',
    'gbk': 'gb18030',
    'gb_2312': 'gb18030',
    'gb_2312-80': 'gb18030',
    'iso-8859-1': 'cp1252',
    'iso8859-1': 'cp1252',
    'latin1': 'cp1252',
    'latin-1': 'cp1252',
}


def normalize_encoding(name):
    if not name:
        return None
    mapped = ENCODING_ALIASES.get(name.strip().lower(), name.strip())
    try:
        codecs.lookup(mapped)
        return mapped
    except LookupError:
        return None


def sniff_encoding(raw, header_charset=None, default_encoding='utf-8-sig',
                   explicit_override=None, source_format='html'):
    if explicit_override:
        return explicit_override
    if raw.startswith(b'\xef\xbb\xbf'):
        return 'utf-8-sig'
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return 'utf-16'
    candidates = []
    if header_charset:
        norm = normalize_encoding(header_charset)
        if norm:
            candidates.append(norm)
    if source_format == 'html':
        for m in META_CHARSET_RE.finditer(raw[:8192]):
            raw_name = (m.group(1) or m.group(2)).decode('ascii', 'ignore')
            norm = normalize_encoding(raw_name)
            if norm and norm not in candidates:
                candidates.append(norm)
    if default_encoding and default_encoding not in candidates:
        candidates.append(default_encoding)
    for enc in candidates:
        try:
            raw.decode(enc)
            return enc
        except (UnicodeDecodeError, LookupError):
            continue
    return candidates[0] if candidates else default_encoding


def decompress_body(raw, content_encoding, limit=16_000_000):
    ce = (content_encoding or '').strip().lower()
    if not ce or ce == 'identity':
        return raw
    if 'gzip' in ce:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(raw, limit + 1)
        if len(out) > limit or dec.unconsumed_tail:
            raise ValueError('over 16 MB')
        tail = dec.flush()
        if len(out) + len(tail) > limit:
            raise ValueError('over 16 MB')
        return out + tail
    if 'deflate' in ce:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                dec = zlib.decompressobj(wbits)
                out = dec.decompress(raw, limit + 1)
                if len(out) > limit or dec.unconsumed_tail:
                    raise ValueError('over 16 MB')
                tail = dec.flush()
                if len(out) + len(tail) > limit:
                    raise ValueError('over 16 MB')
                return out + tail
            except zlib.error:
                continue
        raise ValueError('invalid deflate stream')
    raise ValueError(f'unsupported content-encoding: {ce}')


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


class RequestHistory:
    def __init__(self, index=None, max_host_403=3):
        self.entries, self.files, self.cache, self.pauses, self.seen = {}, {}, {}, {}, {}
        self.attempts = Counter()
        self.last = 0
        self.host_last = {}
        self.host_ok = Counter()
        self.host_forbidden = Counter()
        self.blocked_urls = set()
        self.max_host_403 = max(1, int(max_host_403))
        if index is not None and index.is_file():
            with index.open(encoding='utf-8-sig') as log:
                for line in log:
                    if line.strip():
                        self.add(json.loads(line))

    def add(self, entry):
        url = entry['url']
        if not link('',url):
            return
        host = urlsplit(url).hostname
        if entry.get('requested'):
            self.attempts[url] += 1
            finished = entry.get('request_finished', 0)
            self.last = max(self.last, finished)
            self.host_last[host] = max(self.host_last.get(host, 0), finished)
        if entry.get('state')!='未请求' or url not in self.entries:
            self.entries[url]=entry
        if entry.get('file'):
            self.files[entry['file']]=entry
        if entry.get('until') is not None:
            self.pauses[host]=max(self.pauses.get(host,0),entry['until'])
        status = entry.get('status')
        if entry.get('restriction'):
            self.blocked_urls.add(url)
            self.pauses[host]=float('inf')
        elif status == 200:
            self.host_ok[host] += 1
            self.host_forbidden[host] = 0
        elif status in (401, 403):
            self.blocked_urls.add(url)
            self.host_forbidden[host] += 1
            if self.host_ok[host] == 0 or self.host_forbidden[host] >= self.max_host_403:
                self.pauses[host]=float('inf')
        if entry.get('input') and entry.get('sha256') and not entry.get('restriction'):
            self.cache[url]=entry
        if entry.get('page_signature') and entry.get('state')!='疑似重复分页':
            self.seen.setdefault(entry['page_signature'],url)

    def access(self, url, retry_404=False, offline=False):
        meta = self.entries.get(url,{})
        status = meta.get('status')
        until = self.pauses.get(urlsplit(url).hostname,0)
        if self.attempts[url]>=3 or meta.get('reason')=='已达三次请求上限':
            return '已达三次请求上限'
        if (until==float('inf') or url in self.blocked_urls
                or meta.get('reason') in ('访问受限','等待或访问限制')
                or meta.get('state')=='访问受限' and status is None and not until):
            return '访问受限'
        if meta.get('state')=='重定向待核' or status is not None and 300<=status<400:
            return '重定向待核'
        if until>time.time():
            return '暂时等待'
        if offline:
            return '离线未命中'
        if (status==404 or meta.get('reason','').startswith('已有404')) and not retry_404:
            return '已有404，明确指定后可重试'
        if meta.get('requested') or meta.get('state') in ('请求失败','响应异常','访问受限'):
            return '可重试失败'
        return '可以继续访问'


def run(args, urls, history=None):
    urls = list(dict.fromkeys(u for url in urls if (u := url.split('#', 1)[0].strip())))
    folder = args.out
    folder.mkdir(parents=True, exist_ok=True)
    index = folder/'index.jsonl'
    if history is None:
        history = RequestHistory(index, max_host_403=getattr(args, 'max_host_403', 3))
    counts = Counter()
    opener = build_opener(ReviewRedirect)
    host_mono = {}
    state_lock = threading.Lock()
    parser_hash = sha(Path(__file__).read_bytes())
    source_format = getattr(args,'source_format','html')
    delay = getattr(args,'delay',1)
    override = getattr(args,'encoding_override',None)
    body_selector = getattr(args,'body_selector',None)

    def process_one(url):
        start = time.perf_counter()
        meta = dict(url=url,final_url=url,status=None,fetched_at=None,requested=False)
        try:
            if not link('',url):
                raise ValueError('invalid public URL')
            host = urlsplit(url).hostname
            with state_lock:
                old = history.cache.get(url,{})
            if args.html:
                raw = args.html.read_bytes()
                key = sha(raw)
                date = getattr(args,'fetched_at',None)
                enc = (sniff_encoding(raw, default_encoding=args.encoding, explicit_override=override,
                                      source_format=source_format)
                       if override is None and args.encoding == 'utf-8-sig' else args.encoding)
                meta.update(original=str(args.html),encoding=enc,
                            fetched_at=date,source_format=source_format)
                if (old.get('sha256')==key and old.get('fetched_at')==date
                        and old.get('encoding')==enc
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
                key = sha(raw)
                if key!=old['sha256']:
                    raise ValueError('cache checksum mismatch')
                meta.update(status=old['status'],final_url=old['final_url'],fetched_at=old['fetched_at'],
                            encoding=override if override is not None else old.get('encoding',args.encoding),cached=True,
                            source_format=old.get('source_format','html'))
            else:
                with state_lock:
                    access = history.access(url,getattr(args,'retry_failed',False),args.offline)
                    host_last = history.host_last.get(host, 0)
                    last_mono = host_mono.get(host, 0)
                if access not in ('可以继续访问','可重试失败'):
                    meta.update(state='未请求',reason=access)
                    return
                wait = max(0, last_mono + delay - time.monotonic(), host_last + delay - time.time())
                if wait > 0:
                    time.sleep(wait)
                meta.update(requested=True,attempted_at=datetime.now(timezone.utc).isoformat())
                try:
                    req = Request(url, headers={
                        'User-Agent': 'Faculty-Lite/2.0',
                        'Accept-Encoding': 'gzip, deflate',
                    })
                    with opener.open(req, timeout=25) as res:
                        header_charset = res.headers.get_content_charset()
                        content_encoding = res.headers.get('Content-Encoding', '')
                        meta.update(status=res.status,final_url=res.url,fetched_at=datetime.now(timezone.utc).isoformat())
                        media=res.headers.get_content_type()
                        if res.status!=200 or media not in ('text/html','application/xhtml+xml','application/json','application/ld+json'):
                            raise ValueError('check response type or partial body')
                        meta['source_format']='html' if media in ('text/html','application/xhtml+xml') else 'json'
                        raw=res.read(16_000_001)
                        if len(raw)>16_000_000:
                            raise ValueError('over 16 MB')
                        raw = decompress_body(raw, content_encoding, 16_000_000)
                        meta['encoding'] = sniff_encoding(
                            raw, header_charset=header_charset, default_encoding=args.encoding,
                            explicit_override=override, source_format=meta['source_format'],
                        )
                finally:
                    with state_lock:
                        host_mono[host] = time.monotonic()
                    meta['request_finished']=time.time()
                key = sha(raw)
            meta.update(sha256=key,input=old['input'] if meta.get('cached')
                        else key+('.json.raw' if meta['source_format']=='json' else '.html'))
            if not meta.get('cached'):
                with state_lock:
                    save(folder/meta['input'],raw)
            parse=time.perf_counter()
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
            meta['pending']=sum(p['state']!='候选' for p in result['people'])
            if meta['pending']:
                meta['state']='边界待核'
            if args.detail and result['people'] and not meta['pending'] and not any(p['passages'] for p in result['people']):
                meta.update(state='待检查正文',reason='人员已定位，未提取到相关段落')
                if body_selector and not any(p['text'] for p in result['people']):
                    meta['state']='正文为空'
            if result['people'] and not args.detail:
                ordered=[(p['name'],p['title'],p['url']) for p in result['people']]
                signature=sha(json.dumps(ordered,ensure_ascii=False).encode())
                meta['page_signature']=signature
                with state_lock:
                    if signature in history.seen and history.seen[signature]!=url:
                        meta.update(state='疑似重复分页',previous=history.seen[signature])
            stable = {k:meta[k] for k in ('url','final_url','input','sha256','encoding','template','fetched_at',
                                         'status','detail','source_format','body_selector')}
            if meta.get('reused'):
                meta['file']=file
            else:
                data=json.dumps({**stable,**result},ensure_ascii=False).encode()
                meta['file']=sha(data)+'.json'
                with state_lock:
                    save(folder/meta['file'],data)
        except HTTPError as e:
            meta.update(status=e.code,error=str(e),state='请求失败',fetched_at=datetime.now(timezone.utc).isoformat())
            if 300<=e.code<400:
                meta['state']='重定向待核'
            if e.headers.get('Location'):
                meta['redirect']=link(url,e.headers['Location'])
            if e.code in (429,503) or e.headers.get('Retry-After'):
                meta['until']=pause_until(e.headers.get('Retry-After',''),time.time())
            if e.code in (401,403):
                meta['state']='访问受限'
            e.close()
        except (OSError,ValueError,LookupError,HTTPException,KeyError,RecursionError,zlib.error) as exc:
            state = '解析失败' if 'input' in meta else '响应异常' if meta['status'] else (
                '请求失败' if meta['requested'] else '材料异常')
            meta.update(state=state,error=str(exc))
        finally:
            meta['ms']=round((time.perf_counter()-start)*1000,3)
            with state_lock:
                if 'people' in meta:
                    counts['人员块']+=meta['people']
                    counts['待核块']+=meta.get('pending', 0)
                counts[meta.get('state','中断')]+=1
                counts['请求']+=meta['requested']
                counts['缓存']+=int(meta.get('cached',False))
                with index.open('a',encoding='utf8') as log:
                    log.write(json.dumps(meta,ensure_ascii=False)+'\n')
                history.add(meta)

    workers = max(1, int(getattr(args, 'workers', 1)))
    if workers > 1 and not args.html and len(urls) > 1:
        by_host = defaultdict(list)
        for url in urls:
            by_host[urlsplit(url).hostname or ''].append(url)
        if len(by_host) > 1:
            def process_host(queue):
                for u in queue:
                    process_one(u)
            with ThreadPoolExecutor(max_workers=min(workers, len(by_host))) as pool:
                futures = [pool.submit(process_host, queue) for queue in by_host.values()]
                for fut in futures:
                    fut.result()
        else:
            for url in urls:
                process_one(url)
    else:
        for url in urls:
            process_one(url)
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
    parser.add_argument('--workers',type=int,default=1,help='跨不同域名并发抓取线程数（同域名始终串行限速）')
    parser.add_argument('--max-host-403',type=int,default=3,help='已正常响应过的域名连续 401/403 达到该次数才熔断整站')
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
    if not 1<=args.workers<=8:
        parser.error('--workers must be between 1 and 8')
    if args.max_host_403 < 1:
        parser.error('--max-host-403 must be at least 1')
    if args.fetched_at:
        if not args.html or not args.fetched_at.tzinfo:
            parser.error('--fetched-at requires local input and timezone')
        args.fetched_at = args.fetched_at.isoformat()
    lines=args.list.read_text(encoding='utf-8-sig').splitlines() if args.list else [args.url]
    urls=list(dict.fromkeys(u for v in lines if (u := v.split('#', 1)[0].strip())))
    if not urls:
        parser.error('empty input')
    return run(args,urls)


if __name__=='__main__':
    raise SystemExit(main())
