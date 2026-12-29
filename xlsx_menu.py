"""중앙회(본관)·신관 주간메뉴표 엑셀을 AI 없이 코드로 읽어 농밥 JSON으로 바꾼다.

엑셀은 칸 위치가 규칙적이라 openpyxl 만으로 읽을 수 있다(손보 PDF와 달리 무료).
두 식당은 배치가 달라서 cafe["layout"]으로 구분한다:
  center  : 한 날짜 열에 메뉴가 한 줄에 하나씩 (여러 행)
  singwan : 한 날짜 칸(병합)에 하루치 메뉴가 줄바꿈으로 전부
공통 구조: 3행=날짜, A열=끼니(세로 병합), B열=코너(세로 병합), 그 아래가 메뉴.
"""
import datetime as dt
import io
import re

WEEKDAYS = "월화수목금토일"


def _grid(ws):
    """병합 셀을 채운 읽기 함수 val(row,col)을 돌려준다 (병합 영역은 왼쪽 위 값으로)."""
    top = {}
    for rng in ws.merged_cells.ranges:
        v = ws.cell(rng.min_row, rng.min_col).value
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                top[(r, c)] = v

    def val(r, c):
        if (r, c) in top:
            return top[(r, c)]
        return ws.cell(r, c).value
    return val, top


def _pick_sheet(wb, keys):
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        head = " ".join(str(c.value) for row in ws.iter_rows(max_row=3) for c in row if c.value)
        if any(k in ws.title or k in head for k in keys):
            return ws
    raise ValueError(f"시트를 찾지 못함 (찾는 이름: {keys}, 있는 시트: {[w.title for w in wb.worksheets]})")


def _date_cols(ws):
    for row in ws.iter_rows(max_row=8):
        cols = {}
        for c in row:
            if isinstance(c.value, (dt.datetime, dt.date)):
                cols[c.column] = c.value.date() if isinstance(c.value, dt.datetime) else c.value
        if len(cols) >= 3:
            return dict(sorted(cols.items()))
    raise ValueError("날짜 행을 찾지 못함")


def _col_merges(ws, col):
    """해당 열의 세로 병합 블록 목록 [(min_row, max_row, label)] (라벨=줄바꿈 제거)."""
    out = []
    for rng in ws.merged_cells.ranges:
        if rng.min_col <= col <= rng.max_col and rng.max_row > rng.min_row:
            v = ws.cell(rng.min_row, rng.min_col).value
            if v is not None and str(v).strip():
                out.append((rng.min_row, rng.max_row, re.sub(r"\s+", "", str(v))))
    out.sort()
    return out


CAMPAIGN = ("천원", "동참해", "아침밥 먹기", "운영 시간", "원산지", "식당 운영", "계란후라이와 함께")
# 메뉴가 아니라 그 코너/날의 안내인 것들 (메뉴에서 빼고 note로)
NOTE_MARK = ("행사", "행 사", "오찬", "운영위원회", "협의회", "기획부", "양곡부", "자율배식",
             "중식day", "균형미먹는날", "금요행복밥상", "제3차", "제 3차", "농협rpc")
COMBINE_NOTE = "금요행복밥상"   # 이 안내가 붙은 날의 점심은 한 코너로 합침


def _is_campaign(s):
    return any(k in s for k in CAMPAIGN)


def _is_note(s):
    t = s.replace(" ", "").lower()
    return any(k.replace(" ", "").lower() in t for k in NOTE_MARK)


def _clean(s):
    s = re.sub(r"\s+", " ", str(s)).strip()
    s = s.strip("*").strip()              # 둘러싼 별표(*애플소보로토스토*) 제거
    s = re.sub(r"\s*,\s*", ",", s)        # 원산지 괄호 쉼표 띄어쓰기 통일
    return s


def _split_cell(v):
    """한 칸 값을 메뉴 줄 목록으로. 줄바꿈으로만 나눈다('쌀밥/숭늉'의 /는 메뉴 이름의 일부)."""
    if v is None:
        return []
    out = []
    for p in str(v).split("\n"):
        p = _clean(p)
        if p and not re.fullmatch(r"[\d.*\-]+", p):   # 숫자·기호만 있는 칸(빈 칸 번호 등) 제외
            out.append(p)
    return out


