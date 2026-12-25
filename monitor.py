import json
import os
import re
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

URL = os.getenv("TARGET_URL", "https://pokemon.sciencecenter.or.kr/booking/dates")
TARGET_DATE = os.getenv("TARGET_DATE", "2027-01-10")  # YYYY-MM-DD
TARGET_SESSIONS = [
    s.strip()
    for s in os.getenv("TARGET_SESSIONS", "3,4,5").split(",")
    if s.strip()
]
STATE_FILE = Path("state.txt")
SCHEMA_VERSION = 2

# 달력 헤더에 표시된 "YYYY년 M월" 확인
JS_GET_CALENDAR_MONTH = r"""
() => {
  const re = /(\d{4})\s*년\s*(\d{1,2})\s*월/;
  const candidates = Array.from(document.querySelectorAll("h1, h2, h3, h4, span, div, p, strong"))
    .filter((el) => {
      const s = window.getComputedStyle(el);
      if (s.display === "none" || s.visibility === "hidden") return false;
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) return false;
      const t = (el.innerText || "").replace(/\s+/g, " ").trim();
      return t.length <= 20 && re.test(t);
    });
  candidates.sort((a, b) => (a.innerText || "").length - (b.innerText || "").length);
  if (candidates.length === 0) return null;
  const m = (candidates[0].innerText || "").match(re);
  return m ? { year: Number(m[1]), month: Number(m[2]), text: m[0] } : null;
}
"""

# "YYYY년 M월" 헤더와 같은 가로줄에 있는 이전(<)/다음(>) 버튼 클릭
JS_CLICK_MONTH_NAV = r"""
(direction) => {
  const re = /(\d{4})\s*년\s*(\d{1,2})\s*월/;
  const isVisible = (el) => {
    const s = window.getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const headers = Array.from(document.querySelectorAll("h1, h2, h3, h4, span, div, p, strong"))
    .filter(isVisible)
    .filter((el) => {
      const t = (el.innerText || "").replace(/\s+/g, " ").trim();
      return t.length <= 20 && re.test(t);
    });
  headers.sort((a, b) => (a.innerText || "").length - (b.innerText || "").length);
  if (headers.length === 0) return null;

  const hRect = headers[0].getBoundingClientRect();
  const hMidY = (hRect.top + hRect.bottom) / 2;

  let container = headers[0].parentElement;
  for (let i = 0; i < 4 && container; i++) {
    const rowBtns = Array.from(container.querySelectorAll("button, a[role='button']"))
      .filter(isVisible)
      .filter((b) => {
        const br = b.getBoundingClientRect();
        const bMidY = (br.top + br.bottom) / 2;
        return Math.abs(bMidY - hMidY) <= 30;
      });
    if (rowBtns.length >= 2) {
      rowBtns.sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
      const target = direction === "next" ? rowBtns[rowBtns.length - 1] : rowBtns[0];
      if (target.disabled || target.getAttribute("aria-disabled") === "true") return null;
      target.click();
      return (target.getAttribute("aria-label") || target.innerText || direction).trim().slice(0, 40);
    }
    container = container.parentElement;
  }
  return null;
}
"""

