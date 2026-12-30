#!/usr/bin/env python3
"""
데일리 브리프를 메일로 보낸다 (GitHub Actions에서 실행).

본문: 최신 reports/univ_bids_*.md 를 HTML로 변환
첨부: 같은 날짜의 .csv

환경변수 (모두 저장소 Secret으로 등록)
  MAIL_USERNAME  보내는 계정 전체 주소 (예: 아이디@gmail.com)
  MAIL_PASSWORD  Gmail이면 '앱 비밀번호' 16자리 (공백은 자동 제거)
  MAIL_TO        받는 주소, 여러 명이면 쉼표로 구분 (없으면 보내는 계정으로)
  SMTP_HOST      비우면 보내는 주소로 정함: @gmail.com → smtp.gmail.com, @naver.com → smtp.naver.com
  SMTP_PORT      기본 465 (SSL)

메일 본문은 Gmail이 102KB를 넘으면 잘라 보이므로, 표가 길면 앞부분만 넣고
나머지는 저장소의 브리프 파일 링크로 안내한다 (MAX_TABLE_ROWS).

사용: python send_brief_mail.py reports [--dry-run out.eml]
"""
from __future__ import annotations

import os
import re
import smtplib
import socket
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

try:
    import markdown  # pip install markdown
except ImportError:  # 없으면 <pre>로 보냄
    markdown = None

STYLE = """
<style>
 body{font-family:-apple-system,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;
      font-size:14px;color:#1f2328;line-height:1.55;max-width:960px}
 h1{font-size:20px;margin:0 0 8px} h2{font-size:16px;margin:24px 0 8px;
      border-bottom:1px solid #d0d7de;padding-bottom:4px}
 table{border-collapse:collapse;width:100%;margin:8px 0}
 th,td{border:1px solid #d0d7de;padding:5px 8px;vertical-align:top;font-size:13px}
 th{background:#f6f8fa;text-align:left} td:nth-child(3),td:nth-child(4){white-space:nowrap}
 a{color:#0969da;text-decoration:none}
</style>"""


MAX_TABLE_ROWS = 30          # 메일 본문의 표 한 개당 최대 행 수 (전체는 저장소 파일에)
SMTP_BY_DOMAIN = {"gmail.com": "smtp.gmail.com", "googlemail.com": "smtp.gmail.com",
                  "naver.com": "smtp.naver.com"}


def shorten_tables(text: str, link: str | None) -> tuple[str, int]:
    """마크다운 표가 MAX_TABLE_ROWS 행보다 길면 잘라내고 '외 N건' 줄을 붙인다.
    돌려주는 값: (본문, 잘라낸 행 수 합계)"""
    out, rows, cut_total = [], [], 0

    def flush():
        nonlocal cut_total
        if not rows:
            return
        head, body = rows[:2], rows[2:]          # 머리글 + 구분선
        if len(body) > MAX_TABLE_ROWS:
            cut = len(body) - MAX_TABLE_ROWS
            cut_total += cut
            out.extend(head + body[:MAX_TABLE_ROWS])
            more = f"[전체 브리프]({link})" if link else "저장소 브리프 파일"
            out.extend(["", f"*… 외 {cut}건은 {more}에서 볼 수 있습니다.*"])
        else:
            out.extend(rows)
        rows.clear()

    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            rows.append(line)
        else:
            flush()
            out.append(line)
    flush()
    return "\n".join(out) + "\n", cut_total


def latest(folder: Path) -> tuple[Path, Path | None]:
    mds = sorted(folder.glob("univ_bids_*.md"))
    if not mds:
        sys.exit("브리프 파일이 없습니다.")
    md = mds[-1]
    csv = md.with_suffix(".csv")
    return md, csv if csv.exists() else None


def subject_of(md_text: str, md: Path) -> str:
    date = re.search(r"(\d{8})", md.name).group(1)
    d = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    m = re.search(r"\(A (\d+) / B (\d+) / C \d+\)", md_text)
    ax = re.search(r"AX·DX 관련 공고 \((\d+)건", md_text)
    a, b = (m.group(1), m.group(2)) if m else ("?", "?")
    return f"[나라장터 대학·공항 브리프] {d} · A {a}건 · B {b}건 · AX·DX {ax.group(1) if ax else 0}건"


def build(md: Path, csv: Path | None, sender: str, to: list[str]) -> EmailMessage:
    text = md.read_text(encoding="utf-8")
    repo = os.environ.get("GITHUB_REPOSITORY")
    link = f"https://github.com/{repo}/blob/main/reports/{md.name}" if repo else None
    text, _ = shorten_tables(text, link)
    if markdown:
        body = markdown.markdown(text, extensions=["tables"])
    else:
        body = "<pre>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</pre>"
    footer = (f"<p style='color:#656d76;font-size:12px;margin-top:24px'>"
              f"자동 발송: GitHub Actions · <a href='https://github.com/{repo}/tree/main/reports'>"
              f"지난 브리프 보기</a></p>") if repo else ""

    msg = EmailMessage()
    msg["Subject"] = subject_of(text, md)
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(text)  # HTML을 못 여는 메일앱용
    msg.add_alternative(f"<html><head>{STYLE}</head><body>{body}{footer}</body></html>",
                        subtype="html")
    if csv:
        msg.add_attachment(csv.read_bytes(), maintype="text", subtype="csv",
                           filename=csv.name)
    return msg


def mask(user: str) -> str:
    """로그에 남길 계정 표기: 앞 3글자만 보여 준다."""
    local, _, domain = user.partition("@")
    shown = local[:3] + "*" * max(len(local) - 3, 0)
    return f"{shown}@{domain}" if domain else shown


