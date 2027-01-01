import html
import json
import os
import re
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

CAFE_ID = "10230030"
BOARDS = [
    {"name": "근교", "menu_id": 207},
    {"name": "원정", "menu_id": 208},
    {"name": "암벽", "menu_id": 209},
    {"name": "대간", "menu_id": 210},
    {"name": "야등", "menu_id": 211},
    {"name": "번개", "menu_id": 198},
]


def infer_year(month: int, day: int, ref_date: date) -> int:
    """
    연도가 생략된 월/일에 대해 기준일(KST) 기준 가장 가까운 산행 연도를 추정합니다.
    """
    candidate_year = ref_date.year
    try:
        candidate = date(candidate_year, month, day)
    except ValueError:
        return candidate_year

    diff_days = (candidate - ref_date).days
    if diff_days < -60:
        return candidate_year + 1
    if diff_days > 300:
        return candidate_year - 1
    return candidate_year


def parse_year_token(year_token: str | None, month: int, day: int, ref_date: date) -> int:
    if year_token:
        y = int(year_token)
        return 2000 + y if y < 100 else y
    return infer_year(month, day, ref_date)


def extract_hiking_date_info(title: str, ref_date: date | None = None) -> tuple[str, str, str]:
    """
    게시글 제목에서 산행 일정을 추출해
    (표시용 '{월}월 {일}일', 시작일 'YYYY-MM-DD', 종료일 'YYYY-MM-DD')를 반환합니다.
    패턴이 없으면 ('일정 미표기', '', '')를 반환합니다.
    """
    if not title:
        return "일정 미표기", "", ""

    if ref_date is None:
        kst = timezone(timedelta(hours=9))
        ref_date = datetime.now(kst).date()

    patterns = [
        # 2026년 12월 18일(금)~20일(일), 2027년 1월 8일(금)~1월 10일(일), 2027년1월1~2일, 12월 12일
        (
            "kr",
            r"(?:(\d{2,4})년\s*)?(\d{1,2})\s*월\s*(\d{1,2})(?:\s*일)?(?:\s*\([^)]*\))?"
            r"(?:\s*[~,\-]\s*(?:(\d{1,2})\s*월\s*)?(\d{1,2})\s*일)?(?=\s*일|\s*[(\[\s가-힣~\-,]|$)",
        ),
        # 2026.12.12, 2027. 01. 02, 2026-12-12, 2026/12/12
        ("ymd", r"(?<!\d)(\d{4})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})(?!\d)"),
        # 26.12.12, 27. 01. 02, 26-12-12, 26/12/12
        ("y2md", r"(?<!\d)(2\d)\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})(?!\d)"),
        # 12/12, 12. 12, 12.12, 12-12 (하이픈은 공백 없이 붙은 경우만 허용해 '1 - 2' 오탐 방지)
        ("md", r"(?<!\d)(\d{1,2})(?:\s*[./]\s*|-)(\d{1,2})(?!\d)"),
        # 261220 또는 261220일 (YYMMDD)
        ("yymmdd", r"(?<!\d)(2\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)"),
    ]

    # 한글 '월/일' 패턴은 반드시 '일'이 포함된 경우만 매칭되도록 별도 정규식 사용
    kr_pattern = (
        r"(?:(\d{2,4})년\s*)?(\d{1,2})\s*월\s*(\d{1,2})"
        r"(?:"
        r"\s*일(?:\s*\([^)]*\))?(?:\s*[~,\-]\s*(?:(\d{1,2})\s*월\s*)?(\d{1,2})\s*일)?"
        r"|\s*[~,\-]\s*(?:(\d{1,2})\s*월\s*)?(\d{1,2})\s*일"
        r")"
    )
    patterns[0] = ("kr", kr_pattern)

    for kind, pattern in patterns:
        match = re.search(pattern, title)
        if not match:
            continue

        year_token = None
        end_month = None
        end_day = None

        if kind == "kr":
            year_token = match.group(1)
            month = int(match.group(2))
            day = int(match.group(3))
            if match.group(5):
                end_month = int(match.group(4)) if match.group(4) else month
                end_day = int(match.group(5))
            elif match.group(7):
                end_month = int(match.group(6)) if match.group(6) else month
                end_day = int(match.group(7))
        elif kind in ("ymd", "y2md", "yymmdd"):
            year_token = match.group(1)
            month = int(match.group(2))
            day = int(match.group(3))
        else:  # md
            month = int(match.group(1))
            day = int(match.group(2))

        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue

        year = parse_year_token(year_token, month, day, ref_date)
        try:
            start_dt = date(year, month, day)
        except ValueError:
            continue

        end_dt = start_dt
        if end_month is not None and end_day is not None:
            end_year = year + 1 if end_month < month else year
            try:
                candidate_end = date(end_year, end_month, end_day)
                if candidate_end >= start_dt:
                    end_dt = candidate_end
            except ValueError:
                pass

        return f"{month}월 {day}일", start_dt.isoformat(), end_dt.isoformat()

    return "일정 미표기", "", ""


def extract_hike_summary(
    title: str, category: str, start_iso: str, end_iso: str
) -> tuple[str, list[str]]:
    """
    게시글 제목과 날짜 정보로 산행카드 요약정보(기간 라벨, 키워드 태그 목록)를 생성합니다.
    네이버 카페 개별 게시글 본문은 비로그인 접근이 차단되므로 공개 제목 정보만 활용합니다.
    """
    duration_label = ""
    if start_iso:
        try:
            start_dt = date.fromisoformat(start_iso)
            end_dt = date.fromisoformat(end_iso) if end_iso else start_dt
            days = (end_dt - start_dt).days + 1
            if days >= 2:
                duration_label = f"{days - 1}박 {days}일"
            elif days == 1:
                duration_label = "당일"
        except ValueError:
            pass

    tag_rules = [
        ("정기산행", r"정기\s*산행"),
        ("신년산행", r"신년\s*(?:일출)?\s*산행"),
        ("일출", r"일출"),
        ("무박", r"무박"),
        ("종주", r"종주"),
        ("트레킹", r"트레킹|트래킹"),
        ("둘레길", r"둘레길|옛길|트레일"),
        ("해외", r"네팔|히말|마르디|일본|대만|해외"),
        ("야간", r"야간|야등"),
        ("러닝", r"런|러닝"),
        ("송년회", r"송년회|신년회"),
        ("버스·추가접수", r"호차"),
    ]

    tags: list[str] = []
    title_text = title or ""
    for label, pattern in tag_rules:
        if re.search(pattern, title_text, re.IGNORECASE):
            if label not in tags:
                tags.append(label)
        if len(tags) >= 4:
            break

    return duration_label, tags


def extract_article_id(link: str) -> str:
    """네이버 카페 게시글 링크에서 article_id 숫자를 추출합니다."""
    if not link:
        return ""
    match = re.search(r"/articles/(\d+)", link)
    return match.group(1) if match else ""


def extract_global_notice_ids(page_html: str) -> set[str]:
    """
    렌더링된 네이버 카페 게시판 HTML에서 카페 전체공지(필독: type_required, 전체공지: type_main)의
    article_id 집합을 추출합니다.
    """
    soup = BeautifulSoup(page_html, "html.parser")
    global_ids = set()
    rows = soup.select("table tbody tr")
    if not rows:
        rows = soup.select("ul li")

    for row in rows:
        row_classes = [c.lower() for c in row.get("class", [])]
        if "board-notice" in row_classes and (
            "type_required" in row_classes or "type_main" in row_classes
        ):
            link_el = row.select_one("a.article") or row.select_one("a[href*='/articles/']")
            if not link_el:
                continue
            article_id = extract_article_id(link_el.get("href", "").strip())
            if article_id:
                global_ids.add(article_id)

    return global_ids