# 달력 그리드에서 목표 날짜(10일) 칸 클릭
JS_CLICK_DAY = r"""
({ iso, month, day }) => {
  const isVisible = (el) => {
    const s = window.getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  // 1) data-date / aria-label에 정확한 날짜가 있는 경우 우선 클릭
  const attrSelectors = [
    `[data-date='${iso}']`,
    `[data-day='${iso}']`,
    `[aria-label*='${month}월 ${day}일']`,
    `[aria-label*='${month}/${day}']`,
  ];
  for (const sel of attrSelectors) {
    const el = Array.from(document.querySelectorAll(sel)).find(isVisible);
    if (el) {
      el.click();
      return { ok: true, method: "attr", text: (el.innerText || "").replace(/\s+/g, " ").trim() };
    }
  }

  // 2) "YYYY년 M월" 헤더와 요일/날짜가 함께 있는 달력 컨테이너에서 숫자 '10' 찾기
  const re = /(\d{4})\s*년\s*(\d{1,2})\s*월/;
  const headers = Array.from(document.querySelectorAll("h1, h2, h3, h4, span, div, p, strong"))
    .filter(isVisible)
    .filter((el) => {
      const t = (el.innerText || "").replace(/\s+/g, " ").trim();
      return t.length <= 20 && re.test(t);
    });
  headers.sort((a, b) => (a.innerText || "").length - (b.innerText || "").length);
  if (headers.length === 0) return { ok: false, reason: "no_header" };

  let cal = headers[0].parentElement;
  for (let i = 0; i < 6 && cal; i++) {
    const txt = cal.innerText || "";
    if (txt.includes("일") && txt.includes("월") && txt.includes("토") && /\b28\b/.test(txt)) {
      break;
    }
    cal = cal.parentElement;
  }
  if (!cal) cal = document.body;

  // 숫자 앞뒤에 달력 범례 기호(○ ● • - – — ·)만 허용 -> "10", "10\n○" 매칭 / "2/10", "10:00", "100" 제외
  const dayRe = new RegExp(`^[○●•\\-–—·\\s]*${day}[○●•\\-–—·\\s]*$`);
  const candidates = Array.from(cal.querySelectorAll("button, td, [role='gridcell'], [role='button'], a"))
    .filter(isVisible)
    .filter((el) => dayRe.test((el.innerText || "").replace(/\s+/g, " ").trim()));

  if (candidates.length === 0) {
    const all = Array.from(cal.querySelectorAll("div, span, p")).filter(isVisible);
    for (const el of all) {
      if ((el.innerText || "").trim() === String(day) && el.children.length === 0) {
        candidates.push(el.closest("button, td, [role='gridcell'], [role='button']") || el);
      }
    }
  }
  if (candidates.length === 0) return { ok: false, reason: "day_not_found" };

  candidates.sort((a, b) => {
    const aOp = parseFloat(window.getComputedStyle(a).opacity || "1");
    const bOp = parseFloat(window.getComputedStyle(b).opacity || "1");
    if (aOp !== bOp) return bOp - aOp;
    return (a.innerText || "").length - (b.innerText || "").length;
  });

  candidates[0].click();
  return { ok: true, method: "grid", text: (candidates[0].innerText || "").replace(/\s+/g, " ").trim() };
}
"""

# 오른쪽 패널이 "1/10(일) 회차"인지 확인 + 3·4·5회차 카드 텍스트 추출
JS_EXTRACT_SESSIONS = r"""
({ month, day, targetSessions }) => {
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const bodyText = clean(document.body.innerText || "");
  const headerRe = new RegExp(`(?<!\\d)0?${month}\\s*/\\s*0?${day}(?!\\d)[^\\n]{0,10}회차`);
  const headerMatch = bodyText.match(headerRe);
  const headerFound = Boolean(headerMatch);
  const headerText = headerMatch ? headerMatch[0] : "";

  const isVisible = (el) => {
    const s = window.getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const allEls = Array.from(document.querySelectorAll("div, button, label, li, article, section, a"))
    .filter(isVisible);

  const cards = {};
  for (const num of targetSessions) {
    const ownRe = new RegExp(`(?<!\\d)${num}\\s*회차`);
    const otherRe = new RegExp(`(?<!\\d)(?!${num}\\s*회차)\\d+\\s*회차`);

    const matches = allEls.filter((el) => {
      const t = clean(el.innerText || "");
      if (t.length < 10 || t.length > 260) return false;
      if (!ownRe.test(t)) return false;
      if (otherRe.test(t)) return false;
      if (!t.includes("개인")) return false;
      return t.includes("잔여") || t.includes("매") || t.includes("매진") || t.includes("가능");
    });

    matches.sort((a, b) => clean(a.innerText || "").length - clean(b.innerText || "").length);
    if (matches.length > 0) {
      cards[num] = clean(matches[0].innerText || "");
    }
  }

  return {
    headerFound,
    headerText,
    cards,
    bodySnippet: (document.body.innerText || "").slice(0, 2000),
  };
}
"""


def send_email(subject: str, body: str) -> None:
    gmail_user = os.environ["GMAIL_USER"]
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "")
    to_email = os.getenv("TO_EMAIL") or gmail_user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(gmail_user, gmail_app_password)
        smtp.send_message(msg)


def parse_session_card(num: str, raw_text: str) -> dict:
    """회차 카드에서 '개인 잔여 N매'만 추출 ('단체 잔여 N매', '매진/개인 매진' 배지 변화 무시)."""
    time_m = re.search(r"(\d{2}:\d{2}\s*[~-]\s*\d{2}:\d{2})", raw_text)
    time_str = re.sub(r"\s+", "", time_m.group(1)) if time_m else ""

    personal_remaining = None
    rem_m = re.search(r"개인\s*잔여\s*(\d+)\s*매", raw_text)
    if not rem_m:
        rem_m = re.search(r"개인\s*(\d+)\s*매", raw_text)
    if rem_m:
        personal_remaining = int(rem_m.group(1))
        personal_text = f"개인 잔여 {personal_remaining}매"
    else:
        tail = re.sub(r"^.*?회차\s*(?:\d{2}:\d{2}\s*[~-]\s*\d{2}:\d{2})?", "", raw_text)
        seg_m = re.search(r"개인\s*([^단]+)", tail)
        personal_text = f"개인 {seg_m.group(1).strip()}" if seg_m else ""

    group_remaining = None
    grp_m = re.search(r"단체\s*잔여\s*(\d+)\s*매", raw_text)
    if grp_m:
        group_remaining = int(grp_m.group(1))

    return {
        "session": f"{num}회차",
        "time": time_str,
        "personal_remaining": personal_remaining,
        "personal_text": personal_text,
        "group_remaining_ref": group_remaining,
    }