def hint_for(err: Exception, host: str, port: int) -> list[str]:
    """오류 종류별로 사람이 확인할 것을 돌려준다."""
    naver = "naver" in host
    gmail = "gmail" in host
    if isinstance(err, smtplib.SMTPAuthenticationError):
        lines = [f"SMTP 로그인 거부 ({err.smtp_code}): 아이디·비밀번호를 메일 서버가 받아들이지 않았습니다."]
        if naver:
            lines += [
                "1) 네이버 메일 > 환경설정 > POP3/IMAP 설정 > 'IMAP/SMTP 사용'을 '사용함'으로 저장했는지",
                "2) 2단계 인증을 쓰면 로그인 비밀번호가 아니라 '애플리케이션 비밀번호'를 넣었는지 "
                "(내정보 > 보안설정 > 2단계 인증 > 애플리케이션 비밀번호 관리)",
                "3) '해외 로그인 차단'이 켜져 있지 않은지 (GitHub Actions 서버는 해외에 있음)",
            ]
        elif gmail:
            lines += [
                "1) Google 계정에 2단계 인증을 켜고 '앱 비밀번호'(16자리)를 만들어 넣었는지",
                "2) 일반 로그인 비밀번호는 SMTP에 쓸 수 없습니다",
            ]
        else:
            lines += ["1) 메일 서비스에서 SMTP 사용이 켜져 있는지, 앱 비밀번호가 필요한지 확인하세요"]
        lines += ["→ 고친 비밀번호는 저장소 Settings > Secrets and variables > Actions 의 MAIL_PASSWORD 에 넣고 "
                  "Actions 탭에서 'Run workflow'로 다시 실행하세요."]
        return lines
    if isinstance(err, smtplib.SMTPRecipientsRefused):
        return ["받는 주소를 서버가 거부했습니다. Secret MAIL_TO 의 주소(쉼표 구분)를 확인하세요."]
    if isinstance(err, smtplib.SMTPSenderRefused):
        return ["보내는 주소를 서버가 거부했습니다. MAIL_USERNAME 이 실제 로그인 계정과 같은지 확인하세요."]
    if isinstance(err, socket.gaierror):
        return [f"메일 서버 주소 '{host}'를 찾지 못했습니다. Secret SMTP_HOST 오타를 확인하세요 (비우면 smtp.naver.com)."]
    if isinstance(err, (ssl.SSLError, smtplib.SMTPServerDisconnected)):
        return [f"{host}:{port} 와 보안 연결이 끊겼습니다. 465는 SSL, 587은 STARTTLS 입니다. "
                "SMTP_PORT 가 서버 방식과 맞는지 확인하세요."]
    if isinstance(err, (TimeoutError, ConnectionError, OSError)):
        return [f"{host}:{port} 에 접속하지 못했습니다(시간 초과·연결 거부). 서버 주소·포트를 확인하고, "
                "일시 장애일 수 있으니 잠시 뒤 다시 실행해 보세요."]
    return ["예상하지 못한 오류입니다. 아래 원문 메시지를 확인하세요."]


def report_failure(err: Exception, host: str, port: int, user: str, to: list[str]) -> None:
    """오류 원인과 확인할 것을 로그(::error::)와 실행 요약(Summary)에 남긴다. 비밀번호는 쓰지 않는다."""
    hints = hint_for(err, host, port)
    detail = f"{type(err).__name__}: {err}"
    ctx = f"서버 {host}:{port} · 계정 {mask(user)} · 받는 사람 {len(to)}명"
    print(f"::error title=브리프 메일 발송 실패::{hints[0]} ({ctx})")
    for h in hints[1:]:
        print(f"  {h}")
    print(f"  원문: {detail}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n\n## ⚠️ 메일 발송 실패\n\n"
                    f"브리프는 만들어져 `reports/`에 저장됐지만 메일은 나가지 않았습니다.\n\n"
                    f"- {ctx}\n- **{hints[0]}**\n"
                    + "".join(f"- {h}\n" for h in hints[1:])
                    + f"\n원문: `{detail}`\n")


def main() -> int:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else "reports")
    dry = sys.argv[3] if len(sys.argv) > 3 and sys.argv[2] == "--dry-run" else None

    user = os.environ.get("MAIL_USERNAME", "").strip()
    pw = os.environ.get("MAIL_PASSWORD", "").strip()
    sender = user if "@" in user else (f"{user}@naver.com" if user else "brief@example.com")
    domain = sender.rsplit("@", 1)[-1].lower()
    host = (os.environ.get("SMTP_HOST", "").strip()
            or SMTP_BY_DOMAIN.get(domain, "smtp.naver.com"))
    port = int(os.environ.get("SMTP_PORT", "").strip() or 465)
    if "gmail" in host:
        pw = pw.replace(" ", "")   # Gmail 앱 비밀번호는 'abcd efgh ijkl mnop'처럼 공백과 함께 보여 줌
    to = [t.strip() for t in (os.environ.get("MAIL_TO") or sender).split(",") if t.strip()]

    md, csv = latest(folder)
    msg = build(md, csv, sender, to)

    if dry:
        Path(dry).write_bytes(bytes(msg))
        print(f"dry-run: {dry} ({msg['Subject']})")
        return 0
    if not user or not pw:
        print("::warning::MAIL_USERNAME / MAIL_PASSWORD Secret이 없어 메일 발송을 건너뜁니다.")
        return 0

    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
                s.login(user, pw)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls(context=ctx)
                s.login(user, pw)
                s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:   # OSError: 시간 초과·연결 거부·DNS·SSL
        report_failure(e, host, port, user, to)
        return 1
    print(f"메일 발송 완료 → {len(to)}명 ({msg['Subject']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