def parse_board_html(page_html: str, category: str) -> list[dict]:
    """
    렌더링된 네이버 카페 게시판 HTML에서 게시글 목록을 파싱합니다.
    """
    soup = BeautifulSoup(page_html, "html.parser")
    articles = []
    seen_links = set()

    # 테이블 행(tr) 또는 리스트 아이템(li) 단위로 탐색
    rows = soup.select("table tbody tr")
    if not rows:
        rows = soup.select("ul li")

    for row in rows:
        # 카페 전체공지(필독: type_required, 전체공지: type_main)는 수집 대상에서 제외
        row_classes = [c.lower() for c in row.get("class", [])]
        if "board-notice" in row_classes and (
            "type_required" in row_classes or "type_main" in row_classes
        ):
            continue

        link_el = row.select_one("a.article") or row.select_one("a[href*='/articles/']")
        if not link_el:
            continue

        href = link_el.get("href", "").strip()
        if not href:
            continue
        if href.startswith("/"):
            full_link = f"https://cafe.naver.com{href}"
        elif href.startswith("http"):
            full_link = href
        else:
            full_link = f"https://cafe.naver.com/{href}"

        # 중복 링크 방지
        if full_link in seen_links:
            continue
        seen_links.add(full_link)

        # 제목 텍스트 정제
        raw_title = " ".join(link_el.get_text(" ", strip=True).split())
        if not raw_title:
            continue

        # 공지 여부 판별 (게시판 개별 공지 등)
        row_text = row.get_text(" ", strip=True)
        is_notice = (
            any("notice" in c for c in row_classes)
            or bool(row.select_one("[class*='notice'], [class*='Notice']"))
            or row_text.startswith("공지")
        )
        post_type = "공지" if is_notice else "일반"

        # 말머리 추출 및 제목에서 앞쪽 말머리 중복 제거
        prefix = ""
        prefix_el = row.select_one(
            "[class*='head'], [class*='prefix'], [class*='category'], span.head"
        )
        if prefix_el:
            prefix_text = prefix_el.get_text(" ", strip=True).strip("[] ")
            if prefix_text and prefix_text not in ("공지", category):
                prefix = prefix_text

        m = re.match(r"^\[([^\]]+)\]\s*(.+)$", raw_title)
        if m:
            head_in_title = m.group(1).strip()
            rest_title = m.group(2).strip()
            if head_in_title == "공지":
                raw_title = rest_title
            elif prefix and head_in_title == prefix:
                raw_title = rest_title
            elif not prefix and not re.search(r"\d", head_in_title):
                prefix = head_in_title
                raw_title = rest_title

        # 작성자 추출 (멤버등급 안내 텍스트 제거)
        author = "작성자 미상"
        author_el = row.select_one(
            "[class*='nick'], [class*='writer'], [class*='author'], td.p-nick a"
        )
        if author_el:
            author_text = author_el.get_text(" ", strip=True)
            author_text = re.sub(r"\s*멤버등급\s*:.*$", "", author_text).strip()
            if author_text:
                author = author_text

        # 댓글 수 추출
        comment_count = 0
        cmt_el = row.select_one("a.cmt")
        if cmt_el:
            cmt_match = re.search(r"(\d+)", cmt_el.get_text(" ", strip=True))
            if cmt_match:
                comment_count = int(cmt_match.group(1))

        hiking_date, hiking_date_iso, hiking_end_date_iso = extract_hiking_date_info(raw_title)

        # 산행 날짜가 이미 지난 공지는 수집/출력에서 제외 (KST 기준)
        if hiking_date_iso:
            kst_today_iso = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
            end_iso = hiking_end_date_iso or hiking_date_iso
            if end_iso < kst_today_iso:
                continue

        duration_label, summary_tags = extract_hike_summary(
            raw_title, category, hiking_date_iso, hiking_end_date_iso
        )

        articles.append(
            {
                "category": category,
                "post_type": post_type,
                "is_global_notice": False,
                "prefix": prefix,
                "title": raw_title,
                "comment_count": comment_count,
                "link": full_link,
                "author": author,
                "hiking_date": hiking_date,
                "hiking_date_iso": hiking_date_iso,
                "hiking_end_date_iso": hiking_end_date_iso,
                "duration_label": duration_label,
                "summary_tags": summary_tags,
            }
        )

    return articles