def parse(cafe, data):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    ws = _pick_sheet(wb, cafe["sheet_keys"])
    val, _ = _grid(ws)
    dates = _date_cols(ws)
    cols = list(dates.keys())

    meals_rows = _col_merges(ws, 1)        # A열: 끼니 세로 병합
    corner_rows = _col_merges(ws, 2)       # B열: 코너 세로 병합
    times = cafe.get("corner_times", {})
    name_map = cafe.get("corner_names", {})

    def meal_of(row):
        for r0, r1, lab in meals_rows:
            if r0 <= row <= r1:
                if "아" in lab:
                    return "아침"
                if "점" in lab:
                    return "점심"
                if "저" in lab:
                    return "저녁"
        return None

    # 코너 블록: 점심 구역 안의 B 병합. 아침은 B 병합이 A와 합쳐져 별도 코너가 없음 → 코너명 ""
    days = {dates[c].isoformat(): {"date": dates[c].isoformat(), "weekday": WEEKDAYS[dates[c].weekday()],
                                    "holiday": False, "holiday_name": "", "meals": {}} for c in cols}

    def fmt_note(parts, is_event):
        parts = [p for p in parts if not re.fullmatch(r"[<\[]?\s*행\s*사\s*[>\]]?", p)]  # 바탕 '행사' 토큰 제거
        if not parts:
            return ""
        return ("행사: " if is_event else "") + " ".join(parts)

    def add_corner(meal, rawname, r0, r1):
        name = name_map.get(rawname, rawname) if meal != "아침" else ""
        for c in cols:
            iso = dates[c].isoformat()
            lines, note_parts = [], []
            for r in range(r0, r1 + 1):
                for part in _split_cell(val(r, c)):
                    if _is_campaign(part):
                        continue
                    if _is_note(part):
                        if part not in note_parts:    # 병합 반복 제거
                            note_parts.append(part)
                        continue
                    if part not in lines:
                        lines.append(part)
            is_event = any(re.search(r"행\s*사", p) for p in note_parts)
            note = fmt_note(note_parts, is_event)
            if not lines and not note:
                continue
            md = days[iso]["meals"].setdefault(meal, {"meal": meal, "label": "", "time": cafe.get("meal_times", {}).get(meal, ""), "note": "", "corners": []})
            if lines:
                md["corners"].append({"name": name, "main": lines[0], "items": lines[1:], "kcal": None,
                                      "time": times.get(name, ""), "note": note,
                                      "_combine": COMBINE_NOTE in note.replace(" ", "")})
            elif note:
                md["note"] = (md["note"] + " " + note).strip()

    # 아침: A와 B가 함께 병합된 구역(코너 없음)
    for r0, r1, lab in meals_rows:
        if "아" in lab:
            add_corner("아침", "", r0, r1)
    # 점심: B 코너별
    lunch = next(((r0, r1) for r0, r1, lab in meals_rows if "점" in lab), None)
    if lunch:
        for r0, r1, rawname in corner_rows:
            if lunch[0] <= r0 <= lunch[1]:
                add_corner("점심", rawname, r0, r1)

    def collapse_lunch(md):
        """금요행복밥상처럼 그날 점심이 한 상으로 나오는 날: 샐러드바만 빼고 한 코너로 합침."""
        if not any(c.get("_combine") for c in md["corners"]):
            return
        salad = [c for c in md["corners"] if "샐러드" in c["name"]]
        main_cs = [c for c in md["corners"] if "샐러드" not in c["name"]]
        if not main_cs:
            return
        lines = []
        for c in main_cs:
            for x in [c["main"], *c["items"]]:
                if x not in lines:
                    lines.append(x)
        combined = {"name": "금요행복밥상", "main": lines[0], "items": lines[1:], "kcal": None,
                    "time": "", "note": ""}
        md["corners"] = [combined] + salad

    out_days = []
    for iso in sorted(days):
        d = days[iso]
        meals = []
        for mname in ("아침", "점심", "저녁"):
            if mname in d["meals"]:
                md = d["meals"][mname]
                if mname == "점심":
                    collapse_lunch(md)
                for c in md["corners"]:
                    c.pop("_combine", None)
                if md["corners"] or md["note"]:
                    meals.append(md)
        d["meals"] = meals
        d["holiday"] = not any(m["corners"] for m in meals)
        out_days.append(d)
    if not out_days or all(d["holiday"] for d in out_days):
        raise ValueError("메뉴를 읽지 못함")
    first = dt.date.fromisoformat(out_days[0]["date"])
    return {"title": cafe.get("title", cafe["name"]),
            "week_start": (first - dt.timedelta(days=first.weekday())).isoformat(),
            "week_end": out_days[-1]["date"], "days": out_days, "shared": [], "reader": "code"}
