"""Summarize recorded calls, never estimate missing usage or independent adjudication."""
import argparse
import json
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
        stage['seconds']+=record['seconds']
        stage['calls']+=1
    result = dict(stages=stages,total_tokens=None,accepted_per_hour=None)
    if calls and log.get('complete') is True and all(r.get('source') for r in calls.values()):
        result['total_tokens']=sum(stage['tokens'] for stage in stages.values())
    if log.get('independent_reference') and log.get('wall_seconds',0)>0 and log.get('accepted',-1)>=0:
        result['accepted_per_hour']=3600*log['accepted']/log['wall_seconds']
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log',type=Path)
    args=parser.parse_args()
    print(json.dumps(summarize(json.loads(args.log.read_text(encoding='utf-8-sig'))),ensure_ascii=False))
