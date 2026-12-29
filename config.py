"""농밥 설정 파일 — 로직(nongbab_bot.py)과 분리된 값만 둡니다.

비밀번호·API 키는 여기 적지 말고 환경변수(GitHub Secrets)로 넣으세요.
  GMAIL_USER          식단표 메일을 받는 Gmail 주소
  GMAIL_APP_PASSWORD  Google 계정 > 보안 > 앱 비밀번호 (16자리, 일반 비밀번호 X)
  GEMINI_API_KEY      식단표(PDF·엑셀)를 읽어 JSON으로 바꿀 때 사용 (aistudio.google.com 무료 키)
"""
from pathlib import Path

# ── 식당 목록 ─────────────────────────────────────────────
# 식당을 늘리려면 여기에 한 줄(블록)만 추가하면 됩니다. 앱 상단 탭은 이 순서대로 나옵니다.
#   id     저장 폴더 이름 (영문, 바꾸지 마세요)
#   name   앱 탭에 보이는 이름
#   place  앱 아래쪽에 작게 보이는 식당 설명
#   query  Gmail 검색어 (Gmail 검색창에 그대로 넣어 결과가 맞는지 확인해 보세요)
#   sheets 엑셀일 때 읽을 시트: 시트 이름 또는 표 위쪽(1~3행)에 이 글자가 있는 시트 (None이면 전부)
#          맞는 시트가 없으면 '이번 주엔 이 식당 메뉴 없음'으로 보고 넘어감 (비용·오류 없음)
#   hint   이 식당 표만의 특징 (읽을 때 참고)
# 중앙회 본관·신관 메뉴는 "[본관 구내식당] … 주간메뉴표" 메일 한 통(엑셀 하나, 시트 두 개)에 같이 옵니다.
# 보내는 사람(진하윤→김예은 등)이 바뀌어도 찾도록 발신자 대신 제목으로 검색합니다.
CENTRAL_QUERY = 'subject:("본관 구내식당" "주간메뉴표") has:attachment filename:xlsx newer_than:60d'

CAFETERIAS = [
    {
        "id": "sonbo",
        "name": "손보밥",
        "place": "NH농협손해보험 · KT&G 서대문타워 왕구네식당",
        "query": 'subject:("주간식단표" "왕구네식당") has:attachment newer_than:60d',
        "sheets": None,      # 엑셀일 때 읽을 시트 이름 목록 (None = 전부)
        "hint": """\
- 표 왼쪽 두 번째 칸(코너 이름)이 비어 있는 코너는 name을 반드시 빈 문자열 ""로 두세요. 예: 점심 맨 위 코너는 이름 칸이 비어 있습니다.
  'CORNER1'은 그 칸에 실제로 'CORNER1'이라고 적힌 코너(아침 첫 코너, 점심 'CORNER1 인터')에만 씁니다.
- 원산지 괄호 안 쉼표 뒤에는 띄어쓰기를 넣지 마세요. 예: (돈육,계육:국산)""",
    },
    {
        # 엑셀이라 AI 없이 코드(xlsx_menu.py)로 읽음 → 무료. 시트 이름이 '1102'처럼 바뀌어도 제목으로 찾음.
        "id": "center",
        "name": "중앙회밥",
        "place": "농협중앙회 본관 구내식당",
        "enabled": False,    # 잠시 멈춤 (메일 제목 확인되면 True 로)
        "query": CENTRAL_QUERY,
        "sheets": ["본관"],
        "code_xlsx": True,
        "title": "주간메뉴표(본관)",
        "meal_times": {"아침": "07:30~08:40"},
        "corner_names": {"두레A": "A코너", "두레B": "B코너", "신토불이": "신토불이", "샐러드바": "샐러드바"},
        "corner_times": {"A코너": "11:30~13:00", "B코너": "11:50~소진 시까지"},
        "hint": "",
    },
    {
        "id": "singwan",
        "name": "신관밥",
        "place": "농협은행 신관 구내식당",
        "enabled": False,    # 잠시 멈춤 (메일 제목 확인되면 True 로)
        "query": CENTRAL_QUERY,
        "sheets": ["신관"],
        "code_xlsx": True,
        "title": "주간메뉴표(신관)",
        "meal_times": {"아침": "07:30~08:40", "점심": "11:30~13:00"},
        "corner_names": {"A코너": "A코너", "B코너": "B코너", "샐러드바": "샐러드바"},
        "corner_times": {},
        "hint": "",
    },
]
ATTACHMENT_TYPES = (".pdf", ".xlsx")  # 읽을 수 있는 첨부 형식
IMAP_HOST = "imap.gmail.com"
MAX_MAILS_PER_RUN = 10          # 식당마다 한 번 실행에 확인할 최근 메일 수

# ── 식단표 해석 ────────────────────────────────────────────
# 무료 사용량만 씁니다. 키를 만든 Google 프로젝트에 결제를 연결하지 마세요 (연결하면 유료로 넘어갈 수 있음).
# 한도를 넘으면(429) 유료로 넘어가지 않고 멈춘 뒤 다음 실행 때 다시 시도합니다.
# 모델은 자동으로 고릅니다: 계정에서 쓸 수 있는 모델 중 최신 pro → 최신 flash 순으로 시도하고,
# 무료 한도가 없거나(429) 사라진 모델(404)이면 다음 것으로 넘어갑니다. 특정 모델을 먼저 쓰고 싶을 때만 아래에 적으세요.
GEMINI_MODELS = []
GEMINI_MAX_TRIES = 6            # 한 번 읽을 때 시도할 모델 수
GEMINI_MAX_TOKENS = 32000
PARSE_RETRIES = 1               # 응답 형식이 틀렸을 때만 1번 더 (호출마다 돈이 드므로 최소로)
MAX_FAILS_PER_FILE = 2          # 같은 파일이 이만큼 실패하면 다음부터는 다시 시도하지 않음 (매주 돈만 나가는 것 방지)
RENDER_DPI = 200                # PDF 작은 글씨 확인용으로 함께 보내는 확대 이미지 해상도

# ── 저장 위치 (GitHub Pages가 docs/ 를 그대로 서비스) ─────────────
ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "docs"
DATA_DIR = WEB_DIR / "data"                   # 식당별로 data/<id>/index.json, data/<id>/weeks/<월요일>.json
CAFETERIAS_FILE = DATA_DIR / "cafeterias.json"  # 앱이 탭을 그릴 때 읽는 식당 목록
STATUS_FILE = DATA_DIR / "status.json"        # 마지막 실행 시각·결과 (앱의 새로고침 버튼이 사용)
BUNDLE_FILE = DATA_DIR / "bundle.js"          # 위 데이터를 한 파일로 묶은 오프라인·앱 내장용 사본
ORIGINALS_DIR = ROOT / "originals"           # 원본 식단표 (originals/<id>/<월요일>.pdf|xlsx, 대조용)
PARSED_FILE = ROOT / "state" / "parsed.json"   # 이미 읽은 파일 지문(SHA-256) → 같은 파일은 절대 다시 API로 읽지 않음
PROCESSED_FILE = ROOT / "state" / "processed.json"  # 이미 처리한 메일 ("식당id|Message-ID", 한 메일이 여러 식당에 쓰일 수 있어 식당별)
KEEP_WEEKS = 12                 # 앱에서 넘겨볼 수 있는 과거 주차 수

# ── 표시 이름 ────────────────────────────────────────────
APP_NAME = "농밥"