def fetch_target_sessions() -> tuple[dict, str]:
    y_s, m_s, d_s = TARGET_DATE.split("-")
    target_y, target_m, target_d = int(y_s), int(m_s), int(d_s)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="ko-KR",
            timezone_id="Asia/Seoul",
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        res = page.goto(URL, wait_until="domcontentloaded", timeout=30000)
        if res and res.status >= 400:
            raise RuntimeError(f"HTTP 오류 상태 코드: {res.status}")

        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(2000)

        # 1) 달력을 2027년 1월로 이동
        for _ in range(4):
            cur = page.evaluate(JS_GET_CALENDAR_MONTH)
            if not cur:
                break
            cur_ym = cur["year"] * 12 + cur["month"]
            tgt_ym = target_y * 12 + target_m
            if cur_ym == tgt_ym:
                break
            direction = "next" if cur_ym < tgt_ym else "prev"
            clicked = page.evaluate(JS_CLICK_MONTH_NAV, direction)
            print(f"달력 이동 ({cur['text']} -> {direction}): {clicked}")
            if not clicked:
                break
            page.wait_for_timeout(1200)

        # 2) 오른쪽 패널이 "1/10(일) 회차"인지 확인하고, 아니면 달력에서 "10" 클릭
        extracted = page.evaluate(
            JS_EXTRACT_SESSIONS,
            {"month": target_m, "day": target_d, "targetSessions": TARGET_SESSIONS},
        )
        if not extracted["headerFound"]:
            click_res = page.evaluate(
                JS_CLICK_DAY,
                {"iso": TARGET_DATE, "month": target_m, "day": target_d},
            )
            print(f"달력 {target_d}일 클릭 결과: {click_res}")
            for _ in range(10):
                page.wait_for_timeout(800)
                extracted = page.evaluate(
                    JS_EXTRACT_SESSIONS,
                    {"month": target_m, "day": target_d, "targetSessions": TARGET_SESSIONS},
                )
                if extracted["headerFound"] and len(extracted["cards"]) == len(TARGET_SESSIONS):
                    break

        browser.close()

    if not extracted["headerFound"]:
        return {
            "schema_version": SCHEMA_VERSION,
            "target_date": TARGET_DATE,
            "found": False,
            "sessions": {},
        }, extracted.get("bodySnippet", "")

    parsed_sessions = {}
    for num in TARGET_SESSIONS:
        raw_card = extracted["cards"].get(num)
        if raw_card:
            parsed_sessions[num] = parse_session_card(num, raw_card)

    return {
        "schema_version": SCHEMA_VERSION,
        "target_date": TARGET_DATE,
        "header": extracted["headerText"],
        "found": len(parsed_sessions) == len(TARGET_SESSIONS),
        "sessions": parsed_sessions,
    }, extracted.get("bodySnippet", "")


def build_state_payload(data: dict) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "target_date": data["target_date"],
        "found": data["found"],
        "sessions": {
            num: {
                "session": info["session"],
                "time": info["time"],
                "personal_remaining": info["personal_remaining"],
                "personal_text": info["personal_text"],
            }
            for num, info in sorted(data["sessions"].items(), key=lambda x: int(x[0]))
        },
    }


def format_summary_lines(data: dict) -> str:
    lines = []
    for num in TARGET_SESSIONS:
        info = data["sessions"].get(num)
        if not info:
            lines.append(f"- {num}회차: (미감지)")
            continue
        rem = info["personal_remaining"]
        rem_txt = f"{rem}매" if rem is not None else f"확인 필요 ({info['personal_text']})"
        t_txt = f" ({info['time']})" if info["time"] else ""
        lines.append(f"- {info['session']}{t_txt}: 개인 잔여 {rem_txt}")
    return "\n".join(lines)