def resolve_missing_dates_with_llm(
    articles: list[dict], ref_date: date | None = None
) -> list[dict]:
    """
    정규식으로 날짜를 찾지 못한('일정 미표기') 공지 제목들만 모아
    Gemini API(환경변수 GEMINI_API_KEY)로 맥락 기반 산행 날짜를 보완합니다.
    API 키가 없거나 호출에 실패해도 기존 데이터를 그대로 유지합니다.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return articles

    missing_indices = [i for i, a in enumerate(articles) if not a.get("hiking_date_iso")]
    if not missing_indices:
        return articles

    if ref_date is None:
        kst = timezone(timedelta(hours=9))
        ref_date = datetime.now(kst).date()

    # 중복 제목은 한 번만 LLM에 질의
    unique_titles: list[str] = []
    title_to_id: dict[str, int] = {}
    for idx in missing_indices:
        t = articles[idx].get("title", "").strip()
        if t and t not in title_to_id:
            title_to_id[t] = len(unique_titles)
            unique_titles.append(t)

    if not unique_titles:
        return articles

    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    weekday_kr = ["월", "화", "수", "목", "금", "토", "일"][ref_date.weekday()]
    items_payload = [{"id": i, "title": t} for i, t in enumerate(unique_titles)]

    prompt = (
        f"오늘 날짜(KST)는 {ref_date.isoformat()} ({weekday_kr}요일)입니다.\n"
        "아래 산악회 공지 제목들에서 실제 산행(행사) 시작일과 종료일을 추출하세요.\n"
        "규칙:\n"
        "1. 연도가 생략되면 오늘 기준 가장 가까운 예정 날짜(보통 오늘 이후)로 추정하세요.\n"
        "2. '이번 주 토요일', '1월 둘째 주' 같은 상대/맥락 표현도 계산하세요.\n"
        "3. 당일 산행이면 end_date는 start_date와 같게 설정하세요.\n"
        "4. 날짜를 전혀 알 수 없는 제목은 start_date와 end_date를 모두 null로 두세요.\n"
        "5. 날짜 형식은 반드시 YYYY-MM-DD입니다.\n"
        "반드시 아래 JSON 배열 형식만 출력하세요:\n"
        '[{"id": 0, "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"}]\n\n'
        f"입력 목록:\n{json.dumps(items_payload, ensure_ascii=False)}"
    )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    print(f"[LLM] 일정 미표기 {len(unique_titles)}건 날짜 추론 요청 (모델: {model})")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"[LLM] 호출 실패(기존 결과 유지): {exc}")
        return articles

    try:
        text = raw_resp["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("LLM 응답이 JSON 배열이 아닙니다.")
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"[LLM] 응답 파싱 실패(기존 결과 유지): {exc}")
        return articles

    resolved_by_id: dict[int, tuple[str, str, str]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        item_id = entry.get("id")
        start_str = entry.get("start_date")
        end_str = entry.get("end_date") or start_str
        if not isinstance(item_id, int) or not start_str:
            continue
        try:
            start_dt = date.fromisoformat(str(start_str).strip())
            end_dt = date.fromisoformat(str(end_str).strip())
        except ValueError:
            continue
        if end_dt < start_dt:
            end_dt = start_dt
        resolved_by_id[item_id] = (
            f"{start_dt.month}월 {start_dt.day}일",
            start_dt.isoformat(),
            end_dt.isoformat(),
        )

    today_iso = ref_date.isoformat()
    result: list[dict] = []
    updated_count = 0
    dropped_past = 0

    for article in articles:
        if not article.get("hiking_date_iso"):
            t = article.get("title", "").strip()
            item_id = title_to_id.get(t)
            if item_id is not None and item_id in resolved_by_id:
                label, start_iso, end_iso = resolved_by_id[item_id]
                if end_iso < today_iso:
                    dropped_past += 1
                    continue
                article["hiking_date"] = label
                article["hiking_date_iso"] = start_iso
                article["hiking_end_date_iso"] = end_iso
                duration_label, summary_tags = extract_hike_summary(
                    article["title"], article["category"], start_iso, end_iso
                )
                article["duration_label"] = duration_label
                article["summary_tags"] = summary_tags
                updated_count += 1
                print(f"[LLM] 보완: {t} -> {label} ({start_iso})")
        result.append(article)

    print(f"[LLM] 완료: {updated_count}건 보완, 지난 산행 {dropped_past}건 제외")
    return result


def scrape_all_boards() -> list[dict]:
    """
    Playwright Chromium headless로 6개 게시판을 순차 접속해 게시글을 수집합니다.
    """
    all_articles = []
    global_notice_ids = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()

        for board in BOARDS:
            category = board["name"]
            menu_id = board["menu_id"]
            url = f"https://cafe.naver.com/f-e/cafes/{CAFE_ID}/menus/{menu_id}?viewType=L"
            print(f"[{category}] 접속 중: {url}")

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                # 동적 게시글 목록 렌더링 대기
                page.wait_for_selector("a[href*='/articles/']", timeout=15000)
                page.wait_for_timeout(800)

                board_html = page.content()
                global_notice_ids.update(extract_global_notice_ids(board_html))
                board_articles = parse_board_html(board_html, category)
                print(f"[{category}] 수집 완료: {len(board_articles)}건")
                all_articles.extend(board_articles)
            except PlaywrightTimeoutError:
                print(f"[{category}] 타임아웃: 게시글 목록을 찾지 못했습니다.")
            except Exception as exc:
                print(f"[{category}] 오류 발생: {exc}")

        browser.close()

    # 정규식으로 날짜를 찾지 못한 공지만 Gemini API로 보완 (GEMINI_API_KEY 설정 시)
    all_articles = resolve_missing_dates_with_llm(all_articles)

    # 카페 전체공지(type_main/type_required)로도 등록된 산행 공지 표시
    global_count = 0
    for article in all_articles:
        if extract_article_id(article.get("link", "")) in global_notice_ids:
            article["is_global_notice"] = True
            global_count += 1
    if global_count:
        print(f"전체공지 산행 표시: {global_count}건")

    return all_articles


def generate_html(articles: list[dict], output_path: str = "index.html") -> None:
    """
    수집된 데이터를 바탕으로 반응형 단일 HTML 대시보드(index.html)를 생성합니다.
    """
    kst = timezone(timedelta(hours=9))
    updated_at = datetime.now(kst).strftime("%Y-%m-%d %H:%M:%S")
    # 전체공지 산행을 최상단에 두고, 나머지는 산행 날짜순(가장 가까운 일정이 위로, 미표기는 맨 아래)으로 정렬
    sorted_articles = sorted(
        articles,
        key=lambda x: (
            0 if x.get("is_global_notice") else 1,
            x.get("hiking_date_iso") or "9999-99-99",
            x.get("category", ""),
            x.get("title", ""),
        ),
    )
    articles_json = json.dumps(sorted_articles, ensure_ascii=False)

    html_content = f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>천지산악회 산행 공지</title>
  <style>
    :root {{
      --bg: #f4f6f9;
      --card: #ffffff;
      --text: #1f2937;
      --muted: #6b7280;
      --primary: #166534;
      --primary-light: #dcfce7;
      --accent: #ea580c;
      --accent-light: #ffedd5;
      --border: #e5e7eb;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{
      max-width: 960px;
      margin: 0 auto;
      padding: 20px 16px 48px;
    }}
    header {{
      background: linear-gradient(135deg, #14532d, #166534);
      color: #fff;
      padding: 28px 20px;
      border-radius: 16px;
      margin-bottom: 20px;
      box-shadow: 0 4px 14px rgba(20, 83, 45, 0.18);
      text-align: center;
    }}
    header h1 {{
      margin: 0 0 8px;
      font-size: 2rem;
      font-weight: 800;
      letter-spacing: -0.02em;
    }}
    .updated-at {{
      font-size: 0.9rem;
      opacity: 0.9;
    }}
    .controls {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
      margin-bottom: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .tab-btn {{
      border: 1px solid var(--border);
      background: #fff;
      color: var(--text);
      padding: 7px 14px;
      border-radius: 999px;
      font-size: 0.875rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .tab-btn:hover {{
      border-color: var(--primary);
      color: var(--primary);
    }}
    .tab-btn.active {{
      background: var(--primary);
      border-color: var(--primary);
      color: #fff;
    }}
    .week-filter-bar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      padding-top: 8px;
      border-top: 1px dashed var(--border);
    }}
    .week-filter-bar.hidden {{
      display: none;
    }}
    .week-filter-label {{
      font-size: 0.825rem;
      font-weight: 600;
      color: var(--muted);
      margin-right: 4px;
    }}
    .week-btn {{
      border: 1px solid #bbf7d0;
      background: #f0fdf4;
      color: var(--primary);
      padding: 6px 13px;
      border-radius: 999px;
      font-size: 0.85rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .week-btn:hover {{
      background: var(--primary-light);
      border-color: var(--primary);
    }}
    .week-btn.active {{
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }}
    .filter-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
    }}
    .search-box {{
      flex: 1;
      min-width: 200px;
      padding: 10px 14px;
      border: 1px solid var(--border);
      border-radius: 10px;
      font-size: 0.95rem;
      outline: none;
    }}
    .search-box:focus {{
      border-color: var(--primary);
    }}
    .date-picker-group {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }}
    .date-picker-trigger {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: #f9fafb;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 14px;
      font-family: inherit;
      font-size: 0.9rem;
      font-weight: 600;
      color: var(--text);
      cursor: pointer;
      user-select: none;
      transition: all 0.15s ease;
    }}
    .date-picker-trigger:hover {{
      border-color: var(--primary);
      color: var(--primary);
      background: #fff;
    }}
    .date-picker-trigger.has-value {{
      border-color: var(--primary);
      background: var(--primary-light);
      color: var(--primary);
    }}
    .calendar-popover {{
      position: absolute;
      top: calc(100% + 8px);
      right: 0;
      z-index: 100;
      width: 320px;
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 16px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.14);
      padding: 14px;
      display: none;
    }}
    .calendar-popover.open {{
      display: block;
    }}
    .cal-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 10px;
    }}
    .cal-month-title {{
      font-size: 0.98rem;
      font-weight: 700;
      color: var(--text);
    }}
    .cal-nav-btn {{
      border: 1px solid var(--border);
      background: #fff;
      color: var(--text);
      width: 30px;
      height: 30px;
      border-radius: 8px;
      font-size: 0.85rem;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
    }}
    .cal-nav-btn:hover {{
      border-color: var(--primary);
      color: var(--primary);
      background: #f0fdf4;
    }}
    .cal-weekdays {{
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      text-align: center;
      font-size: 0.76rem;
      font-weight: 700;
      color: var(--muted);
      margin-bottom: 6px;
    }}
    .cal-weekdays span:first-child {{ color: #dc2626; }}
    .cal-weekdays span:last-child {{ color: #2563eb; }}
    .cal-days {{
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      gap: 4px;
    }}
    .cal-day {{
      position: relative;
      height: 44px;
      border: 1px solid transparent;
      border-radius: 10px;
      background: #fff;
      color: var(--text);
      font-family: inherit;
      font-size: 0.84rem;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: flex-start;
      padding-top: 5px;
      gap: 2px;
      transition: all 0.12s ease;
    }}
    .cal-day:hover {{
      background: #f3f4f6;
      border-color: #d1d5db;
    }}
    .cal-day.empty-cell {{
      pointer-events: none;
      background: transparent;
    }}
    .cal-day.past {{
      opacity: 0.42;
    }}
    .cal-day.sun {{ color: #dc2626; }}
    .cal-day.sat {{ color: #2563eb; }}
    .cal-day.today {{
      border-color: var(--primary);
      background: #f0fdf4;
    }}
    .cal-day.has-events {{
      background: #f8fafc;
      border-color: #dcfce7;
    }}
    .cal-day.selected {{
      background: var(--primary);
      border-color: var(--primary);
      color: #fff;
    }}
    .cal-day.selected .cal-badge {{
      background: #fff;
      color: var(--primary);
    }}
    .cal-badge {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 18px;
      height: 16px;
      padding: 0 5px;
      border-radius: 999px;
      background: var(--accent);
      color: #fff;
      font-size: 0.68rem;
      font-weight: 800;
      line-height: 1;
    }}
    .cal-footer {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 10px;
      padding-top: 8px;
      border-top: 1px solid var(--border);
    }}
    .cal-footer-btn {{
      border: none;
      background: transparent;
      color: var(--primary);
      font-size: 0.8rem;
      font-weight: 700;
      cursor: pointer;
      padding: 4px 6px;
      border-radius: 6px;
    }}
    .cal-footer-btn:hover {{
      background: #f0fdf4;
    }}
    .cal-footer-btn.muted {{
      color: var(--muted);
    }}
    .date-clear-btn {{
      border: none;
      background: #e5e7eb;
      color: #374151;
      border-radius: 8px;
      padding: 9px 11px;
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
      display: none;
    }}
    .date-clear-btn.visible {{
      display: inline-block;
    }}
    .date-clear-btn:hover {{
      background: #d1d5db;
    }}
    .count-info {{
      font-size: 0.875rem;
      color: var(--muted);
      padding-left: 4px;
    }}
    .list-toolbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 10px;
    }}
    .view-toggle {{
      display: inline-flex;
      background: #e5e7eb;
      padding: 3px;
      border-radius: 999px;
      gap: 2px;
    }}
    .view-btn {{
      border: none;
      background: transparent;
      color: #4b5563;
      padding: 5px 14px;
      border-radius: 999px;
      font-size: 0.84rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .view-btn.active {{
      background: #ffffff;
      color: var(--primary);
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.1);
    }}
    .list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .list.hidden,
    .calendar-view.hidden {{
      display: none;
    }}
    .card {{
      display: flex;
      align-items: center;
      gap: 14px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
      color: inherit;
      transition: transform 0.12s ease, box-shadow 0.12s ease, border-color 0.12s ease;
    }}
    .card:hover {{
      transform: translateY(-1px);
      border-color: var(--primary);
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.06);
    }}
    .card-main-link {{
      display: flex;
      align-items: center;
      gap: 14px;
      flex: 1;
      min-width: 0;
      text-decoration: none;
      color: inherit;
    }}
    .card-actions {{
      flex-shrink: 0;
      margin-left: auto;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .card-meta-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 5px;
      margin-top: 6px;
    }}
    .meta-chip {{
      display: inline-flex;
      align-items: center;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 700;
      line-height: 1.4;
      white-space: nowrap;
    }}
    .meta-dday {{
      background: #dcfce7;
      color: #166534;
    }}
    .meta-dday.soon {{
      background: #fee2e2;
      color: #b91c1c;
    }}
    .meta-dday.ongoing {{
      background: #ffedd5;
      color: #c2410c;
    }}
    .meta-duration {{
      background: #ede9fe;
      color: #6d28d9;
    }}
    .meta-range {{
      background: #f3f4f6;
      color: #4b5563;
      font-weight: 600;
    }}
    .meta-tag {{
      background: #f0f9ff;
      color: #0369a1;
      font-weight: 600;
    }}
    .ics-btn {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      border: 1px solid #bbf7d0;
      background: #f0fdf4;
      color: var(--primary);
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
      white-space: nowrap;
      transition: all 0.15s ease;
    }}
    .ics-btn:hover {{
      background: var(--primary);
      border-color: var(--primary);
      color: #ffffff;
    }}
    .calendar-view {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
    }}
    .fullcal-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 12px;
    }}
    .fullcal-nav {{
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .fullcal-title {{
      font-size: 1.15rem;
      font-weight: 800;
      color: var(--text);
      min-width: 110px;
      text-align: center;
    }}
    .fullcal-legend {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 0.72rem;
      color: var(--muted);
    }}
    .legend-dot {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-weight: 600;
    }}
    .legend-dot::before {{
      content: "";
      width: 8px;
      height: 8px;
      border-radius: 50%;
      display: inline-block;
    }}
    .cat-근교 {{ background: #dcfce7; color: #166534; }}
    .cat-원정 {{ background: #dbeafe; color: #1d4ed8; }}
    .cat-암벽 {{ background: #fee2e2; color: #b91c1c; }}
    .cat-대간 {{ background: #ede9fe; color: #6d28d9; }}
    .cat-야등 {{ background: #fef3c7; color: #92400e; }}
    .cat-번개 {{ background: #e0f2fe; color: #0369a1; }}
    .legend-dot.l-근교::before {{ background: #16a34a; }}
    .legend-dot.l-원정::before {{ background: #2563eb; }}
    .legend-dot.l-암벽::before {{ background: #dc2626; }}
    .legend-dot.l-대간::before {{ background: #7c3aed; }}
    .legend-dot.l-야등::before {{ background: #d97706; }}
    .legend-dot.l-번개::before {{ background: #0284c7; }}
    .fullcal-weekdays {{
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      gap: 4px;
      margin-bottom: 4px;
      text-align: center;
      font-size: 0.8rem;
      font-weight: 700;
      color: var(--muted);
    }}
    .fullcal-weekdays span:first-child {{ color: #dc2626; }}
    .fullcal-weekdays span:last-child {{ color: #2563eb; }}
    .fullcal-grid {{
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      gap: 4px;
    }}
    .fullcal-cell {{
      min-height: 92px;
      border: 1px solid #f1f5f9;
      border-radius: 10px;
      padding: 5px;
      background: #ffffff;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      gap: 3px;
      transition: border-color 0.12s ease, background 0.12s ease;
      overflow: hidden;
    }}
    .fullcal-cell:hover {{
      border-color: var(--primary);
      background: #f8fafc;
    }}
    .fullcal-cell.empty-cell {{
      background: #f8fafc;
      border-color: transparent;
      cursor: default;
    }}
    .fullcal-cell.is-today {{
      border: 2px solid var(--primary);
      background: #f0fdf4;
    }}
    .fullcal-cell.is-selected {{
      border: 2px solid var(--accent);
      background: #fff7ed;
    }}
    .fullcal-day-num {{
      font-size: 0.78rem;
      font-weight: 700;
      color: #374151;
      line-height: 1.2;
      margin-bottom: 1px;
    }}
    .fullcal-cell.is-sun .fullcal-day-num {{ color: #dc2626; }}
    .fullcal-cell.is-sat .fullcal-day-num {{ color: #2563eb; }}
    .fullcal-event {{
      display: block;
      width: 100%;
      border: none;
      text-align: left;
      padding: 2px 5px;
      border-radius: 5px;
      font-size: 0.69rem;
      font-weight: 700;
      line-height: 1.25;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      cursor: pointer;
    }}
    .fullcal-event.is-global {{
      background: #fef3c7;
      color: #92400e;
      border-left: 3px solid #f59e0b;
    }}
    .fullcal-more {{
      font-size: 0.68rem;
      color: var(--muted);
      font-weight: 700;
      padding-left: 3px;
    }}
    .cal-detail-panel {{
      margin-top: 16px;
      padding-top: 14px;
      border-top: 1px dashed var(--border);
    }}
    .cal-detail-title {{
      font-size: 0.95rem;
      font-weight: 800;
      color: var(--text);
      margin-bottom: 10px;
    }}
    .cal-detail-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .cal-undated {{
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1px dashed var(--border);
    }}
    .cal-undated-title {{
      font-size: 0.85rem;
      font-weight: 700;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .card.global-notice {{
      background: #fffbeb;
      border-color: #f59e0b;
      border-left: 5px solid #f59e0b;
    }}
    .card.global-notice:hover {{
      background: #fef3c7;
      border-color: #d97706;
    }}
    .card.global-notice .date-badge {{
      background: #fde68a;
      color: #92400e;
    }}
    .card.global-notice .date-badge.none {{
      background: #fef3c7;
      color: #92400e;
    }}
    .date-badge {{
      flex-shrink: 0;
      min-width: 84px;
      text-align: center;
      padding: 8px 10px;
      border-radius: 10px;
      font-size: 0.875rem;
      font-weight: 700;
      background: var(--primary-light);
      color: var(--primary);
    }}
    .date-badge.none {{
      background: #f3f4f6;
      color: var(--muted);
      font-weight: 500;
    }}
    .card-body {{
      flex: 1;
      min-width: 0;
    }}
    .card-title-row {{
      display: block;
      line-height: 1.55;
    }}
    .badge {{
      display: inline-block;
      vertical-align: middle;
      padding: 2px 8px;
      margin-right: 5px;
      border-radius: 6px;
      font-size: 0.75rem;
      font-weight: 700;
      line-height: 1.4;
    }}
    .badge-cat {{
      background: #e0f2fe;
      color: #0369a1;
    }}
    .badge-notice {{
      background: var(--accent-light);
      color: var(--accent);
    }}
    .badge-global {{
      background: #f59e0b;
      color: #ffffff;
    }}
    .badge-prefix {{
      background: #f3f4f6;
      color: #374151;
    }}
    .title-text {{
      vertical-align: middle;
      font-size: 1rem;
      font-weight: 600;
      word-break: break-word;
    }}
    .comment-count {{
      display: inline-block;
      vertical-align: middle;
      font-size: 0.9rem;
      font-weight: 700;
      color: var(--accent);
      margin-left: 5px;
      white-space: nowrap;
    }}
    .author {{
      flex-shrink: 0;
      margin-left: auto;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 5px 12px;
      border-radius: 999px;
      background: #f1f5f9;
      border: 1px solid #cbd5e1;
      font-size: 0.825rem;
      font-weight: 700;
      color: #334155;
      white-space: nowrap;
      letter-spacing: -0.01em;
    }}
    .card:hover .author {{
      background: #ecfdf5;
      border-color: #86efac;
      color: var(--primary);
    }}
    .empty {{
      text-align: center;
      padding: 40px 16px;
      color: var(--muted);
      background: var(--card);
      border: 1px dashed var(--border);
      border-radius: 12px;
    }}
    @media (max-width: 600px) {{
      header h1 {{
        font-size: 1.6rem;
      }}
      .filter-row {{
        flex-direction: column;
        align-items: stretch;
      }}
      .search-box {{
        width: 100%;
        min-width: 0;
      }}
      .date-picker-group {{
        width: 100%;
      }}
      .date-picker-trigger {{
        flex: 1;
        justify-content: center;
      }}
      .calendar-popover {{
        left: 0;
        right: 0;
        width: 100%;
      }}
      .card {{
        flex-wrap: wrap;
        align-items: flex-start;
        gap: 10px;
      }}
      .card-main-link {{
        flex-wrap: wrap;
        flex-basis: 100%;
        gap: 8px;
      }}
      .date-badge {{
        min-width: auto;
        padding: 4px 10px;
      }}
      .card-body {{
        flex-basis: 100%;
      }}
      .card-actions {{
        width: 100%;
        margin-left: 0;
        justify-content: space-between;
        padding-top: 6px;
        border-top: 1px dashed #e5e7eb;
      }}
      .author {{
        padding: 4px 10px;
        font-size: 0.8rem;
      }}
      .fullcal-cell {{
        min-height: 68px;
        padding: 3px;
      }}
      .fullcal-event {{
        font-size: 0.62rem;
        padding: 1px 3px;
      }}
      .calendar-view {{
        padding: 10px;
      }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>천지산악회 산행 공지</h1>
      <div class="updated-at">마지막 업데이트: {html.escape(updated_at)}</div>
    </header>

    <section class="controls">
      <div class="tabs" id="categoryTabs">
        <button class="tab-btn active" data-cat="전체">전체</button>
        <button class="tab-btn" data-cat="근교">근교</button>
        <button class="tab-btn" data-cat="원정">원정</button>
        <button class="tab-btn" data-cat="암벽">암벽</button>
        <button class="tab-btn" data-cat="대간">대간</button>
        <button class="tab-btn" data-cat="야등">야등</button>
        <button class="tab-btn" data-cat="번개">번개</button>
      </div>
      <div class="week-filter-bar" id="weekFilterBar">
        <span class="week-filter-label">주간 빠른 필터:</span>
        <button type="button" class="week-btn" id="thisWeekBtn" data-week="this">이번주</button>
        <button type="button" class="week-btn" id="nextWeekBtn" data-week="next">다음주</button>
      </div>
      <div class="filter-row">
        <input
          type="text"
          id="searchInput"
          class="search-box"
          placeholder="제목 또는 산행 날짜(예: 12월 19일) 검색..."
        />
        <div class="date-picker-group" id="datePickerGroup">
          <button type="button" class="date-picker-trigger" id="datePickerTrigger" aria-expanded="false">
            <span id="datePickerText">📅 날짜 선택</span>
          </button>
          <button type="button" id="dateClearBtn" class="date-clear-btn">초기화</button>
          <div class="calendar-popover" id="calendarPopover" role="dialog" aria-label="산행 일정 달력">
            <div class="cal-header">
              <button type="button" class="cal-nav-btn" id="calPrevBtn" aria-label="이전 달">◀</button>
              <span class="cal-month-title" id="calMonthTitle"></span>
              <button type="button" class="cal-nav-btn" id="calNextBtn" aria-label="다음 달">▶</button>
            </div>
            <div class="cal-weekdays">
              <span>일</span><span>월</span><span>화</span><span>수</span><span>목</span><span>금</span><span>토</span>
            </div>
            <div class="cal-days" id="calDays"></div>
            <div class="cal-footer">
              <button type="button" class="cal-footer-btn" id="calTodayBtn">이번 달로</button>
              <button type="button" class="cal-footer-btn muted" id="calClearBtn">선택 해제</button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <div class="list-toolbar">
      <div class="count-info" id="countInfo"></div>
      <div class="view-toggle" role="group" aria-label="보기 방식 전환">
        <button type="button" class="view-btn active" id="viewListBtn" data-view="list">📋 리스트</button>
        <button type="button" class="view-btn" id="viewCalendarBtn" data-view="calendar">📅 달력</button>
      </div>
    </div>
    <main class="list" id="articleList"></main>
    <section class="calendar-view hidden" id="calendarView" aria-label="월간 산행 달력">
      <div class="fullcal-header">
        <div class="fullcal-nav">
          <button type="button" class="cal-nav-btn" id="fullCalPrevBtn" aria-label="이전 달">◀</button>
          <span class="fullcal-title" id="fullCalTitle"></span>
          <button type="button" class="cal-nav-btn" id="fullCalNextBtn" aria-label="다음 달">▶</button>
          <button type="button" class="cal-footer-btn" id="fullCalTodayBtn">이번 달</button>
        </div>
        <div class="fullcal-legend">
          <span class="legend-dot l-근교">근교</span>
          <span class="legend-dot l-원정">원정</span>
          <span class="legend-dot l-암벽">암벽</span>
          <span class="legend-dot l-대간">대간</span>
          <span class="legend-dot l-야등">야등</span>
          <span class="legend-dot l-번개">번개</span>
        </div>
      </div>
      <div class="fullcal-weekdays">
        <span>일</span><span>월</span><span>화</span><span>수</span><span>목</span><span>금</span><span>토</span>
      </div>
      <div class="fullcal-grid" id="fullCalGrid"></div>
      <div class="cal-detail-panel" id="calDetailPanel"></div>
      <div class="cal-undated" id="calUndatedPanel"></div>
    </section>
  </div>

  <script>
    const ARTICLES = {articles_json};
    const IS_MOBILE = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent);
    const FILTER_STORAGE_KEY = "cheonji_notice_filters_v1";
    const VALID_CATEGORIES = new Set(["전체", "근교", "원정", "암벽", "대간", "야등", "번개"]);
    let selectedCategory = "전체";
    let selectedWeek = ""; // "", "this", "next"
    let selectedDate = ""; // "YYYY-MM-DD" or ""
    let viewMode = "list"; // "list" | "calendar"
    let fullCalYear = 0;
    let fullCalMonth = 0; // 0-indexed
    let fullCalSelectedDate = "";
    let currentFilteredMap = new Map();

    const tabsEl = document.getElementById("categoryTabs");
    const weekFilterBarEl = document.getElementById("weekFilterBar");
    const thisWeekBtn = document.getElementById("thisWeekBtn");
    const nextWeekBtn = document.getElementById("nextWeekBtn");
    const searchEl = document.getElementById("searchInput");
    const datePickerGroupEl = document.getElementById("datePickerGroup");
    const datePickerTriggerEl = document.getElementById("datePickerTrigger");
    const datePickerTextEl = document.getElementById("datePickerText");
    const dateClearBtn = document.getElementById("dateClearBtn");
    const calendarPopoverEl = document.getElementById("calendarPopover");
    const calMonthTitleEl = document.getElementById("calMonthTitle");
    const calDaysEl = document.getElementById("calDays");
    const calPrevBtn = document.getElementById("calPrevBtn");
    const calNextBtn = document.getElementById("calNextBtn");
    const calTodayBtn = document.getElementById("calTodayBtn");
    const calClearBtn = document.getElementById("calClearBtn");
    const listEl = document.getElementById("articleList");
    const countEl = document.getElementById("countInfo");
    const viewListBtn = document.getElementById("viewListBtn");
    const viewCalendarBtn = document.getElementById("viewCalendarBtn");
    const calendarViewEl = document.getElementById("calendarView");
    const fullCalPrevBtn = document.getElementById("fullCalPrevBtn");
    const fullCalNextBtn = document.getElementById("fullCalNextBtn");
    const fullCalTodayBtn = document.getElementById("fullCalTodayBtn");
    const fullCalTitleEl = document.getElementById("fullCalTitle");
    const fullCalGridEl = document.getElementById("fullCalGrid");
    const calDetailPanelEl = document.getElementById("calDetailPanel");
    const calUndatedPanelEl = document.getElementById("calUndatedPanel");

    function escapeHtml(str) {{
      return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function getArticleLink(link) {{
      if (!IS_MOBILE) return link;
      const match = link.match(new RegExp("/cafes/(\\\\d+)/articles/(\\\\d+)"));
      if (match) {{
        return `https://m.cafe.naver.com/ca-fe/web/cafes/${{match[1]}}/articles/${{match[2]}}`;
      }}
      return link;
    }}

    function formatIsoDate(d) {{
      const y = d.getUTCFullYear();
      const m = String(d.getUTCMonth() + 1).padStart(2, "0");
      const day = String(d.getUTCDate()).padStart(2, "0");
      return `${{y}}-${{m}}-${{day}}`;
    }}

    function formatShortDate(d) {{
      return `${{d.getUTCMonth() + 1}}/${{d.getUTCDate()}}`;
    }}

    function getKstTodayUtc() {{
      const nowKst = new Date(Date.now() + 9 * 60 * 60 * 1000);
      return new Date(Date.UTC(
        nowKst.getUTCFullYear(),
        nowKst.getUTCMonth(),
        nowKst.getUTCDate()
      ));
    }}

    const INIT_TODAY = getKstTodayUtc();
    let calViewYear = INIT_TODAY.getUTCFullYear();
    let calViewMonth = INIT_TODAY.getUTCMonth(); // 0-indexed
    fullCalYear = INIT_TODAY.getUTCFullYear();
    fullCalMonth = INIT_TODAY.getUTCMonth();
    fullCalSelectedDate = formatIsoDate(INIT_TODAY);

    function parseIsoUtc(isoStr) {{
      const [y, m, d] = isoStr.split("-").map(Number);
      return new Date(Date.UTC(y, m - 1, d));
    }}

    function diffDaysIso(fromIso, toIso) {{
      return Math.round((parseIsoUtc(toIso) - parseIsoUtc(fromIso)) / 86400000);
    }}

    function formatKoreanShortDate(isoStr) {{
      const parts = isoStr.split("-");
      return `${{Number(parts[1])}}월 ${{Number(parts[2])}}일`;
    }}

    function getArticleKey(item) {{
      return `${{item.category}}|${{item.link}}`;
    }}

    function computeSummaryMeta(item, todayIso) {{
      const startIso = item.hiking_date_iso || "";
      const endIso = item.hiking_end_date_iso || startIso;
      let ddayLabel = "";
      let ddayClass = "";
      let durationLabel = item.duration_label || "";
      let rangeLabel = "";

      if (startIso) {{
        const startDiff = diffDaysIso(todayIso, startIso);
        const endDiff = diffDaysIso(todayIso, endIso);
        if (startDiff > 0) {{
          ddayLabel = `D-${{startDiff}}`;
          if (startDiff <= 3) ddayClass = "soon";
        }} else if (startDiff === 0 && endDiff === 0) {{
          ddayLabel = "오늘";
          ddayClass = "ongoing";
        }} else if (startDiff <= 0 && endDiff >= 0) {{
          ddayLabel = "진행중";
          ddayClass = "ongoing";
        }}

        const days = diffDaysIso(startIso, endIso) + 1;
        if (!durationLabel && days >= 2) {{
          durationLabel = `${{days - 1}}박 ${{days}}일`;
        }}
        if (endIso && endIso > startIso) {{
          rangeLabel = `${{formatKoreanShortDate(startIso)}} ~ ${{formatKoreanShortDate(endIso)}}`;
        }}
      }}

      let tags = Array.isArray(item.summary_tags) ? item.summary_tags : [];
      if (tags.length === 0 && item.title) {{
        const fallbackRules = [
          ["정기산행", /정기\\s*산행/i],
          ["신년산행", /신년\\s*(?:일출)?\\s*산행/i],
          ["일출", /일출/i],
          ["무박", /무박/i],
          ["종주", /종주/i],
          ["트레킹", /트레킹|트래킹/i],
          ["둘레길", /둘레길|옛길|트레일/i],
          ["해외", /네팔|히말|마르디|일본|대만|해외/i],
          ["야간", /야간|야등/i],
          ["러닝", /런|러닝/i],
          ["송년회", /송년회|신년회/i],
          ["버스·추가접수", /호차/i],
        ];
        const found = [];
        for (const [label, re] of fallbackRules) {{
          if (re.test(item.title)) found.push(label);
          if (found.length >= 4) break;
        }}
        tags = found;
      }}

      return {{ ddayLabel, ddayClass, durationLabel, rangeLabel, tags }};
    }}

    function escapeIcsText(str) {{
      return String(str || "")
        .replace(/\\\\/g, "\\\\\\\\")
        .replace(/\\n/g, "\\\\n")
        .replace(/,/g, "\\\\,")
        .replace(/;/g, "\\\\;");
    }}

    function toIcsDate(isoStr) {{
      return isoStr.replace(/-/g, "");
    }}

    function addDaysIso(isoStr, days) {{
      const d = parseIsoUtc(isoStr);
      d.setUTCDate(d.getUTCDate() + days);
      return formatIsoDate(d);
    }}

    function downloadIcs(item) {{
      const startIso = item.hiking_date_iso || "";
      if (!startIso) return;
      const endIso = item.hiking_end_date_iso || startIso;
      const endExclusiveIso = addDaysIso(endIso, 1);
      const idMatch = String(item.link || "").match(/\\/articles\\/(\\d+)/);
      const uid = `${{idMatch ? idMatch[1] : Date.now()}}-${{startIso}}@cheonji.solo2040`;
      const now = new Date();
      const dtStamp = now.toISOString().replace(/[-:]/g, "").split(".")[0] + "Z";
      const meta = computeSummaryMeta(item, formatIsoDate(getKstTodayUtc()));
      const descParts = [
        `유형: ${{item.category}}`,
        `공지자: ${{item.author}}`,
      ];
      if (meta.durationLabel) descParts.push(`일정: ${{meta.durationLabel}}`);
      if (meta.tags.length > 0) descParts.push(`키워드: ${{meta.tags.map((t) => "#" + t).join(" ")}}`);
      descParts.push(`원문: ${{getArticleLink(item.link)}}`);

      const summary = `[천지/${{item.category}}] ${{item.title}}`;
      const icsLines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Cheonji Hiking Club//Notice Dashboard//KO",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        `UID:${{uid}}`,
        `DTSTAMP:${{dtStamp}}`,
        `DTSTART;VALUE=DATE:${{toIcsDate(startIso)}}`,
        `DTEND;VALUE=DATE:${{toIcsDate(endExclusiveIso)}}`,
        `SUMMARY:${{escapeIcsText(summary)}}`,
        `DESCRIPTION:${{escapeIcsText(descParts.join("\\n"))}}`,
        `URL:${{getArticleLink(item.link)}}`,
        "END:VEVENT",
        "END:VCALENDAR",
      ];

      const blob = new Blob([icsLines.join("\\r\\n") + "\\r\\n"], {{ type: "text/calendar;charset=utf-8" }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      const safeTitle = String(item.title || "산행").replace(/[\\\\/:*?\"<>|\\s]+/g, "_").slice(0, 30);
      a.href = url;
      a.download = `${{startIso}}_${{safeTitle}}.ics`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }}

    function getKstWeekRange(weekOffset) {{
      const todayUtc = getKstTodayUtc();
      const dayOfWeek = todayUtc.getUTCDay(); // 0:일 ~ 6:토
      const diffToMonday = dayOfWeek === 0 ? -6 : 1 - dayOfWeek;

      const monday = new Date(todayUtc);
      monday.setUTCDate(todayUtc.getUTCDate() + diffToMonday + weekOffset * 7);

      const sunday = new Date(monday);
      sunday.setUTCDate(monday.getUTCDate() + 6);

      return {{
        startIso: formatIsoDate(monday),
        endIso: formatIsoDate(sunday),
        label: `${{formatShortDate(monday)}}~${{formatShortDate(sunday)}}`,
      }};
    }}

    const THIS_WEEK = getKstWeekRange(0);
    const NEXT_WEEK = getKstWeekRange(1);
    thisWeekBtn.textContent = `이번주 (${{THIS_WEEK.label}})`;
    nextWeekBtn.textContent = `다음주 (${{NEXT_WEEK.label}})`;

    function getBaseActiveArticles(todayIso) {{
      const seenArticleIds = new Set();
      return ARTICLES.filter((item) => {{
        const itemStart = item.hiking_date_iso || "";
        const itemEnd = item.hiking_end_date_iso || itemStart;
        if (itemStart && itemEnd < todayIso) return false;
        if (selectedCategory !== "전체" && item.category !== selectedCategory) return false;
        if (selectedCategory === "전체") {{
          const match = item.link.match(new RegExp("/articles/(\\\\d+)"));
          if (match) {{
            if (seenArticleIds.has(match[1])) return false;
            seenArticleIds.add(match[1]);
          }}
        }}
        return true;
      }});
    }}

    function renderCalendar() {{
      const todayIso = formatIsoDate(getKstTodayUtc());
      const baseItems = getBaseActiveArticles(todayIso);

      calMonthTitleEl.textContent = `${{calViewYear}}년 ${{calViewMonth + 1}}월`;

      const firstDay = new Date(Date.UTC(calViewYear, calViewMonth, 1));
      const startWeekday = firstDay.getUTCDay();
      const daysInMonth = new Date(Date.UTC(calViewYear, calViewMonth + 1, 0)).getUTCDate();

      let cellsHtml = "";
      for (let i = 0; i < startWeekday; i++) {{
        cellsHtml += `<div class="cal-day empty-cell"></div>`;
      }}

      for (let day = 1; day <= daysInMonth; day++) {{
        const d = new Date(Date.UTC(calViewYear, calViewMonth, day));
        const iso = formatIsoDate(d);
        const weekday = d.getUTCDay();

        let count = 0;
        for (const item of baseItems) {{
          const s = item.hiking_date_iso || "";
          const e = item.hiking_end_date_iso || s;
          if (s && s <= iso && iso <= e) {{
            count++;
          }}
        }}

        const classes = ["cal-day"];
        if (weekday === 0) classes.push("sun");
        if (weekday === 6) classes.push("sat");
        if (iso < todayIso) classes.push("past");
        if (iso === todayIso) classes.push("today");
        if (count > 0) classes.push("has-events");
        if (iso === selectedDate) classes.push("selected");

        const badgeHtml = count > 0 ? `<span class="cal-badge">${{count}}</span>` : "";
        cellsHtml += `
          <button type="button" class="${{classes.join(" ")}}" data-date="${{iso}}" title="${{iso}}${{count > 0 ? ` (공지 ${{count}}건)` : ""}}">
            <span>${{day}}</span>
            ${{badgeHtml}}
          </button>
        `;
      }}

      calDaysEl.innerHTML = cellsHtml;
    }}

    function openCalendar() {{
      if (selectedDate) {{
        const parts = selectedDate.split("-");
        calViewYear = Number(parts[0]);
        calViewMonth = Number(parts[1]) - 1;
      }} else {{
        const today = getKstTodayUtc();
        calViewYear = today.getUTCFullYear();
        calViewMonth = today.getUTCMonth();
      }}
      renderCalendar();
      calendarPopoverEl.classList.add("open");
      datePickerTriggerEl.setAttribute("aria-expanded", "true");
    }}

    function closeCalendar() {{
      calendarPopoverEl.classList.remove("open");
      datePickerTriggerEl.setAttribute("aria-expanded", "false");
    }}

    function updateWeekButtonsUI() {{
      weekFilterBarEl.classList.toggle("hidden", selectedCategory !== "전체");
      thisWeekBtn.classList.toggle("active", selectedWeek === "this");
      nextWeekBtn.classList.toggle("active", selectedWeek === "next");
    }}

    function updateDatePickerUI() {{
      if (selectedDate) {{
        const parts = selectedDate.split("-");
        datePickerTextEl.textContent = `📅 ${{Number(parts[1])}}월 ${{Number(parts[2])}}일`;
        datePickerTriggerEl.classList.add("has-value");
        dateClearBtn.classList.add("visible");
      }} else {{
        datePickerTextEl.textContent = "📅 날짜 선택";
        datePickerTriggerEl.classList.remove("has-value");
        dateClearBtn.classList.remove("visible");
      }}
    }}

    function saveFilters() {{
      try {{
        localStorage.setItem(FILTER_STORAGE_KEY, JSON.stringify({{
          category: selectedCategory,
          week: selectedWeek,
          date: selectedDate,
          query: searchEl.value,
          viewMode,
        }}));
      }} catch (err) {{}}
    }}

    function loadFilters() {{
      try {{
        const raw = localStorage.getItem(FILTER_STORAGE_KEY);
        if (!raw) return;
        const saved = JSON.parse(raw);
        if (!saved || typeof saved !== "object") return;

        if (typeof saved.category === "string" && VALID_CATEGORIES.has(saved.category)) {{
          selectedCategory = saved.category;
        }}
        if (selectedCategory === "전체" && (saved.week === "this" || saved.week === "next")) {{
          selectedWeek = saved.week;
        }} else {{
          selectedWeek = "";
        }}
        if (typeof saved.date === "string" && new RegExp("^\\\\d{{4}}-\\\\d{{2}}-\\\\d{{2}}$").test(saved.date)) {{
          const todayIso = formatIsoDate(getKstTodayUtc());
          if (saved.date >= todayIso) {{
            selectedDate = saved.date;
            selectedWeek = "";
          }}
        }}
        if (typeof saved.query === "string") {{
          searchEl.value = saved.query;
        }}
        if (saved.viewMode === "list" || saved.viewMode === "calendar") {{
          viewMode = saved.viewMode;
        }}

        document.querySelectorAll(".tab-btn").forEach((b) => {{
          b.classList.toggle("active", b.dataset.cat === selectedCategory);
        }});
      }} catch (err) {{}}
    }}

    function renderCardHtml(item, todayIso) {{
      const isNoDate = item.hiking_date === "일정 미표기";
      const isGlobalNotice = Boolean(item.is_global_notice);
      const globalBadge = isGlobalNotice
        ? `<span class="badge badge-global">전체공지</span>`
        : "";
      const categoryBadge = selectedCategory === "전체"
        ? `<span class="badge badge-cat">[${{escapeHtml(item.category)}}]</span>`
        : "";
      const prefixBadge = (item.category === "암벽" && item.prefix)
        ? `<span class="badge badge-prefix">[${{escapeHtml(item.prefix)}}]</span>`
        : "";

      const commentCount = Number.isFinite(item.comment_count) ? item.comment_count : 0;
      const targetLink = getArticleLink(item.link);
      const meta = computeSummaryMeta(item, todayIso);
      const metaChips = [];
      if (meta.ddayLabel) {{
        metaChips.push(`<span class="meta-chip meta-dday ${{meta.ddayClass}}">${{escapeHtml(meta.ddayLabel)}}</span>`);
      }}
      if (meta.durationLabel && meta.durationLabel !== "당일") {{
        metaChips.push(`<span class="meta-chip meta-duration">${{escapeHtml(meta.durationLabel)}}</span>`);
      }}
      if (meta.rangeLabel) {{
        metaChips.push(`<span class="meta-chip meta-range">${{escapeHtml(meta.rangeLabel)}}</span>`);
      }}
      for (const tag of meta.tags) {{
        metaChips.push(`<span class="meta-chip meta-tag">#${{escapeHtml(tag)}}</span>`);
      }}
      const metaRowHtml = metaChips.length > 0
        ? `<div class="card-meta-row">${{metaChips.join("")}}</div>`
        : "";

      const articleKey = getArticleKey(item);
      const icsBtnHtml = item.hiking_date_iso
        ? `<button type="button" class="ics-btn" data-ics-key="${{escapeHtml(articleKey)}}" title="구글/아이폰 캘린더에 추가(.ics)">📅 캘린더</button>`
        : "";

      return `
        <div class="card${{isGlobalNotice ? " global-notice" : ""}}">
          <a class="card-main-link" href="${{escapeHtml(targetLink)}}" target="_blank" rel="noopener noreferrer">
            <div class="date-badge ${{isNoDate ? "none" : ""}}">
              ${{escapeHtml(item.hiking_date)}}
            </div>
            <div class="card-body">
              <div class="card-title-row">${{globalBadge}}${{categoryBadge}}${{prefixBadge}}<span class="title-text">${{escapeHtml(item.title)}}</span><span class="comment-count">(${{commentCount}})</span></div>
              ${{metaRowHtml}}
            </div>
          </a>
          <div class="card-actions">
            <span class="author">${{escapeHtml(item.author)}}</span>
            ${{icsBtnHtml}}
          </div>
        </div>
      `;
    }}

    function renderCalDetail(filtered, todayIso) {{
      if (!fullCalSelectedDate) {{
        calDetailPanelEl.innerHTML = `<div class="cal-detail-title">날짜를 선택하면 해당 일자의 산행 공지를 볼 수 있습니다.</div>`;
        return;
      }}
      const dayItems = filtered.filter((item) => {{
        const s = item.hiking_date_iso || "";
        const e = item.hiking_end_date_iso || s;
        return s && s <= fullCalSelectedDate && fullCalSelectedDate <= e;
      }});
      const label = formatKoreanShortDate(fullCalSelectedDate);
      if (dayItems.length === 0) {{
        calDetailPanelEl.innerHTML = `<div class="cal-detail-title">${{label}} (${{fullCalSelectedDate}}) — 예정된 산행 공지가 없습니다.</div>`;
        return;
      }}
      calDetailPanelEl.innerHTML = `
        <div class="cal-detail-title">${{label}} 산행 공지 (${{dayItems.length}}건)</div>
        <div class="cal-detail-list">${{dayItems.map((item) => renderCardHtml(item, todayIso)).join("")}}</div>
      `;
    }}

    const CAL_GENERIC_WORDS = new Set([
      "산행", "원정", "근교", "야등", "암벽", "대간", "번개",
      "야간산행", "신년산행", "일출산행", "정기산행", "번개산행", "원정산행", "근교산행",
      "일출", "신년", "금요무박", "토요무박", "무박", "트레킹", "트래킹", "등산", "걷기",
      "관광", "신청", "신청받습니다", "모집", "안내", "공지", "마감", "스포츠클라이밍",
      "클라이밍", "인공암벽", "자연암벽", "함께", "걸어요", "갑니다", "가요", "가자", "가즈아",
      "한", "해를", "보내며", "악마의", "극한여행", "시리즈", "중", "및", "또는",
      "경기옛길", "코리아둘레길", "남파랑길", "해파랑길", "서해랑길", "DMZ", "평화의길",
      "호차", "1호차", "2호차", "3호차", "추가", "긴급", "변경", "취소", "완료",
      "정기", "산행공지", "공지사항"
    ]);
    const CAL_PLACE_SUFFIX_RE = /(산|악|봉|암장|바위|길|런|령|재|섬|트레일|오산|구간|히말|밸리|공원|둘레길)$/;
    const CAL_GENERIC_PLACE_RE = /^(등산|산악|산행|야간산행|정기산행|신년산행|일출산행|트레킹|러닝|마라톤|경기옛길|코리아둘레길|구간)$/;
    const CAL_COUNTRY_WORDS = new Set([
      "네팔", "일본", "중국", "몽골", "대만", "베트남", "스위스", "미국", "캐나다",
      "뉴질랜드", "인도", "페루", "태국", "호주", "이탈리아", "프랑스", "오스트리아",
      "노르웨이", "아이슬란드", "조지아", "키르기스스탄", "튀르키예", "터키", "탄자니아", "케냐"
    ]);

    function extractCalendarLabel(title) {{
      if (!title) return "";
      let s = String(title);

      // 날짜·대괄호·괄호 부가설명·구두점 제거
      s = s
        .replace(/\\[[^\\]]*\\d{{1,4}}\\s*(?:년|[./-])\\s*\\d{{1,2}}[^\\]]*\\]/g, " ")
        .replace(/\\[[^\\]]*\\]/g, " ")
        .replace(/(?:\\d{{2,4}}\\s*년\\s*)?\\d{{1,2}}\\s*월\\s*\\d{{1,2}}\\s*일?(?:\\s*\\([^)]*\\))?(?:\\s*[~,\\-]\\s*(?:\\d{{1,2}}\\s*월\\s*)?\\d{{1,2}}\\s*일?(?:\\s*\\([^)]*\\))?)?/g, " ")
        .replace(/(?:\\d{{2,4}}\\s*[./-]\\s*)?\\d{{1,2}}\\s*[./-]\\s*\\d{{1,2}}\\.?(?:\\s*\\([^)]*\\)|\\s*[월화수목금토일](?:요일)?\\.?)?(?:\\s*[~,\\-]\\s*(?:\\d{{1,2}}\\s*[./-]\\s*)?\\d{{1,2}}\\.?(?:\\s*\\([^)]*\\))?)?/g, " ")
        .replace(/\\b20\\d{{2}}\\s*년\\b/g, " ")
        .replace(/\\b\\d+\\s*(?:탄|차|회|기|호차)\\b/g, " ")
        .replace(/\\([^)]*\\)/g, " ")
        .replace(/[""''"~^!?,…·]+/g, " ")
        .replace(/\\./g, " ");

      // " - " / " + " 분리 (신청·호차 문구 제거, 앞부분이 클라이밍 등 일반어면 뒷부분 우선)
      if (/\\s[-–—]\\s/.test(s)) {{
        const parts = s.split(/\\s[-–—]\\s/).map((p) => p.trim()).filter(Boolean);
        const useful = parts.filter((p) => !/(신청|모집|안내|마감|호차|접수)/.test(p));
        if (useful.length >= 2 && /^(스포츠클라이밍|인공암벽|자연암벽|클라이밍)$/.test(useful[0])) {{
          s = useful[1];
        }} else if (useful.length > 0) {{
          s = useful[0];
        }}
      }}
      if (s.includes("+")) {{
        s = s.split("+")[0];
      }}

      s = s.replace(/&/g, " ");
      s = s.replace(/(갑니다|가즈아|걸어요|신청받습니다|신청|모집|마감|안내|트레킹|산행|야간산행|신년산행|일출산행|정기산행|관광)\\S*/g, " ");
      s = s.replace(/\\s+/g, " ").trim();

      // "코리아둘레길" 포함 시 통일 표기
      if (s.includes("코리아둘레길")) {{
        return "코리아둘레길";
      }}

      // "OO길 N코스" 우선 (예: 경흥길 4코스)
      const courseMatch = s.match(/([가-힣]{{2,}}(?:길|둘레길))\\s*(\\d+\\s*코스)/);
      if (courseMatch) {{
        return `${{courseMatch[1]}} ${{courseMatch[2].replace(/\\s+/g, "")}}`;
      }}

      // "OO구간" 복수 매칭 (예: 보성·장흥)
      const sectionMatches = [...s.matchAll(/([가-힣]{{2,}})구간/g)].map((x) => x[1]);
      if (sectionMatches.length >= 2) {{
        return `${{sectionMatches[0]}}·${{sectionMatches[1]}}`;
      }}
      if (sectionMatches.length === 1) {{
        return `${{sectionMatches[0]}}구간`;
      }}

      const tokens = s.split(" ").filter(Boolean)
        .map((t) => t.replace(/(으로|에서|까지|부터|로|을|를|은|는|이|가|와|과|의)$/g, ""))
        .filter((t) => t && !CAL_GENERIC_WORDS.has(t) && !/^\\d+$/.test(t));

      const placeTokens = [];
      for (const t of tokens) {{
        if (CAL_GENERIC_PLACE_RE.test(t)) continue;
        if (CAL_PLACE_SUFFIX_RE.test(t) || t.includes("트레일")) {{
          if (!placeTokens.includes(t)) {{
            placeTokens.push(t);
          }}
        }}
      }}

      if (placeTokens.length === 1 && placeTokens[0] === "트레일") {{
        const idx = tokens.indexOf("트레일");
        if (idx > 0) {{
          return `${{tokens[idx - 1]}} 트레일`;
        }}
      }}

      if (placeTokens.length >= 2) {{
        return `${{placeTokens[0]}}·${{placeTokens[1]}}`;
      }}
      if (placeTokens.length === 1) {{
        const idx = tokens.indexOf(placeTokens[0]);
        if (idx > 0 && CAL_COUNTRY_WORDS.has(tokens[idx - 1])) {{
          return `${{tokens[idx - 1]}} ${{placeTokens[0]}}`;
        }}
        return placeTokens[0];
      }}
      if (tokens.length >= 2) {{
        return `${{tokens[0]}} ${{tokens[1]}}`;
      }}
      return tokens[0] || String(title).slice(0, 12);
    }}

    function renderFullCalendar(filtered, todayIso) {{
      fullCalTitleEl.textContent = `${{fullCalYear}}년 ${{fullCalMonth + 1}}월`;
      const firstDay = new Date(Date.UTC(fullCalYear, fullCalMonth, 1));
      const startDow = firstDay.getUTCDay();
      const daysInMonth = new Date(Date.UTC(fullCalYear, fullCalMonth + 1, 0)).getUTCDate();

      let html = "";
      for (let i = 0; i < startDow; i++) {{
        html += `<div class="fullcal-cell empty-cell" aria-hidden="true"></div>`;
      }}

      for (let day = 1; day <= daysInMonth; day++) {{
        const iso = `${{fullCalYear}}-${{String(fullCalMonth + 1).padStart(2, "0")}}-${{String(day).padStart(2, "0")}}`;
        const dow = (startDow + day - 1) % 7;
        const dayItems = filtered.filter((item) => {{
          const s = item.hiking_date_iso || "";
          const e = item.hiking_end_date_iso || s;
          return s && s <= iso && iso <= e;
        }});

        const classes = ["fullcal-cell"];
        if (dow === 0) classes.push("is-sun");
        if (dow === 6) classes.push("is-sat");
        if (iso === todayIso) classes.push("is-today");
        if (iso === fullCalSelectedDate) classes.push("is-selected");

        const maxVisible = 3;
        const eventsHtml = dayItems.slice(0, maxVisible).map((item) => {{
          const evClass = item.is_global_notice
            ? "fullcal-event is-global"
            : `fullcal-event cat-${{escapeHtml(item.category)}}`;
          const fullTitle = `[${{item.category}}] ${{item.title}}`;
          const calLabel = extractCalendarLabel(item.title);
          return `<button type="button" class="${{evClass}}" data-date="${{iso}}" title="${{escapeHtml(fullTitle)}}">${{escapeHtml(calLabel)}}</button>`;
        }}).join("");

        const moreHtml = dayItems.length > maxVisible
          ? `<div class="fullcal-more">+${{dayItems.length - maxVisible}}건</div>`
          : "";

        html += `
          <div class="${{classes.join(" ")}}" data-date="${{iso}}">
            <div class="fullcal-day-num">${{day}}</div>
            ${{eventsHtml}}
            ${{moreHtml}}
          </div>
        `;
      }}

      fullCalGridEl.innerHTML = html;
      renderCalDetail(filtered, todayIso);

      const undatedItems = filtered.filter((item) => !item.hiking_date_iso);
      if (undatedItems.length > 0) {{
        calUndatedPanelEl.innerHTML = `
          <div class="cal-undated-title">일정 미표기 공지 (${{undatedItems.length}}건)</div>
          <div class="cal-detail-list">${{undatedItems.map((item) => renderCardHtml(item, todayIso)).join("")}}</div>
        `;
      }} else {{
        calUndatedPanelEl.innerHTML = "";
      }}
    }}

    function updateViewToggleUI() {{
      viewListBtn.classList.toggle("active", viewMode === "list");
      viewCalendarBtn.classList.toggle("active", viewMode === "calendar");
      listEl.classList.toggle("hidden", viewMode !== "list");
      calendarViewEl.classList.toggle("hidden", viewMode !== "calendar");
    }}

    function render() {{
      saveFilters();
      const query = searchEl.value.trim().toLowerCase();
      const todayIso = formatIsoDate(getKstTodayUtc());

      updateDatePickerUI();
      updateWeekButtonsUI();
      updateViewToggleUI();
      if (calendarPopoverEl.classList.contains("open")) {{
        renderCalendar();
      }}

      let filtered = getBaseActiveArticles(todayIso).filter((item) => {{
        const itemStart = item.hiking_date_iso || "";
        const itemEnd = item.hiking_end_date_iso || itemStart;

        // 달력 날짜 선택 필터
        if (selectedDate) {{
          if (!itemStart) return false;
          if (!(itemStart <= selectedDate && selectedDate <= itemEnd)) return false;
        }}

        // 전체 목록 전용 이번주 / 다음주 필터
        if (selectedCategory === "전체" && selectedWeek) {{
          if (!itemStart) return false;
          const range = selectedWeek === "this" ? THIS_WEEK : NEXT_WEEK;
          if (!(itemStart <= range.endIso && itemEnd >= range.startIso)) return false;
        }}

        if (query) {{
          const meta = computeSummaryMeta(item, todayIso);
          const target = `${{item.title}} ${{item.hiking_date}} ${{item.hiking_date_iso || ""}} ${{item.prefix}} ${{item.author}} ${{meta.tags.join(" ")}}`.toLowerCase();
          if (!target.includes(query)) return false;
        }}

        return true;
      }});

      // 전체공지 산행을 최상단에 고정하고, 나머지는 산행 날짜순(가장 가까운 일자가 위로) 정렬
      filtered = [...filtered].sort((a, b) => {{
        const globalDiff = (b.is_global_notice ? 1 : 0) - (a.is_global_notice ? 1 : 0);
        if (globalDiff !== 0) return globalDiff;
        return (a.hiking_date_iso || "9999-99-99").localeCompare(b.hiking_date_iso || "9999-99-99");
      }});

      currentFilteredMap = new Map();
      for (const item of filtered) {{
        currentFilteredMap.set(getArticleKey(item), item);
      }}

      let filterSummary = "";
      if (selectedCategory === "전체" && selectedWeek === "this") {{
        filterSummary = ` (이번주 ${{THIS_WEEK.label}})`;
      }} else if (selectedCategory === "전체" && selectedWeek === "next") {{
        filterSummary = ` (다음주 ${{NEXT_WEEK.label}})`;
      }} else if (selectedDate) {{
        filterSummary = ` (${{selectedDate}})`;
      }}
      countEl.textContent = `총 ${{filtered.length}}건의 산행 공지${{filterSummary}}`;

      if (viewMode === "calendar") {{
        if (selectedDate) {{
          const parts = selectedDate.split("-");
          fullCalYear = Number(parts[0]);
          fullCalMonth = Number(parts[1]) - 1;
          fullCalSelectedDate = selectedDate;
        }}
        renderFullCalendar(filtered, todayIso);
        return;
      }}

      if (filtered.length === 0) {{
        listEl.innerHTML = `<div class="empty">조건에 맞는 산행 공지가 없습니다.</div>`;
        return;
      }}

      listEl.innerHTML = filtered.map((item) => renderCardHtml(item, todayIso)).join("");
    }}

    tabsEl.addEventListener("click", (e) => {{
      const btn = e.target.closest(".tab-btn");
      if (!btn) return;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      selectedCategory = btn.dataset.cat;
      // 현재 탭을 다시 누르거나 다른 분류 탭으로 이동할 때 검색어·날짜·주간 필터를 모두 초기화
      searchEl.value = "";
      selectedDate = "";
      selectedWeek = "";
      closeCalendar();
      render();
    }});

    weekFilterBarEl.addEventListener("click", (e) => {{
      const btn = e.target.closest(".week-btn");
      if (!btn) return;
      const weekType = btn.dataset.week;
      selectedWeek = selectedWeek === weekType ? "" : weekType;
      if (selectedWeek) {{
        selectedDate = "";
      }}
      render();
    }});

    datePickerTriggerEl.addEventListener("click", (e) => {{
      e.stopPropagation();
      if (calendarPopoverEl.classList.contains("open")) {{
        closeCalendar();
      }} else {{
        openCalendar();
      }}
    }});

    calPrevBtn.addEventListener("click", (e) => {{
      e.stopPropagation();
      calViewMonth -= 1;
      if (calViewMonth < 0) {{
        calViewMonth = 11;
        calViewYear -= 1;
      }}
      renderCalendar();
    }});

    calNextBtn.addEventListener("click", (e) => {{
      e.stopPropagation();
      calViewMonth += 1;
      if (calViewMonth > 11) {{
        calViewMonth = 0;
        calViewYear += 1;
      }}
      renderCalendar();
    }});

    calTodayBtn.addEventListener("click", (e) => {{
      e.stopPropagation();
      const today = getKstTodayUtc();
      calViewYear = today.getUTCFullYear();
      calViewMonth = today.getUTCMonth();
      renderCalendar();
    }});

    calClearBtn.addEventListener("click", (e) => {{
      e.stopPropagation();
      selectedDate = "";
      closeCalendar();
      render();
    }});

    calDaysEl.addEventListener("click", (e) => {{
      e.stopPropagation();
      const btn = e.target.closest(".cal-day[data-date]");
      if (!btn) return;
      selectedDate = btn.dataset.date;
      selectedWeek = "";
      closeCalendar();
      render();
    }});

    dateClearBtn.addEventListener("click", () => {{
      selectedDate = "";
      closeCalendar();
      render();
    }});

    document.addEventListener("click", (e) => {{
      if (!datePickerGroupEl.contains(e.target)) {{
        closeCalendar();
      }}
    }});

    document.addEventListener("keydown", (e) => {{
      if (e.key === "Escape") closeCalendar();
    }});

    searchEl.addEventListener("input", render);

    viewListBtn.addEventListener("click", () => {{
      viewMode = "list";
      render();
    }});

    viewCalendarBtn.addEventListener("click", () => {{
      viewMode = "calendar";
      render();
    }});

    fullCalPrevBtn.addEventListener("click", () => {{
      fullCalMonth -= 1;
      if (fullCalMonth < 0) {{
        fullCalMonth = 11;
        fullCalYear -= 1;
      }}
      render();
    }});

    fullCalNextBtn.addEventListener("click", () => {{
      fullCalMonth += 1;
      if (fullCalMonth > 11) {{
        fullCalMonth = 0;
        fullCalYear += 1;
      }}
      render();
    }});

    fullCalTodayBtn.addEventListener("click", () => {{
      const today = getKstTodayUtc();
      fullCalYear = today.getUTCFullYear();
      fullCalMonth = today.getUTCMonth();
      fullCalSelectedDate = formatIsoDate(today);
      selectedDate = "";
      render();
    }});

    fullCalGridEl.addEventListener("click", (e) => {{
      const target = e.target.closest("[data-date]");
      if (!target) return;
      fullCalSelectedDate = target.dataset.date;
      render();
    }});

    document.addEventListener("click", (e) => {{
      const icsBtn = e.target.closest(".ics-btn[data-ics-key]");
      if (!icsBtn) return;
      e.preventDefault();
      e.stopPropagation();
      const item = currentFilteredMap.get(icsBtn.dataset.icsKey);
      if (item) downloadIcs(item);
    }});

    loadFilters();
    render();
  </script>
</body>
</html>
"""

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)
    print(f"대시보드 생성 완료: {output_path} (총 {len(articles)}건)")


if __name__ == "__main__":
    data = scrape_all_boards()
    generate_html(data, "index.html")
