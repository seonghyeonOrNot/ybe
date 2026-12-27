#!/usr/bin/env python3
"""이슈와 관련된 카탈로그 내용을 골라 프롬프트용 텍스트로 출력한다.

- data/catalog/attendance/*.tsv : 근태 기준 데이터(Source of Truth). 크기가 작아 전문을 넣는다.
  (99_legacy_mapping.tsv 는 과거 코드 매핑이라 제외)
- data/catalog/features.csv     : 이슈의 Catalog Query로 고르고,
  Query가 비었거나 결과가 없으면 제목/Summary의 키워드로 고른다.

사용법: GITHUB_EVENT_PATH=event.json python3 scripts/ai_review/select_catalog.py
카탈로그 파일이 없거나 비어 있으면 0이 아닌 코드로 종료한다.
"""
import csv
import json
import math
import os
import re
import sys
from pathlib import Path

CATALOG_DIR = Path(__file__).resolve().parents[2] / "data" / "catalog"
LEGACY_TSV = "99_legacy_mapping.tsv"

MAX_KEYWORD_ROWS = 20
MAX_FEATURE_CHARS = 25000

# 메뉴 위치와 기능명에 일치한 키워드는 본문 일치보다 중요하게 본다.
NAME_WEIGHT = 3
NAME_COLUMNS = ("module", "대메뉴", "중메뉴", "소메뉴", "기능 단위")
PATH_COLUMNS = ("대메뉴", "중메뉴", "소메뉴", "기능 단위")
# 위치/식별 컬럼과, 설명을 그대로 반복하는 요약 컬럼은 상세에서 뺀다.
NON_DETAIL_COLUMNS = {"feature_id", "channel", "actor", "module", "요약", *PATH_COLUMNS}

# 어느 이슈에나 나오는 표현이라 기능을 구분하지 못하는 단어
STOPWORDS = {
    "고객", "고객사", "고객문의", "문의", "사항", "요청", "확인", "설명", "안내", "주장",
    "주요", "기능", "시스템", "관련", "대한", "대해", "따라", "위해", "위해서", "통해", "각", "및",
    "현재", "가능", "사용", "관리", "정보", "포함", "내용", "이슈", "개선", "변경", "필요",
    "이를", "되어", "되는지", "있으며", "포함되어", "등을", "값을", "다시", "해당", "가능한", "사용할",
    "task", "p0", "p1", "p2",
}
# 긴 조사부터 확인한다.
JOSA = (
    "으로는", "에서는", "에게", "에서", "으로", "부터", "까지", "라고", "이나",
    "을", "를", "이", "가", "은", "는", "의", "에", "로", "와", "과", "도", "만",
)


def base_name(header):
    """'대메뉴(L1)' -> '대메뉴'"""
    return re.sub(r"\(.*?\)", "", header).strip()


def clean(cell):
    text = re.sub(r"\s*\n\s*", " / ", cell.strip())
    return "" if text in ("", "-") else text


