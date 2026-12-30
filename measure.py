"""Summarize recorded calls, never estimate missing usage or independent adjudication."""
import argparse
import json
from collections import Counter
from pathlib import Path


def summarize(log):
    calls, stages = {}, {}
    for record in log['calls']:
        key = record['id']
        if not key or (key in calls and calls[key]!=record):
            raise ValueError('调用标识缺失或冲突')
        calls[key] = record
    for record in calls.values():
        stage = stages.setdefault(record['stage'],dict(calls=0,tokens=0,seconds=0))
        for k in ('input','output'):
            if type(record[k]) is not int or record[k]<0:
                raise ValueError('须填实际非负 token')
            stage['tokens']+=record[k]
        if record['seconds'] is None:
            stage['seconds']=None
        elif stage['seconds'] is not None:
            stage['seconds']+=record['seconds']
        stage['calls']+=1
    result = dict(stages=stages,total_tokens=None,accepted_per_hour=None)
    if calls and log.get('complete') is True and all(r.get('source') for r in calls.values()):
        result['total_tokens']=sum(stage['tokens'] for stage in stages.values())
    if 'people' in log:
        n=log['people']
        if type(n) is not int or n<=0:
            raise ValueError('用量分母须为同范围正整数人数')
        result['tokens_per_100']=None if result['total_tokens'] is None else result['total_tokens']*100/n
    if log.get('independent_reference') and log.get('wall_seconds',0)>0 and log.get('accepted',-1)>=0:
        result['accepted_per_hour']=3600*log['accepted']/log['wall_seconds']
    return result


def collection(log, people):
    if type(people) is not int or people<=0:
        raise ValueError('采集人数须为同范围正整数')
    asked = Counter(row['url'] for row in log if row.get('requested') is True)
    cached = sum(row.get('cached') is True for row in log)
    parsed = sum(row.get('reused') is True for row in log)
    parsed_attempts = sum('parser' in row for row in log)
    requests = sum(asked.values())
    return dict(people=people,entries=len(log),requests=requests,
                requests_per_100=requests*100/people,repeated_requests=requests-len(asked),
                distinct_requested=len(asked),raw_cache_hits=cached,
                raw_cache_rate=cached/len(log) if log else None,
                parse_cache_hits=parsed,parse_attempts=parsed_attempts,
                parse_cache_rate=parsed/parsed_attempts if parsed_attempts else None)


def evaluate(predictions, reference, labels):
    """One frozen stratum. Reference includes evidence verdicts for this run."""
    if not predictions or predictions.keys()!=reference.keys():
        raise ValueError('评测人员范围不一致')
    counts = Counter()
    for key,p in predictions.items():
        r = reference[key]
        if not p['token'] or p['token']!=r['token']:
            raise ValueError('评测指纹不一致')
        tags, risks = p['labels'], set(p['risks'])
        if not isinstance(tags,list) or not isinstance(p['risks'],list):
            raise ValueError('标签与提示须为列表')
        if not risks<=set(tags) or len(tags)!=len(set(tags)) or len(tags)>3 or not set(tags)<=labels:
            raise ValueError('候选或风险标签异常')
        if any(type(p[k]) is not bool for k in ('order_pending','disagreement') if k in p):
            raise ValueError('分歧标记须为布尔值')
        counts['tasks']+=bool(risks or p.get('order_pending') or p.get('disagreement'))
        if r['status'] in ('无法判断','证据不足'):
            counts[r['status']]+=1
            continue
        gold, valid = r['labels'],set(r['valid'])
        if (r['status']!='已裁决' or not r['record'].strip()
                or not isinstance(gold,list) or not isinstance(r['valid'],list) or len(set(gold))!=len(gold)
                or len(gold)>3 or not set(gold)<=labels or not valid<=set(gold)&set(tags)):
            raise ValueError('独立裁决记录异常')
        errors=set(tags)-valid
        if len(tags)>1 and valid==set(tags)==set(gold):
            counts['orderable']+=1
            counts['reordered']+=tags!=gold
        counts['blocked']+=len(errors&risks)
        counts.update(pred=len(tags),gold=len(gold),correct=len(valid),filled=bool(valid),
                      false=len(valid&risks),alerts=len(risks),miss=len(errors-risks),errors=len(errors))
        for i,t in enumerate(tags):
            counts[f'n{i+1}']+=1
            counts[f'valid{i+1}']+=t in valid
            counts[f'extra{i+1}']+=t not in gold
            counts[f'hit{i+1}']+=t in valid and gold[i:i+1]==[t]
        if len(gold)>1:
            counts['cross']+=1
            counts['retained']+=valid==set(gold)
    n=len(predictions)
    unknown=counts['无法判断']+counts['证据不足']
    counts['people']=n
    result={'counts':dict(counts),'tasks_per_100':100*counts['tasks']/n,
            'fill_bounds':[counts['filled']/n,(counts['filled']+unknown)/n]}
    for metric,a,b in [('precision','correct','pred'),('recall','correct','gold'),
                       ('order_error','reordered','orderable'),('interception','blocked','errors'),
                       *((f'semantic{i}',f'valid{i}',f'n{i}') for i in range(1,4)),
                       *((f'over{i}',f'extra{i}',f'n{i}') for i in (2,3)),
                       ('false_share','false','alerts'),('false_positive_rate','false','correct'),
                       ('miss_rate','miss','errors'),('retention','retained','cross'),
                       ('fill','filled','people'),('undecided','无法判断','people'),
                       ('insufficient','证据不足','people'),
                       *((f'rank{i}',f'hit{i}',f'n{i}') for i in range(1,4))]:
        result[metric]=counts[a]/counts[b] if counts[b] and (metric!='fill' or not unknown) else None
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log',type=Path)
    options=parser.add_mutually_exclusive_group()
    options.add_argument('--reference',type=Path)
    options.add_argument('--collection-people',type=int)
    parser.add_argument('--vocab',type=Path)
    args=parser.parse_args()
    try:
        raw=args.log.read_text(encoding='utf-8-sig')
        if args.collection_people is not None:
            report=collection([json.loads(line) for line in raw.splitlines() if line.strip()],args.collection_people)
        elif args.reference:
            from work.scholar_audit import read_table,VOCAB
            table=read_table(args.vocab or VOCAB)
            col=table[0].index('专业方向')
            reference=json.loads(args.reference.read_text(encoding='utf-8-sig'))
            report=evaluate(json.loads(raw),reference,{r[col].strip() for r in table[1:]})
        else:
            report=summarize(json.loads(raw))
        print(json.dumps(report,ensure_ascii=False))
    except (ValueError, FileNotFoundError) as exc:
        import sys
        print(f'错误：{exc}', file=sys.stderr)
        raise SystemExit(2)
