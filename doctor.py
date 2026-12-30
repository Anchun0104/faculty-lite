"""Check local environment readiness for Faculty Lite."""
import importlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def check_environment():
    py_ok = sys.version_info >= (3, 10)
    openpyxl_version = None
    openpyxl_ok = False
    try:
        mod = importlib.import_module("openpyxl")
        openpyxl_version = getattr(mod, "__version__", "unknown")
        openpyxl_ok = True
    except ImportError:
        pass

    required_files = [
        "collect.py",
        "review.py",
        "deliver.py",
        "supplement.py",
        "measure.py",
        "work/scholar_audit.py",
        "labels.csv",
        "海外高校学者信息采集与交付通用规则.md",
    ]
    missing_files = [name for name in required_files if not (ROOT / name).is_file()]

    vocab_count = None
    rules_sha = None
    vocab_sha = None
    import_errors = []
    if not missing_files:
        try:
            from work.scholar_audit import RULES, VOCAB, columns, digest, read_table

            table = read_table(VOCAB)
            col = table[0].index("专业方向")
            labels = {r[col].strip() for r in table[1:] if r[col].strip()}
            vocab_count = len(labels)
            rules_sha = digest(RULES)
            vocab_sha = digest(VOCAB)
            if len(columns()) != 21:
                import_errors.append("rules header column count != 21")
        except Exception as exc:
            import_errors.append(str(exc))

    ok = py_ok and openpyxl_ok and not missing_files and not import_errors
    hints = []
    if not py_ok:
        hints.append("请升级到 Python 3.10+")
    if not openpyxl_ok:
        hints.append("请安装依赖：python -m pip install -r requirements.txt")
    if missing_files:
        hints.append(f"缺少核心文件：{', '.join(missing_files)}")
    if import_errors:
        hints.append(f"规则或词表校验异常：{'; '.join(import_errors)}")

    return {
        "ok": ok,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "python_ok": py_ok,
        "openpyxl": openpyxl_version,
        "openpyxl_ok": openpyxl_ok,
        "vocab_labels": vocab_count,
        "rules_sha256": rules_sha,
        "vocab_sha256": vocab_sha,
        "missing_files": missing_files,
        "errors": import_errors,
        "hints": hints,
    }


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    report = check_environment()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["ok"] else 1)
