"""Plan the next reviewed source per person and reuse the shared collection index."""
import argparse
import json
import re
from pathlib import Path
from types import SimpleNamespace

from collect import link, run
from review import load, require, write


RESULTS = {'充分','不足','低置信','冲突','身份待核','不可用'}


def current(folder):
    index = folder/'index.jsonl'
    entries = {}
    if index.is_file():
        for line in index.read_text(encoding='utf-8-sig').splitlines():
            item = json.loads(line)
            url = item['url']
            if item.get('state')!='未请求' or not entries.get(url,{}).get('file'):
                entries[url] = item
    return entries


def next_sources(people, entries):
    pending, rows = {}, {}
    for key, person in people.items():
        require(key.strip() and person['reason'].strip(),'缺人员键或补查原因')
        items = person['sources']
        require(all(type(s['tier']) is int and 1<=s['tier']<=5 for s in items),'来源级别异常')
        require(len({s['url'] for s in items})==len(items),'同一人员重复来源')
        trail = rows[key] = dict(reason=person['reason'],status='尚未完成',sources=[])
        conflict = person['reason']=='冲突'
        for source in sorted(items,key=lambda s:s['tier']):
            url, tier, channel, match = (source[k] for k in ('url','tier','channel','match'))
            require(link('',url)==url and channel.strip() and match.strip(),'缺已核查来源、渠道或本人绑定依据')
            meta = entries.get(url,{})
            task = {**source,'snapshot':meta.get('file'),'date':meta.get('fetched_at'),
                    'access':meta.get('state','尚未请求'),'http_status':meta.get('status')}
            trail['sources'].append(task)
            decision = source.get('assessment')
            if decision is not None:
                require(decision['result'] in RESULTS and decision['by'].strip() and decision['reason'].strip(),
                        '缺实际补查判断或原因')
                if decision['result']!='不可用':
                    require(meta.get('file') and meta['file']==decision.get('file')
                            and type(decision.get('block')) is int
                            and 0<=decision['block']<meta['people'],'补查判断须绑定当前本人块')
                if decision['result']=='冲突':
                    conflict=True
                    trail['status']='尚未完成'
                if decision['result']=='充分' and (not conflict or decision.get('resolved_conflict') is True):
                    conflict=False
                    trail['status']='候选证据充分'
                continue
            if trail['status']=='候选证据充分':
                continue
            if not meta.get('file') and (not meta or meta.get('state') in ('未请求','请求失败','访问受限')):
                if tier>1:
                    config = (tuple(source.get('template',())),source.get('body'),source.get('detail',True))
                    require(url not in pending or pending[url]==config,'同页模板冲突，须先核定')
                    pending[url]=config
            break
    return rows,pending


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    parser.add_argument('plan',type=Path)
    parser.add_argument('report',type=Path)
    parser.add_argument('--fetch',action='store_true',help='仅请求方案中已核查许可的下一来源')
    parser.add_argument('--delay',type=float,default=1)
    args=parser.parse_args()
    if not 1<=args.delay<float('inf'):
        parser.error('--delay must be at least one second')
    plan=load(args.plan)
    rows,pending=next_sources(plan,current(args.folder))
    if args.fetch:
        groups={}
        for url,(template,body,detail) in pending.items():
            groups.setdefault((template,body,detail),[]).append(url)
        for (template,body,detail),urls in groups.items():
            run(SimpleNamespace(out=args.folder,html=None,encoding='utf-8-sig',match=re.compile(''),
                                template=list(template) if template else None,body_selector=body,
                                detail=detail,offline=False,delay=args.delay),urls)
        rows,pending=next_sources(plan,current(args.folder))
    write(args.report,dict(people=rows,next_urls=list(pending)))
