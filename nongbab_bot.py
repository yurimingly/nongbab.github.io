"""농밥 봇 — 식당별 식단표 메일을 찾아 첨부(PDF·엑셀)를 읽고, 앱이 보여줄 JSON을 만듭니다.

흐름:  config.CAFETERIAS 의 식당마다 Gmail(IMAP) 검색 → 새 메일의 첨부
      → Gemini(무료 사용량)가 표를 JSON으로 변환 → 형식 검증·정리
      → docs/data/<식당>/weeks/<월요일>.json 저장 → 목록·오프라인 사본 갱신

사용법:
  python nongbab_bot.py                          메일함 확인 후 새 식단표 반영 (GitHub Actions가 이걸 실행)
  python nongbab_bot.py --file 식단.xlsx --cafe center   메일 없이 로컬 파일 하나로 테스트
  python nongbab_bot.py --reprocess              처리한 메일도 다시 훑기 (단, 이미 읽은 파일은 API를 부르지 않음 → 무료)
  python nongbab_bot.py --reprocess --force --cafe center   정말로 다시 읽기 (API 비용 발생, 읽는 방식을 바꿨을 때만)

비용 원칙: 같은 첨부 파일(내용 기준)은 한 번만 API로 읽습니다. 메일이 다시 오거나 전달돼도, 버튼을 여러 번 눌러도
          이미 읽은 파일이면 돈이 들지 않습니다. 실패한 파일은 최대 config.MAX_FAILS_PER_FILE 번까지만 시도합니다.
  python nongbab_bot.py --dump                   원본 첨부만 originals/mail/<식당>/ 에 내려받기 (대조용)
"""
import argparse
import base64
import datetime as dt
import time
import email
import imaplib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

import config

WEEKDAYS = "월화수목금토일"
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


def report(level, msg):
    """콘솔에 찍고, GitHub Actions에서는 실행 화면 상단 알림 + 요약에도 남깁니다 (로그를 안 열어도 원인이 보이게)."""
    print(msg)
    if IN_ACTIONS:
        print(f"::{level}::" + msg.replace("%", "%25").replace("\r", "").replace("\n", "%0A"))
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(("❌ " if level == "error" else "ℹ️ ") + msg.replace("\n", "  \n") + "\n\n")


class Fatal(Exception):
    """설정·로그인·잔액처럼 더 진행할 수 없는 문제"""


class NotInFile(Exception):
    """이 첨부에 이 식당 메뉴가 없음 (예: 이번 주 엑셀에 신관 시트가 빠짐) — 오류 아님, 비용 없음"""

PROMPT = """첨부한 자료는 회사 구내식당의 주간 식단표입니다 (PDF와 확대 이미지, 또는 엑셀 표를 옮긴 텍스트).
표 전체를 빠짐없이 아래 JSON 형식으로 옮겨 주세요. JSON만 출력하고 설명은 붙이지 마세요.

{
  "title": "표 제목 그대로",
  "days": [
    {
      "date": "YYYY-MM-DD",
      "holiday": false,
      "holiday_name": "",
      "meals": [
        {
          "meal": "아침 | 점심 | 저녁 중 하나",
          "label": "표 왼쪽 끝에 적힌 구분 이름 그대로 (예: 활기찬 아침, 건강한 점심)",
          "time": "운영 시간 (예: 7:30~8:40)",
          "note": "그 끼니 전체에 대한 짧은 안내가 있으면 (없으면 빈 문자열)",
          "corners": [
            {"name": "코너 이름", "main": "대표 메뉴 (원산지)", "items": ["반찬 한 줄씩"], "kcal": 788,
             "time": "코너별 시간이 따로 있으면 (없으면 빈 문자열)", "note": "코너에 붙은 짧은 안내 (없으면 빈 문자열)"}
          ]
        }
      ]
    }
  ],
  "shared": [
    {"meal": "끼니", "name": "여러 요일에 걸쳐 합쳐진 칸의 이름 (예: 셀프라면)", "time": "운영 시간", "lines": ["한 줄씩"]}
  ]
}

표 읽는 법:
- 한 끼니 안에 코너(메뉴 선택지)가 여러 개 있습니다. 표 왼쪽 두 번째 칸이 코너 이름입니다 (예: CORNER1, 컵밥, PLUS, CORNER1 인터, 셀비 PLUS, 후식음료, TO샐러드(예약)).
- 코너마다 색칠된 칸(노란색·회색 등)이 맨 위에 있으면 그것이 그 코너의 대표 메뉴(main)이고, 그 아래 흰 칸의 메뉴들이 items입니다.
  대표 메뉴는 국·찌개만이 아니라 볶음·덮밥·우동 등 무엇이든 될 수 있습니다. 대표 메뉴를 items에 다시 넣지 마세요.
- 색칠된 대표 칸 없이 한 칸만 있는 코너(예: 컵밥 "돈가스컵밥 + 국", PLUS "구수한 숭늉", 후식음료 "녹차")는 그 칸 내용을 main에 넣고 items는 [].
- 코너 이름 칸이 비어 있는데 메뉴가 있으면 name은 빈 문자열 ""로 두세요. 이름을 지어내지 마세요.
- 칼로리는 그 코너 바로 아래 Kcal 칸의 숫자, 없으면 null.
- 원산지 괄호는 해당 메뉴 뒤에 그대로 붙이세요. 예: "모둠커틀렛&밥 (치킨가스-계육:국산/멘치가스-돈육:국산)"
- 한 칸 안에서 줄이 바뀌었어도 괄호가 이어지는 한 메뉴는 한 줄로 합치세요.
- 표에 있는 날짜는 모두 days에 넣으세요. 빈 칸이나 회색으로 막힌 날은 holiday=true, meals=[], 사유가 있으면 holiday_name.
- 메뉴 이름은 한 글자씩 확인해서 정확히 옮기세요 (예: '칩'과 '침', '진'과 '전'을 구분). 읽을 수 없는 글자는 [?].
- 엑셀 텍스트로 받은 경우: 셀 주소(예: C7)와 값이 주어지고, 병합된 셀은 범위로 표시됩니다. 같은 열이 같은 날짜입니다.
  [굵게]·[배경:색] 표시는 원본 서식이며, 보통 대표 메뉴나 구분 제목을 뜻합니다.
  메뉴판 맨 위 캠페인 문구(예: '…아침밥 먹기 운동에 동참해 주세요')는 메뉴도 안내(note)도 아니니 어디에도 넣지 마세요.
  짧은 안내 문구(예: '균형미 먹는날')는 그 문구가 적힌 열(같은 날짜)의 코너에만 붙이세요. 다른 날에 복사하지 마세요.
"""

