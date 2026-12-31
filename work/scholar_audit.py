"""只读检查学者主表与本次快照。行号按 CSV 逻辑记录，从表头 1 起计。"""
import argparse
import csv
import hashlib
import html
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "海外高校学者信息采集与交付通用规则.md"
VOCAB = ROOT / "labels.csv"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_table(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle, strict=True))


def read_snapshot(folder, name):
    if folder is None or not (folder / name).is_file():
        return None
    data = json.loads((folder / name).read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or any(not isinstance(r, dict) for r in data):
        raise ValueError(f"{name} 需要适配为对象数组")
    return data


def normalized(text):
    return re.sub(r"\s+", "", html.unescape(text)).casefold()


def unsupported_basis(row):
    """只匹配完整标签后的证据类型。兼容 V2 三段短格式与历史七段或冒号分隔格式。"""
    for tag in dict.fromkeys(row[12].split("；")):
        if not tag:
            continue
        start = r"(?:^|[\s；])" + re.escape(tag)
        tail = r"(?:（低置信度推断）)?(?:，[^｜\r\n；]+)?(?:｜|；|\r|\n|$)"
        pipe = (r"｜[高中低]｜(?:推断，)?(?:当前(?:具体)?学术(?:岗位|职称)|仅职称|仅岗位|"
                r"当前学术职称的保守推断|当前职称（官方个人页）)" + tail)
        unit_pipe = (r"｜[高中低]｜(?:推断，)?(?:仅(?:单位|院系|系或研究中心)线索|"
                     r"系或研究中心线索)" + tail)
        if re.search(start + pipe, row[13]) or re.search(
                start + r"：低（职称/研究岗位标题(?:，推断)?）(?:，推断)?：", row[13]):
            yield tag, "仅岗位依据"
        if re.search(start + unit_pipe, row[13]) or re.search(
                start + r"：低（系或研究中心线索，推断）：", row[13]):
            yield tag, "仅单位线索"


def appointment_only(row):
    return (label for label, kind in unsupported_basis(row) if kind == "仅岗位依据")


# Only prompts for review. Never assign or reject a subject from these expressions.
CONTEXT = (
    ((), r"\b(?:team (?:with|has) expertise|expertise of (?:our |the )?(?:team|collaborators?)|team members? speciali[sz]e)\b|团队专长", "团队专长须另核本人贡献"),
    ((), r"\b(?:holds?|earned|received|obtained) (?:an? |h(?:is|er) )?(?:Ph\.?D|master|bachelor)|\b(?:Ph\.?D\.?|MSc|BSc) in\b|博士学位", "学位与当前研究分开"),
    ((), r"\b(?:professor of|department of|faculty of|school of|teaches|courses? (?:in|on)|teaching courses)\b|任教于|讲授课程", "职称、院系和授课不能单独证明研究"),
    (('艺术学',), r"\b(?:ceramics?|fib(?:er|re)s?|metals?|metallic)\b|陶瓷|纤维|金属", "区分材料性质与艺术创作"),
    (('设计学',), r"\b(?:(?:study|experimental|trial|structur(?:e|al)|molecular|mechanical|block) designs?|design of experiments)\b|实验设计|试验设计", "区分研究方法、工程设计与设计学贡献"),
    (('材料科学',), r"\b(?:design|marketing|promotional|teaching|educational) materials\b", "区分设计、宣传或教学资料与材料科学"),
    (('机械工程',), r"\b(?:(?:game|brand(?:ing)?) mechanics|mechanics of (?:brand(?:ing)?|identity|language|writing|communication|storytelling|games?))\b|游戏机制|品牌机制", "区分运作机制与机械工程"),
    (('机械工程',), r"\b(?:mechanical engineering (?:congress|conference|symposium)|(?:conference|symposium|congress) on mechanical engineering)\b|机械工程会议", "会议名称不能证明本人研究主线"),
    (('数学',), r"\b(?:math(?:ematics?)? (?:education|teacher|learning)|(?:teaching|learning)(?: of)? (?:calculus|mathematics)|academic writing)\b|数学教育|数学教学", "另核数学理论或方法贡献"),
    (('人工智能','机器学习'), r"\b(?:using|uses?|used|via|with|apply(?:ing)?|applies|employ(?:s|ing)?) (?:\w+ ){0,3}(?:machine learning|deep learning|AI)\b|\bmachine learning[- ]based\b|(?:利用|使用|运用)(?:机器学习|人工智能)", "区分工具使用与算法本身的贡献"),
)


def context_review(tags, tag, quote):
    if '机械工程' in tags and {'艺术学','设计学'}.intersection(tags) and tag in ('艺术学','设计学','机械工程'):
        yield "跨学科组合，逐项核对本人贡献"
    if tag in ('人工智能','机器学习') and {'人工智能','机器学习'}.issubset(tags):
        yield "核对算法与上位方向是否重复"
    for scope,pattern,why in CONTEXT:
        if (not scope or tag in scope) and re.search(pattern,quote,re.I):
            yield why


def subject_review(tags, basis, card_quotes=None):
    """历史七段依据读内嵌摘录；V2 短格式在提供本地 cards.json 时联动核查原文语境。"""
    quotes = defaultdict(list)
    for match in re.finditer(r"(?:^|[\s；])([^｜\n；\s]+)｜[高中低]｜[^｜\n]+｜([^｜\n]+)｜",basis):
        tag,quote = match.groups()
        quotes[tag].append(quote)
    for tag in tags:
        excerpts = quotes[tag] or (card_quotes.get(tag, []) if card_quotes else []) or ['']
        seen_reasons = set()
        for quote in excerpts:
            for why in context_review(tags,tag,quote):
                if why not in seen_reasons:
                    seen_reasons.add(why)
                    yield tag,why


def review_tasks(semantic):
    tasks = {}
    for row, tag, reason in semantic:
        reasons = tasks.setdefault(row, {}).setdefault(tag, [])
        if reason not in reasons:
            reasons.append(reason)
    return tasks


def source_files(profiles):
    by_url = defaultdict(list)
    for p in profiles:
        url = p.get("profileUrl")
        if not url:
            continue
        if p.get("rawFile") and p.get("rawSha256"):
            by_url[url].append((Path(p["rawFile"]), p["rawSha256"].lower()))
        elif p.get("profileRawFile") and p.get("profileHtmlSha256"):
            path = Path(p["profileRawFile"])
            if not path.is_absolute() and len(path.parts) == 1:
                path = Path("raw_profiles") / path
            by_url[url].append((path, p["profileHtmlSha256"].lower()))
    for p in profiles:
        if not p.get("profileUrl") and p.get("url") and p.get("rawFile") and p.get("htmlSha256"):
            by_url[p["url"]].append((Path(p["rawFile"]), p["htmlSha256"].lower()))
    return by_url


def verified_body(folder, item):
    path, expected = item
    path = (path if path.is_absolute() else folder / path).resolve()
    if not path.is_relative_to(folder.resolve()) or not path.is_file():
        return None
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        return None
    return data.decode("utf-8", errors="replace")


def excerpt_checks(folder, profiles, rows, details):
    by_url = source_files(profiles)
    if not by_url:
        return "未检查，缺少原始页面与哈希映射"
    found = skipped = 0
    missing, invalid = [], set()
    for i, row in rows.items():
        tags = row[12].split("；") if row[12] else []
        lines = row[13].splitlines()
        if len(lines) != len(tags) or len(by_url.get(row[10], [])) != 1:
            skipped += len(tags)
            continue
        if not tags:
            continue
        body = verified_body(folder, by_url[row[10]][0])
        if body is None:
            invalid.add(i)
            skipped += len(tags)
            continue
        text = normalized(re.sub(r"<[^>]+>", "", body))
        for tag, line in zip(tags, lines):
            parts = line.split("｜")
            if len(parts) != 7 or parts[0] != tag or parts[6] != row[10] or not parts[3].strip():
                skipped += 1
                continue
            quote = normalized(parts[3]).rstrip("….")
            if not quote:
                skipped += 1
            elif quote in text:
                found += 1
            else:
                missing.append((i, tag))
    return {"匹配项": found, "未匹配项": len(missing), "跳过项": skipped,
            "未匹配定位": missing if details else missing[:3],
            "路径或哈希异常行数": len(invalid), "异常行号": sorted(invalid) if details else sorted(invalid)[:3]}


def snapshot_checks(folder, rows, details, labels, card_quotes=None, card_meta=None, strict_review=False):
    out = {}
    if folder and (folder / "cards.json").is_file():
        cards = json.loads((folder / "cards.json").read_text(encoding="utf-8-sig"))
        if not isinstance(cards, dict) or any(not isinstance(c, dict) for c in cards.values()):
            raise ValueError("cards.json 需要适配为对象映射")
        out["排序待裁决人数"] = sum("unranked" in card for card in cards.values())
        out["逐项未决人数"] = sum("unresolved" in c for c in cards.values())
        out["逐项裁决"] = dict(Counter(d["result"] for c in cards.values()
                                     for d in c.get("adjudication",{}).get("items",{}).values()))
        if len(cards) != len(rows):
            raise ValueError("证据卡人数不符")
        if any(not isinstance(c.get("packet"), dict) or "decision" not in c
               or not isinstance(c.get("row"), list) or len(c["row"]) != 21
               for c in cards.values()):
            raise ValueError("证据卡缺少必要字段（packet/decision/row）")
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from review import classify, expanded_quote_contexts
        if card_meta is not None:
            card_meta["verified"] = True
        verified_quotes = 0
        for i, (key, c) in enumerate(cards.items(), 2):
            is_fast_card = c.get("mode") == "fast_candidate"
            is_strict_card = strict_review or c.get("review_mode") == "strict"
            if is_fast_card and is_strict_card:
                raise ValueError("快速模式证据卡不符合严格双盲模式")
            items, issues = classify(c["packet"], c["decision"], c.get("review"), labels,
                                     c.get("order"), c.get("adjudication"),
                                     fast=is_fast_card, strict_greenlight=is_strict_card)
            identity_blocked = any(str(x).startswith("身份待核 ") for x in c.get("unresolved", []))
            expected_tags = "" if ("unranked" in c or identity_blocked) else "；".join(v["label"] for v in items)
            if (key != c["packet"].get("key") or (issues and "unresolved" not in c)
                    or [str(v).strip() for v in c["row"]] != rows[i]
                    or expected_tags != rows[i][12]):
                raise ValueError("逐标签裁决与主表不符")
            if card_meta is not None:
                card_meta["row_person"][i] = key
                if c.get("review") is None and items:
                    if is_fast_card:
                        card_meta["fast_single"].add((i, key))
                    elif not issues:
                        card_meta["greenlight"].add((i, key))
            active_tags = set(rows[i][12].split("；")) if rows[i][12] else set()
            evidence_list = c["packet"].get("evidence", [])
            if c.get("review") is not None:
                expected_review_ref = "review.json#" + key
            elif is_fast_card:
                expected_review_ref = "fast_single_pass#" + key
            else:
                expected_review_ref = "tiered_greenlight#" + key
            adj_items = c["adjudication"].get("items", {}) if isinstance(c.get("adjudication"), dict) else {}
            for v in items:
                if v["label"] in active_tags:
                    verified_quotes += 1
                    src_idx = v.get("source")
                    ev = evidence_list[src_idx] if isinstance(src_idx, int) and 0 <= src_idx < len(evidence_list) else None
                    if card_meta is not None:
                        locator = (f"{ev['source_url']} block {ev['block']}"
                                   if isinstance(ev, dict) and "source_url" in ev and "block" in ev else None)
                        card_meta["expected_reviews"][(i, v["label"], v["level"])] = {
                            "person": key,
                            "decision": "decision.json#" + key,
                            "review": expected_review_ref,
                            "evidence": ev.get("sha256") if isinstance(ev, dict) else None,
                            "locator": locator,
                            "adjudication": ("adjudication.json#" + key) if v["label"] in adj_items else None,
                        }
                    if card_quotes is not None and v.get("quote"):
                        for ctx_sent in dict.fromkeys([v["quote"], *(expanded_quote_contexts(ev, v["quote"]) if ev else [])]):
                            card_quotes[i][v["label"]].append(ctx_sent)
        out["证据卡原文核对"] = {"匹配项": verified_quotes}
    profiles = read_snapshot(folder, "profile_records.json")
    if profiles is None and folder and (folder / "index.jsonl").is_file():
        profiles = []
        with (folder / "index.jsonl").open(encoding="utf-8-sig") as index:
            for line in index:
                item = json.loads(line)
                if (item.get("file") and item.get("input") and item.get("status") == 200 and item.get("url")
                        and item["url"] == item.get("final_url") and item.get("sha256")):
                    profiles.append(dict(profileUrl=item["url"], rawFile=item["input"], rawSha256=item["sha256"]))
    out["个人页摘录文本比对"] = excerpt_checks(folder, profiles or [], rows, details)
    if profiles and all(isinstance(p.get("profileUrls"), list) for p in profiles):
        sizes = [len(set(p["profileUrls"])) for p in profiles]
        groups = sorted(((i, n) for i, n in enumerate(sizes, 1) if n > 1),
                        key=lambda pair: -pair[1])
        out["多链接身份簇"] = {"组数": len(groups), "涉及链接数之和": sum(n for _, n in groups),
                             "档案序号与链接数": groups if details else groups[:3]}
    else:
        out["多链接身份簇"] = "未检查，缺少可用的合并前后映射"
    failures = read_snapshot(folder, "fetch_failures.json")
    if failures is not None and all("status" in r and
                                    ("error" in r or "attempts" in r) for r in failures):
        bad = [i for i, r in enumerate(failures, 1)
               if (r.get("error") == "reuse_only_unfetched" or r.get("attempts") == 0)
               and not r.get("cached") and r["status"] not in (None, "", 0, "0")]
        out["未请求却记状态码"] = {"条数": len(bad), "失败记录序号": bad if details else bad[:3]}
    else:
        out["未请求却记状态码"] = "未检查，缺少可用的请求记录"
    return out


def columns():
    section = RULES.read_text(encoding="utf-8-sig").split("## 9. 主表固定字段\n")[1].split("\n## 10.")[0]
    return re.findall(r"^\| ([^|]+?) \|", section, re.M)[1:]


def audit(path, vocab=VOCAB, folder=None, details=False, strict_review=False):
    table = read_table(vocab)
    col = table[0].index("专业方向")
    labels = {r[col].strip() for r in table[1:]}
    if not labels or "" in labels or len(labels) != len(table) - 1:
        raise ValueError("词表有空值、重复或无标签")
    header = columns()
    data = read_table(path)
    if len(header) != 21 or not data or data[0] != header:
        raise ValueError("表头与规则第 9 节不符")
    if len(data) < 2 or any(len(r) != 21 for r in data):
        raise ValueError("无数据或存在非 21 列记录")
    rows = {i: [v.strip() for v in r] for i, r in enumerate(data[1:], 2)}
    card_quotes = defaultdict(lambda: defaultdict(list))
    card_meta = {"verified": False, "greenlight": set(), "fast_single": set(),
                 "row_person": {}, "expected_reviews": {}}
    checks = snapshot_checks(folder, rows, details, labels, card_quotes, card_meta, strict_review=strict_review)
    issues = defaultdict(list)
    indices = defaultdict(lambda: defaultdict(list))
    groups = {}
    counts = Counter()
    unsupported = {"仅岗位依据": [], "仅单位线索": []}
    semantic = []
    expected = set()
    rank = {"高": 3, "中": 2, "低": 1}
    for i, r in rows.items():
        def flag(test, reason):
            if test:
                issues[reason].append(i)

        name, title, _, school, faculty, dept, _, email, source, status, url, topic, subject, basis, level, research, pid = r[:17]
        name_key = " ".join(name.casefold().split())
        mail_key = email.casefold()
        for kind, key in [("同名", (name_key,)), ("同邮箱", (mail_key,)), ("同主页", (url,)),
                          ("同编号", (pid,)), ("同名同邮箱同职称", (name_key, mail_key, title.casefold()))]:
            if all(key):
                indices[kind][(school, *key)].append(i)
        flag(not name or not school or not r[2] or not r[17], "缺少身份或名录信息")
        flag(name.casefold() in {"about us", "contact us", "faculty", "staff", "academic staff",
                                  "management team", "honorary doctorates"}, "疑似非个人标题")
        flag(not title or title.casefold() in {"faculty", "academic staff", "research staff"}, "职称空白或泛称")
        flag(re.search(r"\b(?:lounge|dining|office) chair\b", title, re.I), "疑似物品名称混入职称")
        flag(re.search(r"[\w.%+-]+@[\w.-]+\.\w+", faculty + " " + dept), "单位栏出现邮箱")
        flag(faculty and faculty == dept, "学院与下级单位同值")
        flag(email and (not source or "官方明确公开" not in status), "邮箱缺来源或状态不符")
        flag(not email and status.startswith("官方明确公开"), "邮箱空白但标为公开")
        tags = subject.split("；") if subject else []
        semantic.extend((i, tag, why) for tag, why in subject_review(tags, basis, card_quotes.get(i)))
        for tag, kind in unsupported_basis(r):
            unsupported[kind].append((i, tag))
        counts["非空方向行"] += bool(tags)
        counts["非空邮箱行"] += bool(email)
        counts["标签项"] += len(tags)
        counts["总体高置信行"] += level == "高"
        flag(len(tags) > 3 or len(tags) != len(set(tags)) or not set(tags) <= labels, "标签数量、重复或词表异常")
        flag(tags and not topic, "有标签无概述")
        flag(tags and (not basis or not research), "有标签缺依据或研究来源")
        flag(not tags and (basis or level != "待核查"), "空标签与依据或等级不一致")
        levels = []
        for tag in tags:
            hits = re.findall(r"(?:^|[\s；])" + re.escape(tag) + r"｜(高|中|低)｜", basis)
            if len(hits) == 1:
                levels.append(hits[0])
                expected.add((i, tag, hits[0]))
        flag(len(levels) != len(tags) or (levels and min(levels, key=rank.get) != level),
             "逐标签等级或总体等级异常")
    for kind, index in indices.items():
        duplicates = [g for g in index.values() if len(g) > 1]
        if not duplicates:
            continue
        groups[kind] = {"组数": len(duplicates), "行数": sum(map(len, duplicates)),
                        "不同编号组": sum(len({rows[i][16] for i in g if rows[i][16]}) > 1 for g in duplicates),
                        "方向不一致组": sum(len({rows[i][12] for i in g}) > 1 for g in duplicates),
                        "行号": duplicates if details else [g[:5] for g in duplicates[:2]]}
    reviews = read_snapshot(folder, "label_reviews.json")
    csv_sha = digest(path)
    if reviews is None:
        checks["逐标签复核"] = "未检查，未提供标准复核索引，须查等价原记录"
    else:
        actual = Counter()
        invalid = []
        greenlight = double_blind = fast_single = 0
        for j, item in enumerate(reviews, 1):
            key = (item.get("row"), item.get("label"), item.get("level"))
            fields = ("person", "decision", "review", "evidence", "locator")
            if (type(key[0]) is not int or not all(isinstance(x, str) for x in key[1:])
                    or item.get("csv_sha256") != csv_sha or item.get("result") != "通过"
                    or any(not isinstance(item.get(k), str) or not item[k].strip() for k in fields)
                    or item["decision"].strip() == item["review"].strip() or key not in expected):
                invalid.append(j)
                continue
            person_key = item["person"].strip()
            review_ref = item["review"].strip()
            is_greenlight = review_ref.startswith("tiered_greenlight#")
            is_fast = review_ref.startswith("fast_single_pass#")
            if is_greenlight and review_ref != "tiered_greenlight#" + person_key:
                invalid.append(j)
                continue
            if is_fast and review_ref != "fast_single_pass#" + person_key:
                invalid.append(j)
                continue
            if card_meta["verified"]:
                exp = card_meta["expected_reviews"].get(key)
                actual_adj = item.get("adjudication")
                adj_ok = (
                    (isinstance(actual_adj, str) and actual_adj.strip() == exp["adjudication"])
                    if exp and exp["adjudication"] is not None
                    else (actual_adj is None or actual_adj == "")
                )
                if (exp is None
                        or card_meta["row_person"].get(key[0]) != person_key
                        or person_key != exp["person"]
                        or item["decision"].strip() != exp["decision"]
                        or review_ref != exp["review"]
                        or (exp["evidence"] is not None and item["evidence"].strip() != exp["evidence"])
                        or (exp["locator"] is not None and item["locator"].strip() != exp["locator"])
                        or not adj_ok
                        or is_greenlight != ((key[0], person_key) in card_meta["greenlight"])
                        or is_fast != ((key[0], person_key) in card_meta["fast_single"])):
                    invalid.append(j)
                    continue
            actual[key] += 1
            if is_greenlight:
                greenlight += 1
            elif is_fast:
                fast_single += 1
            else:
                double_blind += 1
        missing = sorted(k for k in expected if actual[k] != 1)
        checks["逐标签复核"] = {"唯一匹配项": sum(n == 1 for n in actual.values()),
                              "双盲复核项": double_blind, "绿通单判审计项": greenlight,
                              "快速模式初判项": fast_single,
                              "未匹配或重复项": counts["标签项"] - sum(n == 1 for n in actual.values()),
                              "缺口样例": missing if details else missing[:3],
                              "无效索引条数": len(invalid), "无效索引序号": invalid if details else invalid[:3]}
    return {"主表": path.name, "sha256": csv_sha, "规则sha256": digest(RULES),
            "学科语境待复核": {"行数": len({i for i, _, _ in semantic}),
                             "按人任务": review_tasks(semantic) if details else None,
                             "标签项数": len({(i, t) for i, t, _ in semantic}),
                             "行号标签及原因": semantic if details else semantic[:5]},
            **{kind: {"行数": len({i for i, _ in pairs}), "标签数": len(pairs),
                      "行号及标签": pairs if details else pairs[:3]} for kind, pairs in unsupported.items()},
            "词表sha256": digest(vocab), "词表标签数": len(labels),
            "数据行": len(rows), **counts, "非空占比": round(counts["非空方向行"] / len(rows), 6),
            "异常线索": {k: {"数量": len(v), "行号": v if details else v[:3]} for k, v in issues.items()},
            "重复线索": groups, "快照检查": checks,
            "边界": "仅核对记录和索引。未判定真实身份、证据语义、有效填充率或全校覆盖率。"}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--vocab", type=Path, default=VOCAB)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--gate", action="store_true", help="缺少审计材料、仅岗位或单位线索写入标签、存在未决项或含未放行的快速模式初判项时返回非零状态")
    parser.add_argument("--allow-fast", action="store_true", help="配合 --gate 放行单会话快速模式（初判候选版）标签，仍阻断其余结构、材料缺失与依据异常")
    parser.add_argument("--strict-review", action="store_true", help="按最严双盲模式重放证据卡校验（拒绝任何未双盲的多方向单判绿通或快速模式项）")
    args = parser.parse_args()
    if args.snapshot and not args.snapshot.is_dir():
        parser.error("快照目录不存在")
    if args.strict_review and args.allow_fast:
        parser.error("--strict-review 与 --allow-fast 不能同时使用")
    try:
        result = audit(args.csv, args.vocab, args.snapshot, args.details, strict_review=args.strict_review)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(3 if args.gate else 2)
    index = result["快照检查"]["逐标签复核"]
    gate_reasons = []
    if args.gate:
        if not args.snapshot:
            gate_reasons.append("缺少快照目录（--snapshot）")
        else:
            if not isinstance(index, dict):
                gate_reasons.append("缺少逐标签复核索引（label_reviews.json）")
            if not (args.snapshot / "cards.json").is_file():
                gate_reasons.append("缺少本地证据卡（cards.json）")
            elif "证据卡原文核对" not in result["快照检查"]:
                gate_reasons.append("本地证据卡未完成完整性核验（cards.json）")
        if isinstance(index, dict):
            if index["未匹配或重复项"] or index["无效索引条数"]:
                gate_reasons.append("逐标签复核索引存在未匹配、重复或无效条数")
            if not args.allow_fast and index.get("快速模式初判项"):
                gate_reasons.append("包含快速模式初判项，未传 --allow-fast 禁止通过门禁")
        if result["快照检查"].get("排序待裁决人数"):
            gate_reasons.append("存在排序待裁决人数")
        if result["快照检查"].get("逐项未决人数"):
            gate_reasons.append("存在逐项未决人数")
        if "标签数量、重复或词表异常" in result["异常线索"]:
            gate_reasons.append("存在标签数量、重复或词表异常")
        if any(result[k]["标签数"] for k in ("仅岗位依据", "仅单位线索")):
            gate_reasons.append("存在仅岗位依据或仅单位线索标签")
        if gate_reasons:
            result["门禁阻断原因"] = gate_reasons
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if gate_reasons:
        sys.exit(3)