def load_features(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = [base_name(h) for h in next(reader, [])]
        rows = []
        for cells in reader:
            row = {}
            for header, cell in zip(headers, cells):
                value = clean(cell)
                # 같은 이름의 컬럼이 두 번 나오므로 값이 있는 쪽을 쓴다.
                if header and value and header not in row:
                    row[header] = value
            # ID만 있고 내용이 없는 자리표시 행은 제외한다.
            if any(row.get(c) for c in PATH_COLUMNS):
                rows.append(row)
    if not rows:
        raise SystemExit(f"ERROR: no feature rows in {path}")
    return rows


def extract_query(body):
    m = re.search(r"^- Query:[ \t]*\n?(.*?)(?=^##|^---|\Z)", body, re.S | re.M | re.I)
    query = m.group(1).strip() if m else ""
    return "" if query.lower() == "(empty)" else query


def issue_text(title, body):
    """키워드 추출 대상. 자동 생성된 지시문/링크/메타 영역은 제외한다."""
    m = re.search(r"^###[^\n]*Summary[^\n]*\n(.*?)(?=^###|\Z)", body, re.S | re.M)
    return f"{title}\n{m.group(1) if m else body}"


def parse_ids(value):
    """'ADM-LEV-1~10, USR-APR-4' -> {'ADM-LEV-1', ..., 'USR-APR-4'}"""
    ids = set()
    for part in re.split(r"[,\s]+", value):
        m = re.fullmatch(r"(.+-)(\d+)~(\d+)", part)
        if m:
            start, end = int(m.group(2)), min(int(m.group(3)), int(m.group(2)) + 999)
            ids.update(f"{m.group(1)}{n}" for n in range(start, end + 1))
        elif part:
            ids.add(part)
    return ids


def select_by_query(rows, query):
    """key=value 줄을 모두 만족하는 행을 고른다. 형식이 다르면 빈 목록."""
    conditions = []
    for line in filter(None, (l.strip(" -\t\r") for l in query.splitlines())):
        key, sep, value = line.partition("=")
        if not sep or not value.strip():
            return []
        conditions.append((base_name(key), value.strip()))
    if not conditions:
        return []

    def matches(row):
        for key, value in conditions:
            if key == "feature_id":
                if row.get(key) not in parse_ids(value):
                    return False
            elif value not in row.get(key, ""):
                return False
        return True

    return [r for r in rows if matches(r)]


def extract_keywords(text):
    text = re.sub(r"https?://\S+", " ", text)
    keywords = []
    for word in re.findall(r"[0-9A-Za-z가-힣]+", text):
        word = word.lower()
        for josa in JOSA:
            if word.endswith(josa) and len(word) - len(josa) >= 2:
                word = word[: -len(josa)]
                break
        if len(word) >= 2 and not word.isdigit() and word not in STOPWORDS:
            keywords.append(word)
    return list(dict.fromkeys(keywords))


def select_by_keywords(rows, keywords):
    """드문 키워드일수록 높은 점수(IDF)를 준다. (행 목록, 일치한 키워드) 반환."""
    names = [" ".join(r.get(c, "") for c in NAME_COLUMNS).lower() for r in rows]
    texts = [" ".join(r.values()).lower() for r in rows]
    scores = [0.0] * len(rows)
    matched = []
    for kw in keywords:
        hits = [i for i, text in enumerate(texts) if kw in text]
        if not hits:
            continue
        matched.append(kw)
        idf = math.log(1 + len(rows) / len(hits))
        for i in hits:
            scores[i] += idf * (NAME_WEIGHT if kw in names[i] else 1)
    ranked = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: -scores[i])
    return [rows[i] for i in ranked[:MAX_KEYWORD_ROWS]], matched


def format_feature(row):
    path = " > ".join(row[c] for c in PATH_COLUMNS if row.get(c))
    line = f"- {row.get('feature_id', '(ID 없음)')} | {row.get('actor', '')} | {path}"
    details = [f"{k}: {v}" for k, v in row.items() if k not in NON_DETAIL_COLUMNS]
    return "\n".join([line, *(f"  - {d}" for d in details)])


def render_features(rows, title, body):
    query = extract_query(body)
    keywords = extract_keywords(f"{issue_text(title, body)}\n{query if '=' not in query else ''}")
    selected = select_by_query(rows, query)
    if selected:
        how = "Query: " + "; ".join(query.split("\n")).replace("\r", "")
    else:
        selected, matched = select_by_keywords(rows, keywords)
        reason = "Query 결과 없음" if query else "Query 비어 있음"
        how = f"{reason} → 제목/Summary 키워드: {', '.join(matched or keywords) or '(없음)'}"

    out = ["### features.csv 관련 기능", f"- 선택 기준: {how}"]
    if not selected:
        return "\n".join(out + ["- 일치하는 기능 없음 (카탈로그 매칭 실패)"])

    blocks, size = [], 0
    for row in selected:
        block = format_feature(row)
        if blocks and size + len(block) > MAX_FEATURE_CHARS:
            break
        blocks.append(block)
        size += len(block)
    out.append(f"- 포함 {len(blocks)}건 / 선택 {len(selected)}건 / 전체 {len(rows)}건")

    ids = [r["feature_id"] for r in rows if r.get("feature_id")]
    shown = dict.fromkeys(r.get("feature_id") for r in selected[: len(blocks)])
    dup = [i for i in shown if ids.count(i) > 1]
    if dup:
        out.append(f"- 주의: 여러 기능이 같은 ID를 쓰므로 메뉴 경로로 구분할 것: {', '.join(dup)}")
    return "\n".join([*out, "", *blocks])


def render_attendance():
    files = [p for p in sorted((CATALOG_DIR / "attendance").glob("*.tsv")) if p.name != LEGACY_TSV]
    if not files:
        raise SystemExit(f"ERROR: no attendance TSV in {CATALOG_DIR / 'attendance'}")
    out = ["### 근태 기준 데이터 (data/catalog/attendance)"]
    for path in files:
        content = path.read_text(encoding="utf-8-sig").strip()
        if not content:
            raise SystemExit(f"ERROR: empty catalog file: {path}")
        out.append(f"\n#### {path.name}\n```tsv\n{content}\n```")
    return "\n".join(out)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    title = event["issue"]["title"]
    body = (event["issue"].get("body") or "").replace("\r\n", "\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(render_attendance())
    print()
    print(render_features(load_features(CATALOG_DIR / "features.csv"), title, body))


if __name__ == "__main__":
    main()