XLSX_NOTE = "아래는 엑셀 식단표의 셀 내용입니다 (형식: 셀주소 [서식] 값). 병합 셀은 '병합 범위' 목록을 참고하세요."


# ─────────────────────────── Gmail ───────────────────────────
def _decode(value):
    return str(make_header(decode_header(value))) if value else ""


def file_key(cafe_id, data):
    import hashlib
    return f"{cafe_id}|{hashlib.sha256(data).hexdigest()}"


def load_parsed():
    """이미 읽은 파일 지문 목록. 처음엔 보관 중인 원본(originals/<식당>/)으로 채워서, 지금까지 읽은 것도 다시 안 읽게 함."""
    parsed = _load(config.PARSED_FILE, None)
    if parsed is None:
        parsed = {"done": {}, "failed": {}}
        for cafe in config.CAFETERIAS:
            for f in (config.ORIGINALS_DIR / cafe["id"]).glob("*.*"):
                parsed["done"][file_key(cafe["id"], f.read_bytes())] = {"week": f.stem, "file": f.name}
    parsed.setdefault("done", {}); parsed.setdefault("failed", {})
    return parsed


def processed_key(cafe_id, msg_id):
    return f"{cafe_id}|{msg_id}"


def load_state():
    """처리한 메일 목록. 식당이 둘(손보·본관)이던 시절의 식당 구분 없는 기록은 그 두 식당 기록으로 옮김."""
    state = _load(config.PROCESSED_FILE, {"ids": []})
    ids = []
    for i in state.get("ids", []):
        if "|" in i:
            ids.append(i)
        else:
            ids += [processed_key("sonbo", i), processed_key("center", i)]
    return {"ids": list(dict.fromkeys(ids))}


class Mailbox:
    """Gmail에 한 번 로그인해서 식당마다 검색합니다."""

    def __init__(self):
        user = os.environ.get("GMAIL_USER")
        pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
        if not user or not pw:
            raise Fatal("GMAIL_USER / GMAIL_APP_PASSWORD 환경변수가 없습니다. README의 '1. Gmail 앱 비밀번호'를 보세요.")
        self.conn = imaplib.IMAP4_SSL(config.IMAP_HOST)
        try:
            self.conn.login(user, pw)
        except imaplib.IMAP4.error as e:
            raise Fatal(f"Gmail 로그인 실패: {e}\n→ 일반 비밀번호가 아니라 '앱 비밀번호'를 넣었는지 확인하세요.")
        # 받은편지함 밖(라벨·보관함)에 있어도 찾도록 전체보관함에서 검색.
        # 한국어 Gmail은 폴더 이름이 '[Gmail]/전체보관함'이라, 이름 대신 \All 표시로 찾습니다.
        all_mail = None
        for line in self.conn.list()[1] or []:
            text = line.decode(errors="ignore") if isinstance(line, bytes) else str(line)
            if "\\All" in text:
                all_mail = text.rsplit(' "/" ', 1)[-1].strip()
                break
        if not all_mail or self.conn.select(all_mail, readonly=True)[0] != "OK":
            self.conn.select("INBOX", readonly=True)

    def close(self):
        try:
            self.conn.logout()
        except Exception:
            pass

    def fetch(self, query, processed_ids, reprocess=False, cafe_id=""):
        """검색 조건에 맞는 메일 중 이 식당에서 아직 처리하지 않은 것의 첨부들을 오래된 순서로 돌려줍니다."""
        # in:anywhere → 스팸함·휴지통에 걸린 식단 메일도 찾음 (전체보관함은 스팸·휴지통 제외)
        q = query if "in:anywhere" in query else f"in:anywhere {query}"
        self.conn.literal = q.encode("utf-8")  # 한글 검색어는 literal로 넘겨야 Gmail 검색이 받습니다
        status, data = self.conn.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
        if status != "OK":
            raise Fatal(f"메일 검색 실패 ({query}): {data}")
        all_uids = data[0].split()
        found = []
        for uid in all_uids[-config.MAX_MAILS_PER_RUN:]:
            status, msg_data = self.conn.uid("FETCH", uid, "(RFC822)")
            if status != "OK" or not msg_data or msg_data[0] is None:
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            msg_id = (msg.get("Message-ID") or f"uid-{uid.decode()}").strip()
            if processed_key(cafe_id, msg_id) in processed_ids and not reprocess:
                continue
            try:
                received = parsedate_to_datetime(msg.get("Date")).isoformat()
            except Exception:
                received = ""
            files = []
            for part in msg.walk():
                filename = _decode(part.get_filename())
                ext = os.path.splitext(filename.lower())[1]
                if part.get_content_type() == "application/pdf" and not ext:
                    ext, filename = ".pdf", "menu.pdf"
                payload = part.get_payload(decode=True)
                if ext in config.ATTACHMENT_TYPES and payload:
                    files.append((filename, payload))
            found.append({"id": msg_id, "subject": _decode(msg.get("Subject")), "received": received, "files": files})
        found.sort(key=lambda m: m["received"])  # 오래된 것부터 → 같은 주 정정본이면 최신이 덮어씀
        return found, len(all_uids)


