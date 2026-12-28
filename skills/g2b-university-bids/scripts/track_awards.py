#!/usr/bin/env python3
"""
나라장터 낙찰 결과 추적기

브리프(reports/univ_bids_*.csv)의 A·B등급과 AX·DX 전략·진단 공고를 추적 목록
(reports/award_tracking.csv)에 쌓아 두고, 입찰 마감이 지난 공고의 결과를
조달청_나라장터 낙찰정보서비스(공공데이터포털 15129397, ScsbidInfoService)로 공고번호별 조회한다.

  1) getScsbidListSttusServc        낙찰된 목록 (최종 낙찰자·금액)
  2) getOpengResultListInfoServc    개찰결과 (개찰완료·유찰, 참가업체수, 1순위)
  3) getOpengResultListInfoOpengCompt  개찰완료 업체별 순위·기술·가격·종합 점수
     (협상에 의한 계약은 개찰 후 1순위와 협상 → 낙찰 확정까지 1~3주 걸린다)

상태: 대기 → 결과대기 → 개찰완료(1순위 협상 중) → 낙찰 / 유찰 / 확인불가

결과:
  reports/award_tracking.csv          누적 추적표 (상태·1순위·낙찰업체·금액·낙찰률 등)
  reports/award_bidders.csv           개찰된 공고의 업체별 순위·기술·가격·종합 점수
  reports/awards_YYYYMMDD.md          이번 주 확정된 낙찰 결과 + 누적 경쟁사 집계
  --append-to <브리프.md>              위 내용을 브리프 끝에 붙임 (메일에 포함)

사용 예:
  export G2B_SERVICE_KEY=...
  python track_awards.py --reports ../../../reports --append-to ../../../reports/univ_bids_20261109.md

필요: 공공데이터포털에서 '조달청_나라장터 낙찰정보서비스' 활용신청 (키는 입찰공고와 같음)
표준 라이브러리만 사용한다.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://apis.data.go.kr/1230000/as/ScsbidInfoService/"
OP_AWARD = "getScsbidListSttusServc"            # 낙찰된 목록 현황 (용역)
OP_OPENG = "getOpengResultListInfoServc"        # 개찰결과 목록 (용역)
OP_COMPT = "getOpengResultListInfoOpengCompt"   # 개찰완료 업체별 순위·점수
ENDPOINT = BASE + OP_AWARD                       # 하위 호환
TRACK_GRADES = {"A", "B"}
TRACK_AX_TYPES = {"전략·진단"}
WAIT_AFTER_CLOSE_DAYS = 3     # 마감 후 이 기간은 개찰·평가 중이므로 조회하지 않음
GIVE_UP_DAYS = 120            # 마감 후 이 기간이 지나도 결과가 없으면 '확인불가'
MAX_CALLS = 400               # 1회 실행당 API 호출 상한 (일일 트래픽 보호, 공고당 최대 3회)
OPEN_STATES = ("대기", "결과대기", "개찰완료")   # 아직 결과를 더 조회해야 하는 상태
RETRY_WAIT_SEC = (3, 8, 20)   # 일시 오류 재시도 대기 (최대 4회 시도)
TIME_BUDGET_SEC = 8 * 60      # 1회 실행당 조회 시간 상한 (워크플로 시간 초과 방지)

FIELDS = ["공고번호", "공고명", "수요기관", "등급", "구분", "예산(억원)", "마감일시",
          "상태", "1순위업체", "낙찰업체", "낙찰금액(억원)", "낙찰률(%)", "예산대비(%)",
          "참가업체수", "개찰일시", "낙찰일자", "최초등록일", "확정일", "최종조회일", "링크"]
BIDDER_FIELDS = ["공고번호", "차수", "재입찰번호", "공고명", "수요기관", "순위", "업체명",
                 "사업자번호", "기술점수", "가격점수", "종합점수", "비고", "투찰일시", "기록일",
                 "투찰금액(원)", "투찰률(%)"]   # 가격 경쟁(적격심사 등)은 금액·투찰률로 순위


def kst_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=9)


def parse_dt(s: str) -> datetime | None:
    s = (s or "").replace(" (개찰)", "").strip()
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10),
                   ("%Y%m%d%H%M", 12), ("%Y%m%d", 8)):
        try:
            return datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def to_float(v) -> float:
    try:
        return float(str(v).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


# ---- 추적 목록 ----------------------------------------------------------------

def load_tracking(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig") as f:
        return {r["공고번호"]: r for r in csv.DictReader(f)}


def save_tracking(path: Path, rows: dict[str, dict]) -> None:
    ordered = sorted(rows.values(), key=lambda r: (r.get("마감일시") or ""), reverse=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(ordered)


def ingest_briefs(reports: Path, tracking: dict[str, dict]) -> int:
    """브리프 CSV에서 추적 대상 공고를 새로 추가한다. 이미 있으면 건너뛴다."""
    added = 0
    today = kst_now().strftime("%Y-%m-%d")
    for p in sorted(reports.glob("univ_bids_*.csv")):
        with p.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if not (r.get("등급") in TRACK_GRADES or r.get("AX·DX") in TRACK_AX_TYPES):
                    continue
                key = r["공고번호"].rsplit("-", 1)[0]   # 차수와 무관하게 공고번호로 추적
                if key in tracking:
                    continue
                budget = r.get("예산(억원)") or (
                    f"{to_float(r.get('예산(원)')) / 1e8:.2f}" if r.get("예산(원)") else "")
                tracking[key] = {
                    "공고번호": key, "공고명": r["공고명"], "수요기관": r["수요기관"],
                    "등급": r["등급"], "구분": r.get("구분", ""), "예산(억원)": budget,
                    "마감일시": r.get("마감일시", ""), "상태": "대기",
                    "최초등록일": today, "링크": r.get("링크", ""),
                }
                added += 1
    return added


# ---- API ----------------------------------------------------------------------

class AuthError(RuntimeError):
    """키·권한 문제: 나머지 조회도 모두 실패하므로 즉시 중단."""


def call_api(key: str, bid_no: str, with_dates: bool, op: str = OP_AWARD,
             extra: dict | None = None) -> list[dict]:
    params = {"serviceKey": key, "pageNo": 1, "numOfRows": 100, "type": "json",
              "bidNtceNo": bid_no}
    if op == OP_COMPT:
        params.update(extra or {})          # bidNtceOrd 필수, inqryDiv 없음
    else:
        params["inqryDiv"] = "4"            # 4 = 입찰공고번호 기준
    if with_dates:   # 일부 환경에서 기간 파라미터를 요구하는 경우 대비
        end = kst_now()
        params["inqryBgnDt"] = (end - timedelta(days=200)).strftime("%Y%m%d0000")
        params["inqryEndDt"] = end.strftime("%Y%m%d2359")
    url = BASE + op + "?" + urllib.parse.urlencode(params, safe="")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 g2b-university-bids"})
    raw = None
    tries = len(RETRY_WAIT_SEC) + 1
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise _http_error(e)
        except Exception as e:        # 시간 초과·연결 끊김 등 일시 오류 → 재시도
            if attempt == tries - 1:
                raise RuntimeError(f"낙찰정보 API 일시 오류({type(e).__name__}): {e}")
        time.sleep(RETRY_WAIT_SEC[attempt])
    return _parse(raw)


def _http_error(e: "urllib.error.HTTPError") -> RuntimeError:
    body = e.read().decode("utf-8", errors="replace")[:300]
    hint = ""
    if e.code in (401, 403):
        hint = (" → 공공데이터포털에서 '조달청_나라장터 낙찰정보서비스' 활용신청이 "
                "승인됐는지 확인하세요.")
    return AuthError(f"낙찰정보 API HTTP {e.code}: {body or e.reason}{hint}") \
            if e.code in (401, 403) else RuntimeError(f"낙찰정보 API HTTP {e.code}: {body or e.reason}")


def _parse(raw: str) -> list[dict]:
    if raw.lstrip().startswith("<"):
        code = re.search(r"<returnReasonCode>(\d+)", raw)
        msg = re.search(r"<returnAuthMsg>([^<]+)", raw)
        c = code.group(1) if code else "?"
        err = AuthError if c in ("20", "30", "31", "32") else RuntimeError
        raise err(f"낙찰정보 API 오류 {c}: {msg.group(1) if msg else raw[:200]}")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"낙찰정보 API 응답 해석 실패: {raw[:150]}")
    header = payload.get("response", {}).get("header", {})
    code = str(header.get("resultCode", "00"))
    if code == "03":
        return []
    if code not in ("00", "0"):
        raise RuntimeError(f"낙찰정보 API 결과코드 {code}: {header.get('resultMsg')}")
    items = payload.get("response", {}).get("body", {}).get("items") or []
    if isinstance(items, dict):
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    return items


def lookup(key: str, bid_no: str, op: str = OP_AWARD, extra: dict | None = None) -> list[dict]:
    try:
        return call_api(key, bid_no, False, op, extra)
    except AuthError:
        raise
    except RuntimeError as e:
        if "일시 오류" in str(e) or op == OP_COMPT:
            raise
        return call_api(key, bid_no, True, op, extra)


def pick_opening(items: list[dict]) -> dict | None:
    """개찰결과 중 가장 최근 것(차수·재입찰번호·입력일 기준)."""
    if not items:
        return None
    return max(items, key=lambda i: (str(i.get("bidNtceOrd") or ""), str(i.get("rbidNo") or ""),
                                     str(i.get("inptDt") or "")))


def apply_opening(row: dict, it: dict, today: str) -> str:
    """개찰결과를 행에 반영하고 새 상태를 돌려준다: 개찰완료 / 유찰 / 결과대기."""
    prog = str(it.get("progrsDivCdNm") or it.get("opengRsltNtcCntnts") or "")
    row["참가업체수"] = str(it.get("prtcptCnum") or row.get("참가업체수") or "")
    row["개찰일시"] = str(it.get("opengDt") or row.get("개찰일시") or "")
    row["최종조회일"] = today
    if "유찰" in prog:
        row["상태"] = "유찰"
        row["확정일"] = today
        return "유찰"
    if "개찰완료" in prog:
        first = str(it.get("opengCorpInfo") or "").split("^")[0].strip()
        row["1순위업체"] = first or row.get("1순위업체", "")
        row["상태"] = "개찰완료"
        return "개찰완료"
    row["상태"] = "결과대기"
    return "결과대기"


def bidders_of(items: list[dict], row: dict, today: str) -> list[dict]:
    """업체별 개찰 결과를 award_bidders.csv 행으로. 순위 없는 업체(부적격 등)는 뒤로."""
    out = []
    for i in items:
        out.append({
            "공고번호": row["공고번호"], "차수": str(i.get("bidNtceOrd") or ""),
            "재입찰번호": str(i.get("rbidNo") or ""), "공고명": row.get("공고명", "").strip(),
            "수요기관": row.get("수요기관", ""), "순위": str(i.get("opengRank") or ""),
            "업체명": str(i.get("prcbdrNm") or "").strip(),
            "사업자번호": str(i.get("prcbdrBizno") or ""),
            "기술점수": str(i.get("techEvlVal") or ""), "가격점수": str(i.get("bidPrceEvlVal") or ""),
            "종합점수": str(i.get("totalEvlAmtVal") or ""), "비고": str(i.get("rmrk") or ""),
            "투찰일시": str(i.get("bidprcDt") or ""), "기록일": today,
            "투찰금액(원)": str(i.get("bidprcAmt") or "").strip(),
            "투찰률(%)": str(i.get("bidprcrt") or "").strip(),
        })
    return sorted(out, key=lambda b: (b["순위"] == "", to_float(b["순위"]) or 999,
                                      -to_float(b["종합점수"])))


def is_negotiated(rows: list[dict]) -> bool:
    """기술점수가 하나라도 있으면 협상에 의한 계약(기술+가격), 없으면 가격 경쟁(적격심사 등)."""
    return any(str(b.get("기술점수") or "").strip() for b in rows)


def needs_backfill(rows: list[dict]) -> bool:
    """가격 경쟁인데 투찰금액이 없는 옛 기록(2026-12-22 이전 형식)은 다시 받는다."""
    return bool(rows) and not is_negotiated(rows) and \
        not any(str(b.get("투찰금액(원)") or "").strip() for b in rows)


def load_bidders(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def save_bidders(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=BIDDER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def pick_award(items: list[dict]) -> dict | None:
    """같은 공고의 여러 차수·분류 중 낙찰자가 있는 최신 건."""
    won = [i for i in items if (i.get("bidwinnrNm") or "").strip()]
    if not won:
        return None
    return max(won, key=lambda i: (str(i.get("fnlSucsfDate") or ""),
                                   str(i.get("bidNtceOrd") or "")))


def apply_award(row: dict, it: dict, today: str) -> None:
    amt = to_float(it.get("sucsfbidAmt"))
    budget = to_float(row.get("예산(억원)")) * 1e8
    row.update({
        "상태": "낙찰",
        "낙찰업체": (it.get("bidwinnrNm") or "").strip(),
        "낙찰금액(억원)": f"{amt / 1e8:.2f}" if amt else "",
        "낙찰률(%)": f"{to_float(it.get('sucsfbidRate')):.2f}" if it.get("sucsfbidRate") else "",
        "예산대비(%)": f"{amt / budget * 100:.1f}" if amt and budget else "",
        "참가업체수": str(it.get("prtcptCnum") or ""),
        "개찰일시": str(it.get("rlOpengDt") or ""),
        "낙찰일자": str(it.get("fnlSucsfDate") or ""),
        "확정일": today,
        "최종조회일": today,
    })


def close_of(row: dict, now: datetime) -> datetime:
    """입찰 마감일시. 비어 있으면 최초 등록 후 2주를 마감으로 간주."""
    close = parse_dt(row.get("마감일시", ""))
    if close is None:
        first = parse_dt(row.get("최초등록일", "")) or now
        close = first + timedelta(days=14)
    return close


def is_closed(row: dict, now: datetime) -> bool:
    """마감일이 지난 공고만 낙찰 분석 대상."""
    return now >= close_of(row, now)


def refresh(tracking: dict[str, dict], key: str, fetch=lookup,
            bidders: list[dict] | None = None) -> dict:
    """fetch(key, 공고번호, op=..., extra=...) 로 조회. bidders 리스트에 업체별 점수를 더한다."""
    now = kst_now()
    today = now.strftime("%Y-%m-%d")
    bidders = bidders if bidders is not None else []
    by_no: dict[str, list] = {}
    for b in bidders:
        by_no.setdefault(b["공고번호"], []).append(b)
    have_scores = {no for no, rs in by_no.items() if not needs_backfill(rs)}
    stats = {"조회": 0, "호출": 0, "신규낙찰": [], "신규개찰": [], "신규유찰": [],
             "확인불가": 0, "오류": None, "실패": 0}
    started = time.monotonic()
    streak = 0
    # 중요한 공고부터: A등급 → 마감이 오래된 순
    order = sorted(tracking.values(),
                   key=lambda r: (r.get("등급") != "A", close_of(r, now)))
    for row in order:
        if row.get("상태") not in OPEN_STATES:
            continue
        close = close_of(row, now)
        if now.date() < (close + timedelta(days=WAIT_AFTER_CLOSE_DAYS)).date():   # 날짜 기준
            continue
        if now > close + timedelta(days=GIVE_UP_DAYS):
            row["상태"] = "확인불가"
            stats["확인불가"] += 1
            continue
        if stats["호출"] >= MAX_CALLS or time.monotonic() - started > TIME_BUDGET_SEC:
            stats["오류"] = stats["오류"] or "조회 상한(건수·시간)에 도달해 일부는 다음 실행으로 넘깁니다."
            break
        prev = row.get("상태")
        try:
            stats["호출"] += 1
            items = fetch(key, row["공고번호"], op=OP_AWARD)
            award = pick_award(items)
            opening = None
            if not award:      # 낙찰 전: 개찰결과(개찰완료·유찰)를 본다
                stats["호출"] += 1
                opening = pick_opening(fetch(key, row["공고번호"], op=OP_OPENG))
            scores = []
            src = award or opening
            opened = award or (opening and "개찰완료" in str(opening.get("progrsDivCdNm") or ""))
            if opened and row["공고번호"] not in have_scores:
                ord_ = str((src or {}).get("bidNtceOrd") or "000")
                stats["호출"] += 1
                scores = fetch(key, row["공고번호"], op=OP_COMPT, extra={"bidNtceOrd": ord_})
        except AuthError as e:
            stats["오류"] = str(e)
            break      # 키·권한 문제면 나머지도 같으므로 중단
        except RuntimeError as e:
            stats["실패"] += 1
            stats["오류"] = f"{stats['실패']}건 조회 실패(다음 실행 때 재시도): {e}"
            streak += 1
            if streak >= 5:        # 연속 실패면 서버 장애로 보고 중단
                break
            continue
        streak = 0
        stats["조회"] += 1
        if scores:
            new_rows = bidders_of(scores, row, today)
            bidders[:] = [b for b in bidders if b["공고번호"] != row["공고번호"]]   # 옛 기록 교체
            bidders.extend(new_rows)
            have_scores.add(row["공고번호"])
            first = next((b for b in new_rows if b["순위"] == "1"), None)
            if first and not row.get("1순위업체"):
                row["1순위업체"] = first["업체명"]
        if award:
            apply_award(row, award, today)
            stats["신규낙찰"].append(row)
        elif opening:
            state = apply_opening(row, opening, today)
            if state == "개찰완료" and prev != "개찰완료":
                stats["신규개찰"].append(row)
            elif state == "유찰":
                stats["신규유찰"].append(row)
        else:
            row["상태"] = "결과대기"
            row["최종조회일"] = today
        time.sleep(0.2)
    return stats


# ---- 리포트 ---------------------------------------------------------------------

def score_table(no: str, bidders: list[dict]) -> list[str]:
    """협상계약은 기술·가격·종합 점수, 가격 경쟁(적격심사 등)은 투찰금액·투찰률로 보여 준다."""
    rows = [b for b in bidders if b["공고번호"] == no]
    if not rows:
        return ["(업체별 점수 정보 없음)"]
    note = lambda b: "" if b.get("비고") in ("", "정상") else b["비고"]   # noqa: E731
    if is_negotiated(rows):
        out = ["| 순위 | 업체 | 기술 | 가격 | 종합 | 비고 |", "|---:|---|---:|---:|---:|---|"]
        for b in rows:
            out.append(f"| {b.get('순위') or '-'} | {b['업체명']} | {b.get('기술점수') or '-'} | "
                       f"{_r(b.get('가격점수'))} | {_r(b.get('종합점수'))} | {note(b)} |")
        return out
    out = ["| 순위 | 업체 | 투찰금액(억원) | 투찰률 | 비고 |", "|---:|---|---:|---:|---|"]
    for b in rows:
        amt = to_float(b.get("투찰금액(원)"))
        rate = to_float(b.get("투찰률(%)"))
        out.append(f"| {b.get('순위') or '-'} | {b['업체명']} | {f'{amt / 1e8:.3f}' if amt else '-'} | "
                   f"{f'{rate:.3f}%' if rate else '-'} | {note(b)} |")
    return out


def method_of(no: str, bidders: list[dict]) -> str:
    rows = [b for b in bidders if b["공고번호"] == no]
    if not rows:
        return ""
    return "협상(기술+가격)" if is_negotiated(rows) else "가격 경쟁(적격심사 등)"


def _r(v) -> str:
    """점수를 소수 둘째 자리로 (빈 값은 '-')."""
    return f"{to_float(v):.2f}" if str(v or "").strip() else "-"


def report_md(tracking: dict[str, dict], stats: dict, bidders: list[dict] | None = None) -> str:
    """마감일이 지난 공고만 분석한다. 마감 전 공고는 집계·표에서 모두 제외."""
    now = kst_now()
    rows = [r for r in tracking.values() if is_closed(r, now)]
    upcoming = len(tracking) - len(rows)
    bidders = bidders or []
    awarded = [r for r in rows if r.get("상태") == "낙찰"]
    opened = [r for r in rows if r.get("상태") == "개찰완료"]
    failed = [r for r in rows if r.get("상태") == "유찰"]
    waiting = [r for r in rows if r.get("상태") in ("대기", "결과대기")]
    gave_up = [r for r in rows if r.get("상태") == "확인불가"]
    lines = ["## 낙찰 결과 (마감 지난 추적 공고)", ""]
    if stats.get("오류"):
        lines += [f"> ⚠️ 낙찰정보 조회 중 오류로 일부만 확인했습니다: {stats['오류']}", ""]
    lines += [f"마감 지난 공고 **{len(rows)}건** 기준 · 낙찰 확정 {len(awarded)}건 · "
              f"개찰완료(협상 중) {len(opened)}건 · 유찰 {len(failed)}건 · "
              f"결과 대기 {len(waiting)}건 · 확인불가 {len(gave_up)}건 "
              f"(마감 전 {upcoming}건은 분석 제외)", ""]

    new_open = sorted(stats.get("신규개찰", []), key=lambda r: -to_float(r.get("예산(억원)")))
    if new_open:
        lines += [f"### 이번에 개찰된 공고 ({len(new_open)}건, 1순위와 협상 중)", ""]
        for r in new_open:
            name = f"[{r['공고명'].strip()}]({r['링크']})" if r.get("링크") else r["공고명"].strip()
            how = method_of(r["공고번호"], bidders)
            lines += [f"**{name}** · {r['수요기관']} · 예산 {r.get('예산(억원)') or '-'}억원 · "
                      f"참가 {r.get('참가업체수') or '-'}곳 · 1순위 **{r.get('1순위업체') or '-'}**"
                      + (f" · {how}" if how else ""), ""]
            lines += score_table(r["공고번호"], bidders) + [""]

    new_fail = stats.get("신규유찰", [])
    if new_fail:
        lines += [f"### 유찰 ({len(new_fail)}건)", "",
                  "| 공고명 | 수요기관 | 등급 | 예산(억원) | 참가 |", "|---|---|---|---:|---:|"]
        for r in new_fail:
            name = f"[{r['공고명'].strip()}]({r['링크']})" if r.get("링크") else r["공고명"].strip()
            lines.append(f"| {name} | {r['수요기관']} | {r['등급']} | {r.get('예산(억원)') or '-'} | "
                         f"{r.get('참가업체수') or '0'}곳 |")
        lines += ["", "- 유찰 공고는 보통 재공고됩니다. 재공고는 새 공고번호로 브리프에 다시 나옵니다.", ""]

    new = sorted(stats.get("신규낙찰", []), key=lambda r: -to_float(r.get("예산(억원)")))
    lines += [f"### 이번에 확정된 낙찰 ({len(new)}건)", ""]
    if new:
        lines += ["| 공고명 | 수요기관 | 등급 | 예산(억원) | 낙찰업체 | 낙찰금액(억원) | 예산대비 | 참가 |",
                  "|---|---|---|---:|---|---:|---:|---:|"]
        for r in new:
            name = f"[{r['공고명']}]({r['링크']})" if r.get("링크") else r["공고명"]
            ratio = f"{r['예산대비(%)']}%" if r.get("예산대비(%)") else "-"
            lines.append(f"| {name} | {r['수요기관']} | {r['등급']} | {r.get('예산(억원)') or '-'} | "
                         f"{r['낙찰업체']} | {r.get('낙찰금액(억원)') or '-'} | {ratio} | "
                         f"{r.get('참가업체수') or '-'} |")
    else:
        lines.append("이번 조회에서 새로 확정된 낙찰은 없습니다.")
    lines.append("")

    still_open = [r for r in opened if r not in new_open]
    if still_open:
        lines += [f"### 개찰완료·협상 중 ({len(still_open)}건)", "",
                  "| 공고명 | 수요기관 | 예산(억원) | 1순위 | 참가 | 개찰 |", "|---|---|---:|---|---:|---|"]
        for r in sorted(still_open, key=lambda r: r.get("개찰일시") or ""):
            name = f"[{r['공고명'].strip()}]({r['링크']})" if r.get("링크") else r["공고명"].strip()
            lines.append(f"| {name} | {r['수요기관']} | {r.get('예산(억원)') or '-'} | "
                         f"{r.get('1순위업체') or '-'} | {r.get('참가업체수') or '-'} | "
                         f"{(r.get('개찰일시') or '-')[:10]} |")
        lines.append("")

    if waiting:
        lines += [f"### 결과 대기 ({len(waiting)}건, 마감 경과일순)", "",
                  "| 공고명 | 수요기관 | 등급 | 예산(억원) | 마감 | 경과 |",
                  "|---|---|---|---:|---|---:|"]
        for r in sorted(waiting, key=lambda r: close_of(r, now)):
            name = f"[{r['공고명'].strip()}]({r['링크']})" if r.get("링크") else r["공고명"].strip()
            days = (now - close_of(r, now)).days
            lines.append(f"| {name} | {r['수요기관']} | {r['등급']} | "
                         f"{r.get('예산(억원)') or '-'} | {(r.get('마감일시') or '-')[:10]} | {days}일 |")
        lines.append("")

    if awarded:
        tally: dict[str, list] = {}
        for r in awarded:
            tally.setdefault(r["낙찰업체"], []).append(r)
        top = sorted(tally.items(), key=lambda kv: (-len(kv[1]),
                     -sum(to_float(x.get("낙찰금액(억원)")) for x in kv[1])))[:10]
        lines += ["### 누적 낙찰업체 (추적 공고 기준, 상위 10)", "",
                  "| 낙찰업체 | 건수 | 낙찰금액 합계(억원) | 평균 예산대비 | 주요 발주처 |",
                  "|---|---:|---:|---:|---|"]
        for name, rs in top:
            total = sum(to_float(x.get("낙찰금액(억원)")) for x in rs)
            ratios = [to_float(x["예산대비(%)"]) for x in rs if x.get("예산대비(%)")]
            avg = f"{sum(ratios) / len(ratios):.1f}%" if ratios else "-"
            orgs = ", ".join(dict.fromkeys(x["수요기관"] for x in rs))[:60]
            lines.append(f"| {name} | {len(rs)} | {total:.2f} | {avg} | {orgs} |")
        lines.append("")

    lines += ["- 예산대비 = 낙찰금액 ÷ 공고 예산. 협상계약은 기술평가 후 가격협상으로 정해져 "
              "100%에 가까울 수 있습니다.",
              "- 입찰 마감일이 지난 공고만 분석합니다. 마감 전 공고는 추적 목록에만 있고 이 섹션에는 나오지 않습니다.",
              f"- 마감 후 {WAIT_AFTER_CLOSE_DAYS}일부터 조회하고, {GIVE_UP_DAYS}일이 지나도 "
              "결과가 없으면 '확인불가'로 둡니다.",
              "- 협상계약 점수: 기술+가격=종합. 기술점수가 배점의 85% 미만이면 '협상평가부적격'입니다.",
              "- 가격 경쟁(적격심사 등): 투찰률은 예정가격 대비 투찰금액 비율입니다. '낙찰하한선 미달'은 "
              "하한율보다 낮게 써서 제외된 업체이고, 1순위는 이후 적격심사를 거쳐 낙찰이 확정됩니다.",
              "- 업체별 결과 전체는 `reports/award_bidders.csv`에 쌓입니다.", ""]
    return "\n".join(lines)


def _run(a, tracking, stats, bidders):
    if a.ingest_only:
        return stats
    if a.mock:
        # {공고번호: [낙찰 item...]} 또는 {공고번호: {"award": [...], "openg": [...], "compt": [...]}}
        data = json.loads(Path(a.mock).read_text(encoding="utf-8"))
        part = {OP_AWARD: "award", OP_OPENG: "openg", OP_COMPT: "compt"}
        def fetch(_k, no, op=OP_AWARD, extra=None):
            v = data.get(no)
            if isinstance(v, dict):
                v = v.get(part[op])
            elif op != OP_AWARD:
                v = []
            if isinstance(v, str):
                raise (AuthError if v.startswith("AUTH") else RuntimeError)(v)
            return v or []
        return refresh(tracking, "mock", fetch, bidders)
    key = (os.environ.get("G2B_SERVICE_KEY") or "").strip().strip('"')
    if not key:
        raise RuntimeError("G2B_SERVICE_KEY 환경변수가 없습니다.")
    return refresh(tracking, key, bidders=bidders)


def main() -> int:
    p = argparse.ArgumentParser(description="추적 공고 낙찰 결과 조회")
    p.add_argument("--reports", default="reports", help="브리프가 쌓이는 폴더")
    p.add_argument("--append-to", help="결과 섹션을 붙일 브리프 .md")
    p.add_argument("--ingest-only", action="store_true", help="추적 목록만 갱신, API 조회 안 함")
    p.add_argument("--only-if-new", action="store_true",
                   help="새 낙찰·개찰·유찰이 있을 때만 리포트 작성·브리프에 첨부 (평일 실행용)")
    p.add_argument("--mock", help="테스트용: {공고번호: [낙찰item...] 또는 {award,openg,compt}} JSON 파일")
    a = p.parse_args()

    reports = Path(a.reports)
    reports.mkdir(parents=True, exist_ok=True)
    track_path = reports / "award_tracking.csv"
    tracking = load_tracking(track_path)
    bidders_path = reports / "award_bidders.csv"
    bidders = load_bidders(bidders_path)
    added = ingest_briefs(reports, tracking)

    stats = {"조회": 0, "호출": 0, "신규낙찰": [], "신규개찰": [], "신규유찰": [],
             "확인불가": 0, "오류": None, "실패": 0}
    try:
        stats = _run(a, tracking, stats, bidders)
    except Exception as e:          # 예상 못한 오류에도 추적표·리포트는 남긴다
        stats["오류"] = f"예상치 못한 오류: {type(e).__name__}: {e}"

    save_tracking(track_path, tracking)
    if bidders:
        save_bidders(bidders_path, bidders)
    news = len(stats["신규낙찰"]) + len(stats["신규개찰"]) + len(stats["신규유찰"])
    if a.only_if_new and not news and not stats["오류"]:
        print(json.dumps({"tracked": len(tracking), "added": added, "queried": stats["조회"],
                          "new_awards": 0, "error": None}, ensure_ascii=False))
        return 0
    md = report_md(tracking, stats, bidders)
    stamp = kst_now().strftime("%Y%m%d")
    (reports / f"awards_{stamp}.md").write_text(
        f"# 낙찰 결과 추적 ({kst_now():%Y-%m-%d})\n\n" + md, encoding="utf-8")
    if a.append_to and Path(a.append_to).exists():
        target = Path(a.append_to)
        text = target.read_text(encoding="utf-8")
        if "## 낙찰 결과 (" not in text:
            target.write_text(text.rstrip("\n") + "\n\n" + md, encoding="utf-8")

    print(json.dumps({"tracked": len(tracking), "added": added, "queried": stats["조회"],
                      "calls": stats["호출"], "new_awards": len(stats["신규낙찰"]),
                      "new_openings": len(stats["신규개찰"]), "new_failed": len(stats["신규유찰"]),
                      "error": stats["오류"]}, ensure_ascii=False))
    return 1 if stats["오류"] and stats["조회"] == 0 and not a.ingest_only else 0


if __name__ == "__main__":
    sys.exit(main())
