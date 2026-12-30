"""以合成主表检验结构异常和复核索引，完全不写入学校目录。"""
import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from work.scholar_audit import audit, digest, subject_review
except ImportError:
    from scholar_audit import audit, digest, subject_review


class AuditTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "sample.csv"
        self.vocab = self.root / "labels.csv"
        self.vocab.write_text("专业方向\n化学\n生物化学\n", encoding="utf-8-sig")
        self.header = ("姓名|职称原文|标准化人员类型|学校|学院|系或研究中心|校区|邮箱|邮箱来源 URL|邮箱核查状态|"
                       "个人主页 URL|研究主题概述|学科方向|分类依据|分类置信度|研究来源 URL|官方人员 ID|"
                       "名录来源 URL|抓取日期|最近核查日期|备注").split("|")
        self.row = ["测试甲", "Professor", "教师", "示例大学", "理学院", "化学系", "", "a@example.org",
                    "https://example.org/a", "官方明确公开", "https://example.org/a", "合成样例",
                    "化学；生物化学", "化学｜高｜示例\n生物化学｜中｜示例", "中", "https://example.org/a",
                    "001", "https://example.org", "2026-12-14", "2026-12-14", ""]
        self.write(self.row)

    def write(self, *rows):
        with self.path.open("w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows([self.header, *rows])

    def save(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def check(self):
        return audit(self.path, self.vocab, self.root, True)

    def test_missing_index_and_substrings(self):
        report = self.check()
        self.assertEqual(report["异常线索"], {})
        self.assertIn("未检查", report["快照检查"]["逐标签复核"])

    def test_interdisciplinary_review_does_not_delete(self):
        tags = ["艺术学", "设计学", "机械工程"]
        self.vocab.write_text("专业方向\n" + "\n".join(tags), encoding="utf-8-sig")
        self.row[12] = "；".join(tags)
        self.row[13] = "\n".join(f"{t}｜中｜研究陈述｜{q}｜理由｜局限｜{self.row[10]}"
                                for t, q in zip(tags, ["kinetic sculpture", "interaction design", "robot kinematics"]))
        self.write(self.row)
        before = digest(self.path)
        report = self.check()
        self.assertEqual(report["学科语境待复核"]["标签项数"], 3)
        self.assertEqual(report["仅岗位依据"]["标签数"], 0)
        self.assertEqual(before, digest(self.path))

    def test_context_stays_with_label_and_excerpt(self):
        cases = [("艺术学", "ceramic printing"), ("艺术学", "Fibers"),
                 ("设计学", "experimental design"), ("材料科学", "design materials"),
                 ("机械工程", "mechanics of identity"), ("机械工程", "game mechanics"),
                 ("机械工程", "Mechanical Engineering Congress")]
        for tag, phrase in cases:
            basis = f"{tag}｜高｜研究陈述｜{phrase}｜理由｜局限｜url"
            self.assertEqual([t for t, _ in subject_review([tag], basis)], [tag])
        basis = "艺术学｜中｜个人页｜painting｜无关词 fibers｜局限｜url；材料科学｜高｜个人页｜ceramics｜理由｜局限｜url"
        self.assertFalse(list(subject_review(["艺术学", "材料科学"], basis)))

    def test_unconfirmed_duplicate_and_cross_school(self):
        two, three = self.row.copy(), self.row.copy()
        two[16], three[3] = "002", "示例大学乙"
        self.write(self.row, two, three)
        report = self.check()
        self.assertEqual(report["重复线索"]["同名同邮箱同职称"]["行号"], [[2, 3]])
        self.assertEqual(report["数据行"], 3)

    def test_misplaced_content(self):
        self.row[0], self.row[1], self.row[5], self.row[11] = "About Us", "Lounge Chair", "a@example.org", ""
        self.row[14] = "高"
        self.write(self.row)
        self.assertEqual(len(self.check()["异常线索"]), 5)

    def test_snapshot(self):
        self.save("profile_records.json", [{"profileUrls": ["x", "x"]}, {"profileUrls": ["x", "y"]}])
        self.save("fetch_failures.json", [{"attempts": 1, "status": 429},
                                          {"error": "reuse_only_unfetched", "status": 429}])
        checks = self.check()["快照检查"]
        self.assertEqual(checks["多链接身份簇"]["组数"], 1)
        self.assertEqual(checks["未请求却记状态码"]["失败记录序号"], [2])

    def test_review_index(self):
        records = [dict(row=2, label=label, level=level, person="001", decision="d1", review="r1",
                        csv_sha256=digest(self.path), result="通过", evidence="e1", locator="p1")
                   for label, level in [("化学", "高"), ("生物化学", "中")]]
        for bad, count in [({}, 2), ({"review": "d1"}, 1), ({"csv_sha256": "old"}, 1),
                           ({"locator": ""}, 1), ({"result": "未决"}, 1), ({"row": 3}, 1)]:
            self.save("label_reviews.json", [records[0], {**records[1], **bad}])
            self.assertEqual(self.check()["快照检查"]["逐标签复核"]["唯一匹配项"], count)
        self.save("label_reviews.json", records + records[:1])
        self.assertEqual(self.check()["快照检查"]["逐标签复核"]["未匹配或重复项"], 1)

    def test_wrong_header(self):
        self.header.reverse()
        self.write(self.row)
        with self.assertRaises(ValueError):
            self.check()

    def test_appointment_only_is_per_label(self):
        self.row[13] = "化学｜低｜当前具体学术岗位｜Professor\n生物化学｜高｜本人研究陈述｜研究陈述提到当前具体学术岗位"
        self.write(self.row)
        self.assertEqual(self.check()["仅岗位依据"]["行号及标签"], [(2, "化学")])

    def test_mixed_historical_formats(self):
        self.row[13] = "化学：低（系或研究中心线索，推断）：某系；生物化学：低（职称/研究岗位标题），推断：Professor"
        self.write(self.row)
        result = self.check()
        self.assertEqual(result["仅岗位依据"]["行号及标签"], [(2, "生物化学")])
        self.assertEqual(result["仅单位线索"]["行号及标签"], [(2, "化学")])
        self.row[13] = "化学｜中｜本人研究陈述｜没有用职称；生物化学｜低｜当前具体学术职称（低置信度推断）｜Professor"
        self.write(self.row)
        self.assertEqual(self.check()["仅岗位依据"]["行号及标签"], [(2, "生物化学")])

    def test_historical_raw_mapping(self):
        (self.root / "raw_profiles").mkdir()
        raw = self.root / "raw_profiles" / "x.html"
        raw.write_text("研究内容", encoding="utf-8")
        self.save("profile_records.json", [dict(profileUrl=self.row[10], profileRawFile=raw.name,
                                                  profileHtmlSha256=digest(raw).upper())])
        self.row[13] = "\n".join(f"{label}｜中｜个人页｜研究内容｜映射｜局限｜{self.row[10]}" for label in ("化学","生物化学"))
        self.write(self.row)
        self.assertEqual(self.check()["快照检查"]["个人页摘录文本比对"]["匹配项"], 2)

    def test_lite_index_skips_redirects(self):
        raw = self.root / "p.html"
        raw.write_text("本人研究", encoding="utf-8")
        item = dict(url=self.row[10], final_url=self.row[10], input=raw.name,
                    status=200, sha256=digest(raw), file="p.json")
        (self.root / "index.jsonl").write_text(json.dumps(item) + "\n" +
            json.dumps({**item, "final_url": "https://example.org/"}), encoding="utf-8")
        self.row[13] = "\n".join(f"{label}｜中｜自述｜本人研究｜映射｜局限｜{self.row[10]}" for label in ("化学","生物化学"))
        self.write(self.row)
        self.assertEqual(self.check()["快照检查"]["个人页摘录文本比对"]["匹配项"], 2)

    def test_excerpt_mismatch_and_stale_snapshot(self):
        raw = self.root / "person.html"
        raw.write_text("<p>本人<br>研究</p>", encoding="utf-8")
        self.save("profile_records.json", [dict(profileUrl=self.row[10], rawFile=raw.name, rawSha256=digest(raw))])
        self.row[13] = f"化学｜高｜自述｜本人研究｜映射｜局限｜{self.row[10]}\n生物化学｜中｜自述｜他人研究｜映射｜局限｜{self.row[10]}"
        self.write(self.row)
        result = self.check()["快照检查"]["个人页摘录文本比对"]
        self.assertEqual(result["未匹配定位"], [(2, "生物化学")])
        self.assertEqual(result["匹配项"], 1)
        raw.write_text("替换后的内容", encoding="utf-8")
        result = self.check()["快照检查"]["个人页摘录文本比对"]
        self.assertEqual(result["跳过项"], 2)
        self.assertEqual(result["异常行号"], [2])

    def test_v2_short_basis_and_card_context(self):
        self.row[13] = "化学｜低｜推断，仅岗位，持续性未证实\n生物化学｜低｜推断，仅单位线索，待补查"
        self.row[14] = "低"
        self.write(self.row)
        result = self.check()
        self.assertEqual(result["仅岗位依据"]["行号及标签"], [(2, "化学")])
        self.assertEqual(result["仅单位线索"]["行号及标签"], [(2, "生物化学")])

        self.vocab.write_text("专业方向\n机械工程\n", encoding="utf-8-sig")
        self.row[12] = "机械工程"
        self.row[13] = "机械工程｜高｜研究机制分析"
        self.row[14] = "高"
        self.write(self.row)
        packet = dict(key="001", token="tok", evidence=[dict(text="I study game mechanics and robot dynamics.")])
        decision = dict(token="tok", author="A", items=[dict(
            label="机械工程", level="高", kind="本人研究陈述", focus="本人研究",
            source=0, role="本人", time="当前", topic="机制研究", object="机器人动力学",
            contribution="机器人动力学建模", reason="研究机制分析",
            quote="I study game mechanics and robot dynamics.", limit="无", result="通过",
            context="排除游戏机制干扰，核心为机器人动力学",
        )])
        peer = dict(decision, author="B")
        self.save("cards.json", {"001": dict(packet=packet, decision=decision, review=peer,
                                             pending=[], row=self.row)})
        v2_report = self.check()
        self.assertEqual(v2_report["学科语境待复核"]["标签项数"], 1)
        self.assertEqual(v2_report["快照检查"]["证据卡原文核对"]["匹配项"], 1)


if __name__ == "__main__":
    unittest.main()