# ─────────────────────────── PDF → JSON ───────────────────────────
def page_images(pdf_bytes):
    """작은 글씨를 정확히 읽도록 PDF 첫 페이지를 고해상도로 그려 위·아래 두 장으로 나눕니다.
    pdftoppm(poppler)이 없으면 빈 목록 → PDF만으로 읽습니다."""
    import shutil, subprocess, tempfile
    if not shutil.which("pdftoppm"):
        return []
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "m.pdf")
        open(src, "wb").write(pdf_bytes)
        subprocess.run(["pdftoppm", "-r", str(config.RENDER_DPI), "-png", "-f", "1", "-l", "1", src,
                        os.path.join(tmp, "p")], check=True, capture_output=True)
        png = next(f for f in sorted(os.listdir(tmp)) if f.endswith(".png"))
        try:
            from PIL import Image
        except ImportError:
            return [open(os.path.join(tmp, png), "rb").read()]
        im = Image.open(os.path.join(tmp, png)).convert("RGB")
        w, h = im.size
        overlap = h // 30  # 경계에 걸친 줄이 잘리지 않게 겹쳐 자름
        out = []
        for box in [(0, 0, w, h // 2 + overlap), (0, h // 2 - overlap, w, h)]:
            path = os.path.join(tmp, f"part{len(out)}.png")
            im.crop(box).save(path, optimize=True)
            out.append(open(path, "rb").read())
        return out


def sheet_matches(ws, sheets):
    """시트 이름이 바뀌어도('본관' → '1102') 찾도록, 이름이나 표 위쪽 1~3행 글자로 판단합니다."""
    if not sheets:
        return True
    top = " ".join(str(c.value) for row in ws.iter_rows(min_row=1, max_row=3) for c in row if c.value)
    return any(k in ws.title or k in top for k in sheets)


def xlsx_text(data, sheets=None):
    """엑셀 식단표를 셀 주소·서식·값 목록으로 바꿉니다 (숨긴 행·열과 빈 셀 제외, 시트마다).
    sheets 가 주어지면 그 이름의 시트만 읽습니다."""
    import io
    try:
        import openpyxl
    except ImportError:
        raise Fatal("엑셀을 읽는 openpyxl 이 설치되지 않았습니다 (pip install openpyxl).")
    from openpyxl.utils import get_column_letter
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    out = []
    for ws in wb.worksheets:
        if ws.sheet_state != "visible" or not sheet_matches(ws, sheets):
            continue
        hidden_rows = {r for r, d in ws.row_dimensions.items() if d.hidden}
        hidden_cols = {c for c, d in ws.column_dimensions.items() if d.hidden}
        lines = []
        for row in ws.iter_rows():
            for cell in row:
                v = cell.value
                if v is None or str(v).strip() == "" or cell.row in hidden_rows:
                    continue
                if get_column_letter(cell.column) in hidden_cols:
                    continue
                if isinstance(v, (dt.datetime, dt.date)):
                    v = v.strftime("%Y-%m-%d")
                tags = []
                if cell.font is not None and cell.font.bold:
                    tags.append("굵게")
                fill = cell.fill.fgColor.rgb if cell.fill is not None and cell.fill.fill_type == "solid" else None
                if isinstance(fill, str) and fill not in ("00000000", "FFFFFFFF"):
                    tags.append(f"배경:{fill[-6:]}")
                tag = f" [{','.join(tags)}]" if tags else ""
                text = str(v).replace("\r", "").replace("\n", " / ")
                lines.append(f"{cell.coordinate}{tag} {text}")
        if lines:
            merged = ", ".join(str(r) for r in ws.merged_cells.ranges)
            out.append(f"### 시트: {ws.title}\n병합 범위: {merged or '없음'}\n" + "\n".join(lines))
    if not out:
        raise NotInFile(f"이 엑셀에 {sheets} 시트가 없음 (있는 시트: {[w.title for w in wb.worksheets]})")
    return "\n\n".join(out)


_gemini_model = None      # 마지막으로 성공한 모델 (기록용)
_gemini_candidates = None


class QuotaExceeded(Exception):
    pass


class Transient(Exception):
    """구글 서버 일시 과부하(503 등). 영구 실패로 세지 말고 다음 실행에 다시 시도."""
    pass


def gemini_models(key):
    """쓸 수 있는 Gemini 모델 후보를 config 순서대로 돌려줍니다 (계정에 없는 모델은 빼고).
    목록에 하나도 없으면 가장 새 flash 모델. 모델 이름이 바뀌어도 봇이 멈추지 않게 매번 확인합니다."""
    global _gemini_candidates
    if _gemini_candidates:
        return _gemini_candidates
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                 headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            models = json.load(r).get("models", [])
    except urllib.error.HTTPError as e:
        raise gemini_error(e)
    names = [m["name"].split("/", 1)[-1] for m in models
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    def rank(n):  # 최신 버전 먼저, 같은 버전이면 pro → flash, 정식 → preview
        v = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return (-float(v.group(1)) if v else 0, 0 if "pro" in n else 1, 1 if "preview" in n else 0, n)
    auto = sorted([n for n in names if re.match(r"gemini-\d", n) and re.search(r"pro|flash", n)
                   and not re.search(r"lite|image|tts|audio|live|embed|exp|computer|thinking", n)], key=rank)
    cands = list(dict.fromkeys([n for n in config.GEMINI_MODELS if n in names] + auto))[:config.GEMINI_MAX_TRIES]
    if not cands:
        raise Fatal(f"쓸 수 있는 Gemini 모델을 찾지 못했습니다: {names[:10]}")
    print(f"  · 시도할 모델: {', '.join(cands)}")
    _gemini_candidates = cands
    return cands


def gemini_error(e):
    detail = e.read().decode(errors="ignore")[:300]
    if e.code == 429:
        return QuotaExceeded(detail)
    if e.code in (500, 503) or "UNAVAILABLE" in detail or "high demand" in detail:
        return Transient(f"Gemini 일시 과부하({e.code})")   # 잠깐 몰림 → 다음에 다시
    if e.code in (400, 401, 403) and re.search(r"API key|API_KEY|permission|PERMISSION", detail):
        return Fatal(f"Gemini API 키가 거절됐습니다 ({e.code}). 저장소 Secrets의 GEMINI_API_KEY를 확인하세요: {detail}")
    return RuntimeError(f"Gemini API 오류 {e.code}: {detail}")


def ask_ai(filename, data, hint="", sheets=None, dishes=None):
    """식단표 한 개를 Gemini(무료 사용량)로 읽어 JSON 문자열을 돌려줍니다. 유료 API는 쓰지 않습니다."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise Fatal("GEMINI_API_KEY 환경변수가 없습니다. 저장소 Settings → Secrets에 넣어 주세요.")
    def inline(mime, raw):
        return {"inline_data": {"mime_type": mime, "data": base64.b64encode(raw).decode()}}
    if filename.lower().endswith(".xlsx"):
        parts = [{"text": XLSX_NOTE + "\n\n" + xlsx_text(data, sheets)}]
    else:
        parts = [inline("application/pdf", data)]
        for i, img in enumerate(page_images(data)):
            parts.append({"text": f"확대 이미지 {i + 1} ({'위쪽' if i == 0 else '아래쪽'} 절반)"})
            parts.append(inline("image/png", img))
    ref = ""
    if dishes:
        ref = ("\n철자 참고: 이 식당에서 전에 나왔던 메뉴 이름입니다. 표의 글자가 이 중 하나와 거의 같아 보이면 이 철자로 쓰세요.\n"
               "단, 이번 주 표에 실제로 있는 메뉴만 옮기고, 이 목록에서 메뉴를 가져와 채우지는 마세요.\n"
               + ", ".join(dishes) + "\n")
    parts.append({"text": PROMPT + (f"\n이 식당 표의 특징:\n{hint}\n" if hint else "") + ref})
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                 "maxOutputTokens": config.GEMINI_MAX_TOKENS}}
    global _gemini_model
    res, last_quota = None, ""
    busy = False
    for model in gemini_models(key):
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(body).encode(),
            headers={"x-goog-api-key": key, "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                res = json.load(r)
            _gemini_model = model
            print(f"  · Gemini 모델: {model}")
            break
        except urllib.error.HTTPError as e:
            err = gemini_error(e)
            if isinstance(err, Transient):           # 일시 과부하 → 다른 모델도 시도
                busy = True
                print(f"  · {model} 일시 과부하({e.code}) → 다음 모델")
                continue
            if isinstance(err, QuotaExceeded) or e.code == 404:  # 무료 한도 없음·끝, 또는 사라진 모델 → 다음 모델
                last_quota = str(err)[:150]
                print(f"  · {model} 사용 불가({e.code}) → 다음 모델")
                continue
            raise err
    if res is None:
        if busy:
            raise Transient("모든 모델이 일시 과부하 상태입니다 (다음 실행 때 다시 시도)")
        raise Fatal(f"Gemini 무료 사용 한도를 모든 모델에서 넘었습니다. 유료로 넘어가지 않고 멈춥니다 (다음 실행 때 다시 시도): {last_quota}")
    cands = res.get("candidates") or []
    if not cands:
        raise ValueError(f"Gemini 응답이 비어 있습니다: {json.dumps(res.get('promptFeedback', {}), ensure_ascii=False)[:200]}")
    return "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []) if not p.get("thought"))


def extract_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("응답에 JSON이 없습니다")
    return json.loads(text[start:end + 1])


def _date(s):
    return dt.date.fromisoformat(str(s).strip()[:10])


def _kcal(v):
    if v in (None, ""):
        return None
    m = re.search(r"\d+", str(v).replace(",", ""))
    return int(m.group()) if m else None


def _lines(v):
    if isinstance(v, str):
        v = v.split("\n")
    out = []
    for x in v or []:
        t = re.sub(r"\s+", " ", str(x)).strip()
        t = re.sub(r"\s*,\s*", ",", t)  # 원산지 괄호 쉼표 띄어쓰기 통일: (돈육, 계육) → (돈육,계육)
        t = re.sub(r"^[*•·\-–]+\s*", "", t)  # 표의 글머리 기호(*, •, -)는 앱이 따로 그리므로 제거
        if t:
            out.append(t)
    return out


MEAL_ORDER = {"아침": 0, "점심": 1, "저녁": 2}


def _meal_name(m, label=""):
    for name in MEAL_ORDER:
        if name in (m or "") or name in (label or ""):
            return name
    return (m or label or "식사").strip()


def normalize(raw, source):
    """Claude가 돌려준 값을 앱이 믿고 쓸 수 있는 형태로 정리·검증합니다. 문제가 있으면 ValueError."""
    days = []
    for d in raw.get("days") or []:
        date = _date(d["date"])
        meals = []
        for m in d.get("meals") or []:
            corners = []
            for c in m.get("corners") or []:
                items = _lines(c.get("items"))
                main = " ".join(_lines([c.get("main") or ""]))
                if not main and items:          # 대표 칸이 따로 없던 코너
                    main, items = items[0], items[1:]
                if items and items[0] == main:  # 대표 메뉴를 반찬에 또 넣은 경우
                    items = items[1:]
                if main:
                    corners.append({"name": str(c.get("name") or "").strip(), "main": main,
                                    "items": items, "kcal": _kcal(c.get("kcal")),
                                    "time": str(c.get("time") or "").strip(),
                                    "note": str(c.get("note") or "").strip()})
            note = str(m.get("note") or "").strip()
            if corners or note:
                meals.append({"meal": _meal_name(m.get("meal"), m.get("label")),
                              "label": str(m.get("label") or "").strip(),
                              "time": str(m.get("time") or "").strip(), "note": note, "corners": corners})
        meals.sort(key=lambda m: MEAL_ORDER.get(m["meal"], 9))
        days.append({"date": date.isoformat(), "weekday": WEEKDAYS[date.weekday()],
                     "holiday": bool(d.get("holiday")) or not any(m["corners"] for m in meals),
                     "holiday_name": str(d.get("holiday_name") or "").strip(), "meals": meals})
    if not days:
        raise ValueError("요일 데이터가 비어 있습니다")
    days.sort(key=lambda d: d["date"])
    if all(d["holiday"] for d in days):
        raise ValueError("모든 날이 비어 있습니다 — 표를 읽지 못한 것 같습니다")

    first = _date(days[0]["date"])
    week_start = (first - dt.timedelta(days=first.weekday())).isoformat()  # 항상 그 주 월요일 기준
    shared = [{"meal": _meal_name(s.get("meal")), "name": str(s.get("name") or "").strip(),
               "time": str(s.get("time") or "").strip(), "lines": _lines(s.get("lines"))}
              for s in raw.get("shared") or [] if _lines(s.get("lines"))]
    return {"title": str(raw.get("title") or "주간식단표").strip(),
            "week_start": week_start, "week_end": days[-1]["date"],
            "days": days, "shared": shared, "source": source,
            "updated": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds")}


# ─────────────────────────── 읽은 결과 검증·교정 ───────────────────────────
# 무료 모델은 '계육→게육', '창편→창펀'처럼 생김새가 비슷한 글자를 가끔 틀립니다.
# 지금까지 확인된 메뉴 글자를 사전으로 써서, 비슷한 모음·받침 하나만 다른 경우만 고칩니다 (새 메뉴는 건드리지 않음).
_VOWEL_SIM = {frozenset(p) for p in [(5, 7), (4, 6), (0, 20), (8, 13), (1, 3), (4, 20), (0, 4)]}  # ㅔㅖ ㅓㅕ ㅏㅣ ㅗㅜ ㅐㅒ ㅓㅣ ㅏㅓ
_FINAL_SIM = {frozenset(p) for p in [(16, 17), (0, 21)]}  # ㅁㅂ, 없음ㅇ
_INITIAL_SIM = {frozenset(p) for p in [(12, 14), (0, 15), (3, 16), (7, 17)]}  # ㅈㅊ ㄱㅋ ㄷㅌ ㅂㅍ


def _jamo(ch):
    c = ord(ch) - 0xAC00
    return c // 588, (c % 588) // 28, c % 28


def _look_alike(a, b):
    """같은 길이 단어에서 한 글자의 모음 또는 받침 하나만, 생김새가 비슷하게 다르면 True."""
    if len(a) != len(b) or a == b:
        return False
    diff = [(x, y) for x, y in zip(a, b) if x != y]
    if len(diff) != 1:
        return False
    (i1, v1, f1), (i2, v2, f2) = _jamo(diff[0][0]), _jamo(diff[0][1])
    if i1 != i2:
        return v1 == v2 and f1 == f2 and frozenset((i1, i2)) in _INITIAL_SIM
    if v1 != v2 and f1 == f2:
        return frozenset((v1, v2)) in _VOWEL_SIM
    if f1 != f2 and v1 == v2:
        return frozenset((f1, f2)) in _FINAL_SIM
    return False


def known_words(exclude=None):
    """확인된 메뉴 단어: Claude로 읽었던(검증한) 주의 단어 + 서로 다른 2주 이상 나온 단어."""
    from collections import Counter
    trusted, seen = set(), Counter()
    for f in config.DATA_DIR.glob("*/weeks/*.json"):
        if exclude and f.resolve() == exclude:
            continue
        w = _load(f, None)
        if not w:
            continue
        words = set(re.findall(r"[가-힣]{2,}", json.dumps(w["days"], ensure_ascii=False)))
        words |= set(re.findall(r"[가-힣]{2,}", " ".join(c.get("name", "") for d in w["days"]
                                                      for m in d["meals"] for c in m["corners"])))
        if not str(w.get("reader", "")).startswith("gemini"):
            trusted |= words
        seen.update(words)
    return trusted | {k for k, n in seen.items() if n >= 2}


def fix_spelling(week, vocab):
    fixes = []
    def fix_text(t):
        def sub(m):
            word = m.group(0)
            if word in vocab:
                return word
            cands = [v for v in vocab if _look_alike(word, v)]
            if len(cands) == 1:  # 후보가 딱 하나일 때만
                fixes.append(f"{word}→{cands[0]}")
                return cands[0]
            return word
        return re.sub(r"[가-힣]{2,}", sub, t)
    for d in week["days"]:
        for m in d["meals"]:
            for c in m["corners"]:
                c["name"] = fix_text(c["name"])
                c["main"] = fix_text(c["main"])
                c["items"] = [fix_text(x) for x in c["items"]]
    return fixes


_TRIAL_EXCLUDE = set()   # 점검(--trial) 때 정답 주차를 참고 목록에서 빼서 공정하게 비교


def known_dishes(cafe, limit=600):
    """이 식당에서 확인된 메뉴 이름들 (Gemini에게 철자 참고용으로 줌). 최근 것 우선."""
    out = []
    for f in sorted((config.DATA_DIR / cafe["id"] / "weeks").glob("*.json"), reverse=True):
        if f.stem in _TRIAL_EXCLUDE:
            continue
        w = _load(f, None)
        if not w or str(w.get("reader", "")).startswith("gemini"):
            continue
        for d in w["days"]:
            for m in d["meals"]:
                for c in m["corners"]:
                    for t in [c["main"], *c["items"]]:
                        t = re.sub(r"\s*\(.*$", "", t).strip()  # 원산지 괄호 빼고 이름만
                        if len(t) >= 2:
                            out.append(t)
    return list(dict.fromkeys(out))[:limit]


def unify_corner_names(cafe, week):
    """'TO샐러드 (예약)'처럼 띄어쓰기만 다른 코너 이름은 이 식당에서 쓰던 이름으로 맞춥니다."""
    names = {}
    for f in sorted((config.DATA_DIR / cafe["id"] / "weeks").glob("*.json")):
        for d in (_load(f, {}) or {}).get("days", []):
            for m in d["meals"]:
                for c in m["corners"]:
                    names.setdefault(re.sub(r"\s+", "", c["name"]), c["name"])
    for d in week["days"]:
        for m in d["meals"]:
            for c in m["corners"]:
                c["name"] = names.get(re.sub(r"\s+", "", c["name"]), c["name"])


def xlsx_columns(data, sheets):
    """엑셀에서 날짜별(열별) 칸 글자와, 모든 날짜에 걸친 큰 안내 칸(캠페인 등)의 글자를 모읍니다."""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    cols, banners = {}, set()
    for ws in wb.worksheets:
        if ws.sheet_state != "visible" or not sheet_matches(ws, sheets):
            continue
        date_col = {}
        for row in ws.iter_rows(max_row=8):
            for c in row:
                if isinstance(c.value, (dt.datetime, dt.date)):
                    date_col[c.column] = c.value.strftime("%Y-%m-%d")
        if not date_col:
            continue
        merged = {}
        for r in ws.merged_cells.ranges:
            spans = [d for col, d in date_col.items() if r.min_col <= col <= r.max_col]
            v = ws.cell(r.min_row, r.min_col).value
            if v is None:
                continue
            if len(spans) >= max(3, len(date_col) - 1):
                banners.add(re.sub(r"\s+", "", str(v)))
            for d in spans:
                merged.setdefault(d, []).append(str(v))
        for col, d in date_col.items():
            texts = [str(c.value) for c in ws[openpyxl.utils.get_column_letter(col)] if c.value is not None]
            cols[d] = re.sub(r"\s+", "", " ".join(texts + merged.get(d, [])))
    return cols, banners


def check_against_xlsx(week, data, sheets):
    """엑셀은 글자가 정확하므로, 안내 문구가 실제로 그날 칸에 있는지 확인해 없는 건 뺍니다."""
    cols, banners = xlsx_columns(data, sheets)
    removed = []
    for d in week["days"]:
        col = cols.get(d["date"])
        if col is None:
            continue
        for m in d["meals"]:
            note = re.sub(r"\s+", "", m.get("note", ""))
            if note and (note in banners or not any(k in col for k in re.findall(r"[가-힣]{2,}", note)[:2])):
                removed.append(f"{d['date'][5:]} {m['note']}")
                m["note"] = ""
            for c in m["corners"]:
                cn = re.sub(r"\s+", "", c.get("note", ""))
                if cn and cn not in col:
                    removed.append(f"{d['date'][5:]} {c['name']} {c['note']}")
                    c["note"] = ""
        d["meals"] = [m for m in d["meals"] if m["corners"] or m.get("note")]
    return removed


def parse_file(cafe, filename, data, source):
    # 중앙회·신관 엑셀: AI 없이 코드로 읽음 (무료). 손보 PDF만 아래 AI 경로로.
    if filename.lower().endswith(".xlsx") and cafe.get("code_xlsx"):
        import xlsx_menu
        week = normalize(xlsx_menu.parse({**cafe, "sheet_keys": cafe.get("sheets")}, data), source)
        week["reader"] = "code"
        return week

    last_err = None
    for attempt in range(1 + config.PARSE_RETRIES):
        try:
            week = normalize(extract_json(ask_ai(filename, data, cafe.get("hint", ""), cafe.get("sheets"),
                                                   None if filename.lower().endswith(".xlsx") else known_dishes(cafe))), source)
            week["reader"] = _gemini_model or ""
            notes = []
            if filename.lower().endswith(".xlsx"):
                notes += [f"안내 제외: {x}" for x in check_against_xlsx(week, data, cafe.get("sheets"))]
            target = (config.DATA_DIR / cafe["id"] / "weeks" / f"{week['week_start']}.json").resolve()
            vocab = known_words(exclude=target)
            if week["week_start"] in _TRIAL_EXCLUDE:  # 점검 때는 정답 주차 단어를 사전에서 빼고 공정하게
                vocab -= set(re.findall(r"[가-힣]{2,}", json.dumps(_load(target, {}).get("days", []), ensure_ascii=False))) - \
                         set(re.findall(r"[가-힣]{2,}", json.dumps([_load(f, {}).get("days", []) for f in target.parent.glob("*.json") if f != target], ensure_ascii=False)))
            notes += [f"글자 교정: {x}" for x in fix_spelling(week, vocab)]
            unify_corner_names(cafe, week)
            if notes:
                report("notice", f"[{cafe['name']}] {week['week_start']}주 " + ", ".join(notes))
            return week
        except NotInFile:
            raise
        except Transient as e:
            if attempt < config.PARSE_RETRIES:
                wait = 12  # 구글 과부하 잠깐 기다렸다 한 번 다시 (안 되면 다음 실행에)
                print(f"  ⏳ 구글 일시 과부하, {wait}초 후 재시도 {attempt + 1}: {e}")
                time.sleep(wait)
                continue
            raise
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            last_err = e
            print(f"  ↻ 응답 형식 오류, 재시도 {attempt + 1}: {e}")
    raise RuntimeError(f"식단표 해석 실패: {last_err}")


# ─────────────────────────── 저장 ───────────────────────────
def _load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # 앱이 반쯤 쓰인 파일을 읽지 않도록 한 번에 교체


def cafe_dir(cafe):
    return config.DATA_DIR / cafe["id"]


def save_week(cafe, week, filename=None, data=None):
    _save(cafe_dir(cafe) / "weeks" / f"{week['week_start']}.json", week)
    if data:  # 읽은 결과와 언제든 대조할 수 있게 원본도 같은 이름으로 보관
        odir = config.ORIGINALS_DIR / cafe["id"]
        odir.mkdir(parents=True, exist_ok=True)
        ext = os.path.splitext(filename or "")[1].lower() or ".pdf"
        for old in odir.glob(f"{week['week_start']}.*"):
            old.unlink()
        (odir / f"{week['week_start']}{ext}").write_bytes(data)
    print(f"  ✓ [{cafe['name']}] {week['week_start']} ~ {week['week_end']} 저장")


def migrate_layout():
    """식당이 하나뿐이던 시절 구조(data/weeks, originals/*.pdf)를 손보밥 폴더로 옮깁니다. 여러 번 실행해도 안전."""
    first = config.CAFETERIAS[0]
    old_weeks = config.DATA_DIR / "weeks"
    if old_weeks.is_dir():
        new = cafe_dir(first) / "weeks"
        new.mkdir(parents=True, exist_ok=True)
        for f in old_weeks.glob("*.json"):
            f.replace(new / f.name)
        old_weeks.rmdir()
    (config.DATA_DIR / "index.json").unlink(missing_ok=True)
    odir = config.ORIGINALS_DIR / first["id"]
    for f in list(config.ORIGINALS_DIR.glob("*.pdf")):
        odir.mkdir(parents=True, exist_ok=True)
        f.replace(odir / f.name)


def rebuild_index():
    """식당별 weeks/ 폴더를 기준으로 목록·식당 목록·오프라인 사본을 다시 만듭니다 (파일과 목록이 어긋나지 않게)."""
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds")
    bundle, cafes = {}, []
    for cafe in enabled_cafes():   # 멈춘 식당은 앱 탭에서 숨김 (데이터는 디스크에 그대로 둠)
        d = cafe_dir(cafe)
        files = sorted((d / "weeks").glob("*.json"), reverse=True)
        for old in files[config.KEEP_WEEKS:]:
            old.unlink()
        weeks = []
        for f in files[:config.KEEP_WEEKS]:
            w = _load(f, None)
            if w:
                weeks.append({"start": w["week_start"], "end": w["week_end"], "file": f"weeks/{f.name}"})
                bundle[f"{cafe['id']}/weeks/{f.name}"] = w
        index = {"id": cafe["id"], "name": cafe["name"], "place": cafe["place"],
                 "latest": weeks[0]["start"] if weeks else None, "weeks": weeks, "updated": now}
        _save(d / "index.json", index)
        bundle[f"{cafe['id']}/index.json"] = index
        cafes.append({"id": cafe["id"], "name": cafe["name"], "place": cafe["place"],
                      "latest": index["latest"], "weeks": len(weeks)})
    listing = {"app": config.APP_NAME, "cafeterias": cafes, "updated": now}
    _save(config.CAFETERIAS_FILE, listing)
    bundle["cafeterias.json"] = listing

    # 같은 데이터를 스크립트 한 개로도 저장 → 인터넷이 없거나 앱 안(file://)에서 열어도 식단이 보이게
    tmp = config.BUNDLE_FILE.with_suffix(".tmp")
    tmp.write_text("window.NONGBAB_BUNDLE=" + json.dumps(bundle, ensure_ascii=False, separators=(",", ":")) + ";\n",
                   encoding="utf-8")
    tmp.replace(config.BUNDLE_FILE)


def write_status(result, message):
    """앱의 '마지막 확인' 표시와 새로고침 버튼이 실행 완료를 알아채는 데 쓰는 파일 (매 실행마다 갱신)."""
    _save(config.STATUS_FILE, {"checked_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
                               "result": result, "message": message})


# ─────────────────────────── 실행 ───────────────────────────
def enabled_cafes():
    return [c for c in config.CAFETERIAS if c.get("enabled", True)]


def pick_cafes(cafe_id):
    if not cafe_id:
        return enabled_cafes()   # 멈춘 식당(enabled=False)은 검색·처리 안 함
    cafes = [c for c in config.CAFETERIAS if c["id"] == cafe_id]
    if not cafes:
        raise Fatal(f"식당 id '{cafe_id}' 가 config.CAFETERIAS 에 없습니다: {[c['id'] for c in config.CAFETERIAS]}")
    return cafes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cafe", help="한 식당만 처리 (config.CAFETERIAS 의 id)")
    ap.add_argument("--file", help="메일 대신 로컬 식단표 파일(PDF·xlsx)로 테스트 (--cafe 필요)")
    ap.add_argument("--reprocess", action="store_true", help="처리한 메일도 다시 훑기 (이미 읽은 파일은 무료로 건너뜀)")
    ap.add_argument("--force", action="store_true", help="이미 읽은 파일도 다시 읽기 (무료 사용량 사용)")
    ap.add_argument("--trial", action="store_true", help="--file 과 함께: 앱 데이터는 그대로 두고 결과만 state/trial/ 에 저장")
    ap.add_argument("--dump", nargs="?", const=str(config.ORIGINALS_DIR / "mail"), metavar="DIR",
                    help="해석하지 않고 검색된 메일의 원본 첨부만 저장 (기본: originals/mail/<식당>/)")
    ap.add_argument("--subjects", metavar="QUERY",
                    help="진단용: X-GM-RAW 검색어로 최근 메일의 보낸사람·제목·첨부 이름만 출력")
    args = ap.parse_args()

    if args.subjects:
        box = Mailbox()
        try:
            box.conn.literal = args.subjects.encode("utf-8")
            st, dt_ = box.conn.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
            uids = (dt_[0].split() if st == "OK" and dt_ and dt_[0] else [])
            print(f"검색어: {args.subjects} → {len(uids)}통")
            for uid in uids[-25:]:
                s, md = box.conn.uid("FETCH", uid, "(RFC822)")
                if s != "OK" or not md or md[0] is None:
                    continue
                msg = email.message_from_bytes(md[0][1])
                fns = []
                for part in msg.walk():
                    fn = _decode(part.get_filename())
                    if fn:
                        fns.append(fn)
                try:
                    recv = parsedate_to_datetime(msg.get("Date")).strftime("%Y-%m-%d")
                except Exception:
                    recv = "?"
                print(f"  [{recv}] {_decode(msg.get('From'))} | 제목: {_decode(msg.get('Subject'))} | 첨부: {fns}")
        finally:
            box.close()
        return
    cafes = pick_cafes(args.cafe)
    migrate_layout()

    if args.file:
        if not args.cafe:
            raise Fatal("--file 은 --cafe 와 함께 써 주세요.")
        data = open(args.file, "rb").read()
        name = os.path.basename(args.file)
        if args.trial and re.fullmatch(r"\d{4}-\d{2}-\d{2}", os.path.splitext(name)[0]):
            _TRIAL_EXCLUDE.add(os.path.splitext(name)[0])
        week = parse_file(cafes[0], name, data, {"filename": name})
        if args.trial:
            _save(config.ROOT / "state" / "trial" / f"{cafes[0]['id']}-{week['week_start']}.json", week)
            report("notice", f"[{cafes[0]['name']}] {week['week_start']}주 시험 읽기 완료 (모델 {_gemini_model})")
            return
        save_week(cafes[0], week, name, data)
        rebuild_index()
        return

    box = Mailbox()
    try:
        if args.dump:
            total = []
            for cafe in cafes:
                out = os.path.join(os.path.abspath(args.dump), cafe["id"])
                os.makedirs(out, exist_ok=True)
                mails, matched = box.fetch(cafe["query"], set(), reprocess=True)
                n = 0
                for m in mails:
                    for filename, data in m["files"]:
                        n += 1
                        safe = re.sub(r"[^0-9A-Za-z가-힣._-]", "_", filename)
                        with open(os.path.join(out, f"{m['received'][:10]}_{n:02d}_{safe}"), "wb") as f:
                            f.write(data)
                total.append(f"{cafe['name']} {n}개(메일 {matched}통)")
            report("notice", "원본 첨부 저장: " + ", ".join(total))
            return

        state = load_state()
        parsed = load_parsed()
        failed, busy, saved, summary, api_calls = 0, 0, {}, [], 0
        for cafe in cafes:
            mails, matched = box.fetch(cafe["query"], set(state["ids"]), args.reprocess, cafe["id"])
            if not mails:
                summary.append(f"{cafe['name']}: 새 메일 없음 (검색된 {matched}통 모두 반영됨)")
                continue
            for m in mails:
                print(f"● [{cafe['name']}] {m['received'][:16]}  {m['subject']}")
                if not m["files"]:
                    print("  - 읽을 수 있는 첨부(PDF·xlsx) 없음, 건너뜀")
                for filename, data in m["files"]:
                    key = file_key(cafe["id"], data)
                    if key in parsed["done"] and not args.force:
                        print(f"  = 이미 읽은 파일 ({parsed['done'][key].get('week', '')}주), API 호출 안 함")
                        continue
                    if parsed["failed"].get(key, 0) >= config.MAX_FAILS_PER_FILE and not args.force:
                        print(f"  - {filename}: {config.MAX_FAILS_PER_FILE}번 실패한 파일이라 더 시도 안 함")
                        continue
                    try:
                        src = {"subject": m["subject"], "received": m["received"], "filename": filename}
                        if filename.lower().endswith(".xlsx"):
                            xlsx_text(data, cafe.get("sheets"))  # 이 식당 시트가 없으면 API 부르기 전에 걸러냄
                        api_calls += 1
                        week = parse_file(cafe, filename, data, src)
                        save_week(cafe, week, filename, data)
                        parsed["done"][key] = {"week": week["week_start"], "file": filename}
                        parsed["failed"].pop(key, None)
                        saved.setdefault(cafe["name"], []).append(week["week_start"])
                    except NotInFile as e:
                        print(f"  - {e} → 이번 주엔 {cafe['name']} 메뉴 없음")
                        parsed["done"][key] = {"week": "", "file": filename, "none": True}
                    except Transient as e:  # 구글 일시 과부하 → 실패로 세지 않고 다음 실행에 다시
                        busy += 1
                        print(f"  ⏳ {cafe['name']} / {filename}: {e} → 다음 실행에 다시 시도")
                        break
                    except Exception as e:  # 한 파일 실패가 다른 주차·식당 반영을 막지 않게
                        if isinstance(e, Fatal):
                            _save(config.PARSED_FILE, parsed)
                            raise
                        failed += 1
                        parsed["failed"][key] = parsed["failed"].get(key, 0) + 1
                        report("error", f"[{cafe['name']}] {m['subject']} / {filename} 해석 실패 "
                                        f"({parsed['failed'][key]}/{config.MAX_FAILS_PER_FILE}번째): {e}")
                        break
                else:
                    key = processed_key(cafe["id"], m["id"])
                    if key not in state["ids"]:
                        state["ids"].append(key)  # 성공한 메일만 '처리됨' → 실패한 건 다음 실행에 재시도
            summary.append(f"{cafe['name']}: 메일 {len(mails)}통 처리")
        state["ids"] = state["ids"][-500:]
        _save(config.PROCESSED_FILE, state)
        _save(config.PARSED_FILE, parsed)
    finally:
        box.close()

    rebuild_index()
    if saved:
        parts = []
        for name, starts in saved.items():
            latest = max(starts)[5:].replace("-", "/")
            parts.append(f"{name} {latest}주" + (f" 외 {len(starts) - 1}주" if len(starts) > 1 else ""))
        msg = ", ".join(parts) + " 반영"
    else:
        msg = "새 식단표 없음"
    if failed:
        msg += f" · {failed}건 읽기 실패"
    if busy:
        msg += f" · {busy}건 구글 과부하(다음에 다시)"
    write_status("error" if failed and not saved else "new" if saved else "none", msg)
    report("notice", " / ".join(summary) + f" · API 호출 {api_calls}번"
           + (f" · 일시 과부하 {busy}건" if busy else ""))
    if failed:
        sys.exit(1)  # Actions에서 빨간 표시로 실패를 알 수 있게


if __name__ == "__main__":
    try:
        main()
    except Fatal as e:
        report("error", str(e))
        write_status("error", "무료 사용 한도 초과 — 다음 실행 때 다시 읽어요" if "한도" in str(e)
                     else "확인 실패 — 설정을 확인해 주세요")
        sys.exit(1)
    except Exception as e:  # 예상 못 한 오류도 원인이 화면에 남게
        report("error", f"예상 못 한 오류: {type(e).__name__}: {e}")
        write_status("error", "확인 중 오류가 났어요")
        raise