def main() -> None:
    current_data, body_snippet = fetch_target_sessions()
    current_state = build_state_payload(current_data)
    current_str = json.dumps(current_state, ensure_ascii=False, indent=2, sort_keys=True)

    prev_state = None
    if STATE_FILE.exists():
        try:
            parsed = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if (
                isinstance(parsed, dict)
                and parsed.get("schema_version") == SCHEMA_VERSION
                and parsed.get("target_date") == TARGET_DATE
            ):
                prev_state = parsed
        except json.JSONDecodeError:
            prev_state = None

    if prev_state is None:
        STATE_FILE.write_text(current_str, encoding="utf-8")
        if not current_data["found"]:
            send_email(
                f"[티켓 알림] {TARGET_DATE} 3·4·5회차 자동 탐색 실패 (1회 진단)",
                (
                    f"1/10(일) 회차 화면 또는 일부 회차 카드를 못 찾았습니다.\n"
                    f"아래 화면 텍스트를 복사해서 붙여넣어 주면 바로 맞춰드릴게요.\n\n"
                    f"바로가기: {URL}\n"
                    f"감지된 회차: {list(current_data['sessions'].keys())}\n\n"
                    f"[화면 텍스트]\n{body_snippet}"
                ),
            )
            print("회차 미감지 — 진단 메일 1회 발송 완료.")
            return

        already_open = [
            num for num, info in current_state["sessions"].items()
            if info["personal_remaining"] is not None and info["personal_remaining"] > 0
        ]
        if already_open:
            subject = f"[티켓 오픈!] 1/10(일) {'·'.join(already_open)}회차 개인 잔여석 있음!"
        else:
            subject = f"[티켓 알림] {TARGET_DATE}(일) 3·4·5회차 개인 감시 시작 확인"

        send_email(
            subject,
            (
                f"{TARGET_DATE}(일) 3·4·5회차 개인 티켓만 감시를 시작했습니다.\n"
                f"(단체 잔여석, 1·2회차, '매진/개인 매진' 배지 변화는 무시합니다.)\n\n"
                f"[현재 감지 결과]\n{format_summary_lines(current_data)}\n\n"
                f"바로가기: {URL}"
            ),
        )
        print("초기 기준 저장 및 시작 확인 메일 발송 완료.")
        return

    if not current_data["found"]:
        print("일시적으로 1/10(일) 3·4·5회차 화면을 못 읽었습니다. 기존 state.txt를 유지하고 종료합니다.")
        sys.exit(1)

    prev_sessions = prev_state.get("sessions", {})
    curr_sessions = current_state["sessions"]

    opened_alerts = []
    uncertain_alerts = []

    for num in TARGET_SESSIONS:
        curr = curr_sessions.get(num)
        prev = prev_sessions.get(num)
        if not curr:
            continue
        c_rem = curr["personal_remaining"]
        p_rem = prev["personal_remaining"] if prev else None
        t_txt = f" ({curr['time']})" if curr["time"] else ""

        if c_rem is not None:
            if p_rem is None and c_rem > 0:
                opened_alerts.append(f"- {curr['session']}{t_txt}: 개인 잔여 {c_rem}매 확인!")
            elif p_rem is not None and c_rem > p_rem:
                opened_alerts.append(f"- {curr['session']}{t_txt}: 개인 잔여 {p_rem}매 → {c_rem}매 (자리 열림!)")
        else:
            if prev and curr["personal_text"] != prev.get("personal_text"):
                uncertain_alerts.append(
                    f"- {curr['session']}{t_txt}: 문구 변경 ('{prev.get('personal_text')}' → '{curr['personal_text']}')"
                )

    if current_state != prev_state:
        STATE_FILE.write_text(current_str, encoding="utf-8")

    if opened_alerts:
        body = (
            f"1/10(일) 개인 티켓 자리가 열렸습니다! 지금 바로 예매하세요!\n\n"
            f"[오픈 감지 회차]\n" + "\n".join(opened_alerts) + "\n\n"
            f"[현재 3·4·5회차 개인 잔여 현황]\n{format_summary_lines(current_data)}\n\n"
            f"바로가기: {URL}"
        )
        send_email("[티켓 오픈!] 1/10(일) 개인 티켓 자리 발생!", body)
        print("티켓 오픈 알림 메일 발송 완료.")
    elif uncertain_alerts:
        body = (
            f"1/10(일) 회차 개인 문구가 예상 형식('잔여 N매')과 다르게 바뀌어 확인이 필요합니다.\n\n"
            f"[변경 내용]\n" + "\n".join(uncertain_alerts) + "\n\n"
            f"바로가기: {URL}"
        )
        send_email("[티켓 확인] 1/10(일) 개인 회차 문구 변경", body)
        print("문구 변경 확인 메일 발송 완료.")
    else:
        if current_state != prev_state:
            print("개인 잔여석이 감소(매진 등)하여 메일 없이 state.txt만 갱신했습니다.")
        else:
            print("[2027-01-10 3·4·5회차 개인] 변화 없음.")


if __name__ == "__main__":
    main()
