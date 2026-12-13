"""MaxSeat Alert reports: LTFRB regulatory reports, cooperative reports and the system admin's global reports.

One function builds a report (build_report); the web page preview, the PDF and the CSV all use
what it returns, so the three always match. The data comes in already limited to what the
account may see (a cooperative only gets its own vehicles), so nothing here checks roles except
which report types are offered.

A built report is a plain dict:
    title, description, period, scope, filters (list of "Name: value"), generated,
    cards  [{label, value, sub}],
    chart  {title, labels, values} or None,
    columns [{key, label, align "L"/"R"/"C", w (relative width)}],
    rows   [{key: text}],
    notes  [text]
"""
import csv
import datetime
import io
import os
import re
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "static", "fonts")
LOGO = os.path.join(HERE, "static", "logo.png")

HOT_C = 27.0                 # cabin temperature that counts as a high-temperature alert
GREEN = (47, 111, 90)        # #2F6F5A, the site's green
INK = (20, 33, 27)           # #14211B
MUTED = (94, 111, 103)       # #5E6F67
LINE = (220, 232, 225)       # #DCE8E1
MINT = (238, 245, 241)       # #EEF5F1
LIME = (198, 242, 78)        # #C6F24E

ACTIONS = {"ticket": "Ticket", "apprehend": "Apprehension", "warning": "Warning"}
CIT_STATUS = {"PENDING": "Pending", "RESOLVED": "Resolved"}
PR_TYPES = {"overload": "Passenger overloading", "thermal": "High temperature", "other": "Other"}
PR_STATUS = {"open": "New", "reviewed": "Under review", "resolved": "Resolved"}
SENSOR = {"online": "Online", "offline": "Offline", "never": "Not connected"}

# ── which reports exist, who gets them, and which filters each one uses ─────────────────────
REPORTS = {
    "summary":   {"title": "Overview", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("plate", "company"),
                  "description": "Key numbers for the period: citations, fines, passenger reports and incidents, day by day."},
    "citations": {"title": "Citations and fines", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("plate", "company", "cit_status", "action"),
                  "description": "Every citation issued, with the officer, action taken, fine and whether it is paid or settled."},
    "overload":  {"title": "Overloading incidents", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("plate", "company"),
                  "description": "Times a vehicle carried more passengers than its limit, from citations and passenger reports."},
    "thermal":   {"title": "High temperature incidents", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("plate", "company"),
                  "description": f"Times the cabin reached {HOT_C:g}°C or more, from citations and passenger reports."},
    "passenger": {"title": "Passenger reports", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("plate", "company", "pr_status", "pr_type"),
                  "description": "What passengers reported in the MaxSeat app, and how far each report got."},
    "fleet":     {"title": "Fleet status right now", "roles": ("ltfrb", "cooperative", "admin"), "dates": False,
                  "filters": ("plate", "company", "show"),
                  "description": "Every vehicle as of now: passengers, cabin temperature, sensor box and location."},
    "repeat":    {"title": "Repeat offenders", "roles": ("ltfrb", "cooperative", "admin"), "dates": True,
                  "filters": ("company", "min_incidents"),
                  "description": "Vehicles with several citations or passenger reports in the period, worst first."},
    "operators": {"title": "Operator compliance", "roles": ("ltfrb", "admin"), "dates": True,
                  "filters": (),
                  "description": "Each operator's vehicles, incidents, fines and share of vehicles with a clean record."},
    "enforcers": {"title": "Enforcer activity", "roles": ("ltfrb", "admin"), "dates": True,
                  "filters": (),
                  "description": "What each field enforcer did: citations, tickets, apprehensions, warnings and fines."},
    "drivers":   {"title": "Driver records", "roles": ("cooperative",), "dates": True,
                  "filters": ("plate",),
                  "description": "Each driver's vehicle, citations, passenger reports and fines in the period."},
}

FILTER_CHOICES = {
    "cit_status": {"label": "Citation status", "options": {"": "Any status", "PENDING": "Pending", "RESOLVED": "Resolved"}},
    "action":     {"label": "Action taken", "options": {"": "Any action", "ticket": "Ticket", "apprehend": "Apprehension", "warning": "Warning"}},
    "pr_status":  {"label": "Report status", "options": {"": "Any status", "open": "New", "reviewed": "Under review", "resolved": "Resolved"}},
    "pr_type":    {"label": "Report type", "options": {"": "Any type", "overload": "Passenger overloading", "thermal": "High temperature", "other": "Other"}},
    "show":       {"label": "Show", "options": {"": "All vehicles", "over": "Over the limit now", "hot": "High temperature now", "offline": "Sensor offline"}},
    "min_incidents": {"label": "At least", "options": {"2": "2 incidents", "3": "3 incidents", "5": "5 incidents"}},
}


def reports_for(role: str) -> dict:
    return {k: v for k, v in REPORTS.items() if role in v["roles"]}


# ── small helpers ───────────────────────────────────────────────────────────────────────────
def _date(value):
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _dt(value):
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def fmt_date(d) -> str:
    return f"{d:%b} {d.day}, {d.year}" if d else ""


def fmt_when(value) -> str:
    """'2026-12-13T15:04:00' -> 'Dec 13, 2026 3:04 PM'; a plain date stays a date."""
    t = _dt(value)
    if t and len(str(value)) > 10:
        return f"{fmt_date(t.date())} {t.strftime('%I:%M %p').lstrip('0')}"
    return fmt_date(_date(value))


def money(x) -> str:
    return f"₱{x:,.2f}"


def fine_amount(text) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", str(text or "")) or 0)
    except ValueError:
        return 0.0


def _num(x, default=0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _up(s) -> str:
    return str(s or "").strip().upper()


def cit_when(c):
    return c.get("at") or c.get("date") or ""


def cit_violations(c) -> list:
    v = c.get("violations")
    return [str(x).upper() for x in v] if isinstance(v, list) else []


def _pct(a, b) -> str:
    return f"{round(a * 100 / b)}%" if b else "–"


def _plural(n, word, many=None):
    return f"{n} {word if n == 1 else (many or word + 's')}"


# ── period and filters ──────────────────────────────────────────────────────────────────────
def parse_period(params: dict, today: datetime.date):
    """(start, end) from the page's dates or quick choice. Default: the last 30 days."""
    quick = params.get("range") or ""
    if quick == "today":
        return today, today
    if quick == "7d":
        return today - datetime.timedelta(days=6), today
    if quick == "30d":
        return today - datetime.timedelta(days=29), today
    if quick == "this_month":
        return today.replace(day=1), today
    if quick == "last_month":
        end = today.replace(day=1) - datetime.timedelta(days=1)
        return end.replace(day=1), end
    if quick == "this_year":
        return today.replace(month=1, day=1), today
    if quick == "all":
        return datetime.date(2000, 1, 1), today
    start, end = _date(params.get("from")), _date(params.get("to"))
    if quick == "custom" and (start or end):
        start = start or (end - datetime.timedelta(days=29))
        end = end or today
        if start > end:
            start, end = end, start
        return start, end
    return today - datetime.timedelta(days=29), today


def _in(d, start, end) -> bool:
    return d is not None and start <= d <= end


def _buckets(start, end):
    """Chart buckets for the period: days (up to a month), weeks (up to ~6 months) or months."""
    days = (end - start).days + 1
    keys = []
    if days <= 31:
        d = start
        while d <= end:
            keys.append((d.isoformat(), f"{d:%b} {d.day}"))
            d += datetime.timedelta(days=1)
        return "day", keys
    if days <= 190:
        d = start - datetime.timedelta(days=start.weekday())
        while d <= end:
            keys.append((d.isoformat(), f"{d:%b} {d.day}"))
            d += datetime.timedelta(days=7)
        return "week", keys
    d = start.replace(day=1)
    while d <= end:
        keys.append((d.isoformat(), f"{d:%b} {d:%y}"))
        d = (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return "month", keys


def _bucket_of(d, unit):
    if unit == "day":
        return d.isoformat()
    if unit == "week":
        return (d - datetime.timedelta(days=d.weekday())).isoformat()
    return d.replace(day=1).isoformat()


def _trend(dates, start, end, title):
    unit, keys = _buckets(start, end)
    counts = defaultdict(int)
    for d in dates:
        counts[_bucket_of(d, unit)] += 1
    per = {"day": "per day", "week": "per week", "month": "per month"}[unit]
    return {"title": f"{title} {per}", "labels": [lbl for _, lbl in keys], "values": [counts[k] for k, _ in keys]}


# ── the report builder ──────────────────────────────────────────────────────────────────────
def build_report(kind: str, scope: dict, params: dict) -> dict:
    """kind: a key of REPORTS. scope: {role, org, puvs, citations, complaints, users, now}.
    params: the page's choices (range, from, to, plate, company, cit_status, ...)."""
    role = scope["role"]
    allowed = reports_for(role)
    if kind not in allowed:
        kind = "summary"
    spec = allowed[kind]
    now = scope["now"]
    today = now.date()
    start, end = parse_period(params, today)
    if params.get("range") == "all":                     # start at the first record, not in 2000
        first = [d for d in ([_date(cit_when(c)) for c in scope["citations"]] +
                             [_date(r.get("timestamp")) for r in scope["complaints"]]) if d and d <= today]
        start = min(first) if first else today - datetime.timedelta(days=29)

    plate = _up(params.get("plate"))
    company = str(params.get("company") or "").strip() if role in ("ltfrb", "admin") else ""
    puvs = scope["puvs"]
    if plate and "plate" in spec["filters"]:
        puvs = [p for p in puvs if _up(p.get("plate")) == plate]
    if company and "company" in spec["filters"]:
        puvs = [p for p in puvs if (p.get("company") or "") == company]
    plates = {_up(p.get("plate")) for p in scope["puvs"]}

    def keep_plate(rec):
        pl = _up(rec.get("plate"))
        if plate and "plate" in spec["filters"] and pl != plate:
            return False
        if company and "company" in spec["filters"] and (rec.get("company") or "") != company:
            return False
        return True

    cits = [c for c in scope["citations"] if keep_plate(c)]
    reps = [c for c in scope["complaints"] if keep_plate(c)]
    if spec["dates"]:
        cits = [c for c in cits if _in(_date(cit_when(c)), start, end)]
        reps = [c for c in reps if _in(_date(c.get("timestamp")), start, end)]

    out = {
        "key": kind, "title": spec["title"], "description": spec["description"],
        "period": (f"{fmt_date(start)} to {fmt_date(end)}" if start != end else fmt_date(start)) if spec["dates"]
                  else f"As of {fmt_when(now.isoformat(timespec='seconds'))}",
        "scope": scope.get("org") or "",
        "generated": fmt_when(now.isoformat(timespec="seconds")),
        "filters": [], "cards": [], "chart": None, "columns": [], "rows": [], "notes": [],
    }
    if spec["dates"] and params.get("range") == "all":
        out["period"] = f"All records ({fmt_date(start)} to {fmt_date(end)})"
    if plate and "plate" in spec["filters"]:
        out["filters"].append(f"Vehicle: {plate}")
    if company and "company" in spec["filters"]:
        out["filters"].append(f"Operator: {company}")
    for f in spec["filters"]:
        if f in FILTER_CHOICES and params.get(f) and f != "min_incidents":
            label = FILTER_CHOICES[f]["options"].get(params[f])
            if label:
                out["filters"].append(f"{FILTER_CHOICES[f]['label']}: {label}")

    builder = globals()["_r_" + kind]
    builder(out, puvs, cits, reps, scope, params, start, end)
    return out


# ── each report ─────────────────────────────────────────────────────────────────────────────
def _incidents(cits, reps, flag, pr_type):
    """Overloading or high-temperature incidents from citations and passenger reports."""
    rows = []
    for c in cits:
        if flag in cit_violations(c):
            rows.append({"when": cit_when(c), "source": f"Citation {c.get('serial', '')}", "plate": c.get("plate", ""),
                         "company": c.get("company", ""), "pax": c.get("passengers"), "cap": c.get("capacity"),
                         "temp": c.get("temp"), "status": CIT_STATUS.get(c.get("status"), c.get("status") or ""),
                         "kind": "citation"})
    for r in reps:
        if r.get("complaint") == pr_type:
            rows.append({"when": r.get("timestamp", ""), "source": f"Passenger report {r.get('serial', '')}",
                         "plate": r.get("plate", ""), "company": r.get("company", ""), "pax": r.get("passengers"),
                         "cap": r.get("capacity"), "temp": r.get("temp"),
                         "status": PR_STATUS.get(r.get("status", "open"), r.get("status") or ""), "kind": "report"})
    rows.sort(key=lambda x: str(x["when"]), reverse=True)
    return rows


def _r_summary(out, puvs, cits, reps, scope, params, start, end):
    fines = sum(fine_amount(c.get("fine")) for c in cits)
    over = _incidents(cits, reps, "OVERLOAD", "overload")
    hot = _incidents(cits, reps, "THERMAL", "thermal")
    over_now = sum(1 for p in puvs if _num(p.get("passengers")) > _num(p.get("capacity")) > 0)
    pending = sum(1 for c in cits if c.get("status") == "PENDING")
    out["cards"] = [
        {"label": "Citations", "value": str(len(cits)), "sub": f"{pending} pending"},
        {"label": "Fines", "value": money(fines), "sub": "total issued"},
        {"label": "Passenger reports", "value": str(len(reps)), "sub": f"{sum(1 for r in reps if r.get('status', 'open') == 'open')} still new"},
        {"label": "Overloading", "value": str(len(over)), "sub": f"{over_now} over the limit now"},
        {"label": "High temperature", "value": str(len(hot)), "sub": f"{HOT_C:g}°C or more"},
    ]
    dates = [_date(cit_when(c)) for c in cits] + [_date(r.get("timestamp")) for r in reps]
    out["chart"] = _trend([d for d in dates if d], start, end, "Citations and passenger reports")
    unit, keys = _buckets(start, end)
    agg = {k: {"c": 0, "f": 0.0, "r": 0, "o": 0, "h": 0} for k, _ in keys}
    for c in cits:
        k = _bucket_of(_date(cit_when(c)), unit)
        if k in agg:
            agg[k]["c"] += 1
            agg[k]["f"] += fine_amount(c.get("fine"))
    for r in reps:
        k = _bucket_of(_date(r.get("timestamp")), unit)
        if k in agg:
            agg[k]["r"] += 1
    for x in over:
        k = _bucket_of(_date(x["when"]), unit)
        if k in agg:
            agg[k]["o"] += 1
    for x in hot:
        k = _bucket_of(_date(x["when"]), unit)
        if k in agg:
            agg[k]["h"] += 1
    label = {"day": "Day", "week": "Week of", "month": "Month"}[unit]
    out["columns"] = [{"key": "when", "label": label, "align": "L", "w": 2},
                      {"key": "c", "label": "Citations", "align": "R", "w": 1.3},
                      {"key": "f", "label": "Fines", "align": "R", "w": 1.6},
                      {"key": "r", "label": "Passenger reports", "align": "R", "w": 1.6},
                      {"key": "o", "label": "Overloading", "align": "R", "w": 1.4},
                      {"key": "h", "label": "High temp.", "align": "R", "w": 1.3}]
    for k, lbl in reversed(keys):
        a = agg[k]
        if not any((a["c"], a["r"], a["o"], a["h"])):
            continue
        d = _date(k)
        name = fmt_date(d) if unit != "month" else f"{d:%B %Y}"
        out["rows"].append({"when": name, "c": str(a["c"]), "f": money(a["f"]), "r": str(a["r"]),
                            "o": str(a["o"]), "h": str(a["h"])})
    if not out["rows"]:
        out["notes"].append("No citations or passenger reports in this period.")


def _r_citations(out, puvs, cits, reps, scope, params, start, end):
    st, act = params.get("cit_status") or "", params.get("action") or ""
    if st:
        cits = [c for c in cits if c.get("status") == st]
    if act:
        cits = [c for c in cits if (c.get("action") or ("ticket" if fine_amount(c.get("fine")) else "warning")) == act]
    cits = sorted(cits, key=lambda c: str(cit_when(c)), reverse=True)
    fines = sum(fine_amount(c.get("fine")) for c in cits)
    pend = [c for c in cits if c.get("status") == "PENDING"]
    users = scope.get("users") or {}
    out["cards"] = [
        {"label": "Citations", "value": str(len(cits)), "sub": _plural(len({_up(c.get('plate')) for c in cits}), "vehicle")},
        {"label": "Total fines", "value": money(fines), "sub": "issued in the period"},
        {"label": "Pending", "value": str(len(pend)), "sub": money(sum(fine_amount(c.get('fine')) for c in pend)) + " unpaid"},
        {"label": "Resolved", "value": str(len(cits) - len(pend)), "sub": _pct(len(cits) - len(pend), len(cits)) + " of citations"},
    ]
    out["chart"] = _trend([d for d in (_date(cit_when(c)) for c in cits) if d], start, end, "Citations")
    out["columns"] = [{"key": "when", "label": "Date", "align": "L", "w": 1.9},
                      {"key": "serial", "label": "Citation no.", "align": "L", "w": 1.5},
                      {"key": "plate", "label": "Vehicle", "align": "L", "w": 2.2},
                      {"key": "officer", "label": "Officer", "align": "L", "w": 1.7},
                      {"key": "action", "label": "Action", "align": "L", "w": 1.3},
                      {"key": "viol", "label": "Violation", "align": "L", "w": 1.6},
                      {"key": "fine", "label": "Fine", "align": "R", "w": 1.3},
                      {"key": "status", "label": "Status", "align": "L", "w": 1.1}]
    for c in cits:
        off = c.get("officer", "")
        name = (users.get(off) or {}).get("full_name") or off
        viol = ", ".join({"OVERLOAD": "Overloading", "THERMAL": "High temp."}.get(v, v.title()) for v in cit_violations(c))
        out["rows"].append({"when": fmt_when(cit_when(c)), "serial": c.get("serial", ""),
                            "plate": f"{c.get('plate', '')} · {c.get('company', '')}".strip(" ·"),
                            "officer": name, "action": ACTIONS.get(c.get("action") or "", (c.get("action") or "").title() or "–"),
                            "viol": viol or "–", "fine": c.get("fine") or money(0),
                            "status": CIT_STATUS.get(c.get("status"), c.get("status") or "")})
    if not cits:
        out["notes"].append("No citations match these choices.")


def _incident_report(out, puvs, cits, reps, start, end, flag, pr_type, what):
    rows = _incidents(cits, reps, flag, pr_type)
    vehicles = {_up(x["plate"]) for x in rows}
    n_c = sum(1 for x in rows if x["kind"] == "citation")
    if flag == "OVERLOAD":
        worst = max((int(_num(x["pax"]) - _num(x["cap"])) for x in rows if x["pax"] is not None and x["cap"]), default=0)
        now_n = sum(1 for p in puvs if _num(p.get("passengers")) > _num(p.get("capacity")) > 0)
        extra = [{"label": "Worst case", "value": f"+{worst}" if worst > 0 else "–", "sub": "passengers over the limit"},
                 {"label": "Over the limit now", "value": str(now_n), "sub": "vehicles at this moment"}]
    else:
        worst = max((_num(x["temp"]) for x in rows if x["temp"] is not None), default=0)
        now_n = sum(1 for p in puvs if _num(p.get("temp")) >= HOT_C)
        extra = [{"label": "Hottest", "value": f"{worst:.1f}°C" if worst else "–", "sub": "cabin temperature"},
                 {"label": "Hot right now", "value": str(now_n), "sub": "vehicles at this moment"}]
    out["cards"] = [{"label": "Incidents", "value": str(len(rows)), "sub": f"{n_c} citations · {len(rows) - n_c} passenger reports"},
                    {"label": "Vehicles involved", "value": str(len(vehicles)), "sub": "different plates"}] + extra
    out["chart"] = _trend([d for d in (_date(x["when"]) for x in rows) if d], start, end, what)
    if flag == "OVERLOAD":
        out["columns"] = [{"key": "when", "label": "When", "align": "L", "w": 2},
                          {"key": "source", "label": "Source", "align": "L", "w": 2.4},
                          {"key": "plate", "label": "Vehicle", "align": "L", "w": 2.4},
                          {"key": "load", "label": "Passengers", "align": "R", "w": 1.3},
                          {"key": "over", "label": "Over by", "align": "R", "w": 1.1},
                          {"key": "status", "label": "Status", "align": "L", "w": 1.3}]
    else:
        out["columns"] = [{"key": "when", "label": "When", "align": "L", "w": 2},
                          {"key": "source", "label": "Source", "align": "L", "w": 2.4},
                          {"key": "plate", "label": "Vehicle", "align": "L", "w": 2.4},
                          {"key": "temp", "label": "Cabin temp.", "align": "R", "w": 1.3},
                          {"key": "load", "label": "Passengers", "align": "R", "w": 1.3},
                          {"key": "status", "label": "Status", "align": "L", "w": 1.3}]
    for x in rows:
        load = f"{int(_num(x['pax']))}/{int(_num(x['cap']))}" if x["pax"] is not None and x["cap"] else "–"
        over = int(_num(x["pax"]) - _num(x["cap"])) if x["pax"] is not None and x["cap"] else 0
        out["rows"].append({"when": fmt_when(x["when"]), "source": x["source"],
                            "plate": f"{x['plate']} · {x['company']}".strip(" ·"), "load": load,
                            "over": f"+{over}" if over > 0 else "–",
                            "temp": f"{_num(x['temp']):.1f}°C" if x["temp"] is not None else "–",
                            "status": x["status"]})
    if not rows:
        out["notes"].append(f"No {what.lower()} in this period.")
    out["notes"].append("Citations count when the officer marked the violation; passenger reports count when "
                        "a passenger chose this type in the MaxSeat app.")


def _r_overload(out, puvs, cits, reps, scope, params, start, end):
    _incident_report(out, puvs, cits, reps, start, end, "OVERLOAD", "overload", "Overloading incidents")


def _r_thermal(out, puvs, cits, reps, scope, params, start, end):
    _incident_report(out, puvs, cits, reps, start, end, "THERMAL", "thermal", "High temperature incidents")


def _r_passenger(out, puvs, cits, reps, scope, params, start, end):
    st, ty = params.get("pr_status") or "", params.get("pr_type") or ""
    if st:
        reps = [r for r in reps if r.get("status", "open") == st]
    if ty:
        reps = [r for r in reps if r.get("complaint") == ty]
    reps = sorted(reps, key=lambda r: str(r.get("timestamp", "")), reverse=True)
    n = len(reps)
    by = lambda s: sum(1 for r in reps if r.get("status", "open") == s)
    out["cards"] = [{"label": "Reports", "value": str(n), "sub": _plural(len({_up(r.get('plate')) for r in reps}), "vehicle")},
                    {"label": "New", "value": str(by("open")), "sub": "not looked at yet"},
                    {"label": "Under review", "value": str(by("reviewed")), "sub": "being checked"},
                    {"label": "Resolved", "value": str(by("resolved")), "sub": _pct(by("resolved"), n) + " of reports"}]
    out["chart"] = {"title": "Reports by type", "labels": list(PR_TYPES.values()),
                    "values": [sum(1 for r in reps if r.get("complaint") == k) for k in PR_TYPES]}
    out["columns"] = [{"key": "when", "label": "When", "align": "L", "w": 1.9},
                      {"key": "serial", "label": "Report no.", "align": "L", "w": 1.4},
                      {"key": "plate", "label": "Vehicle", "align": "L", "w": 2.1},
                      {"key": "type", "label": "Type", "align": "L", "w": 1.8},
                      {"key": "load", "label": "Passengers", "align": "R", "w": 1.1},
                      {"key": "details", "label": "Details", "align": "L", "w": 3},
                      {"key": "status", "label": "Status", "align": "L", "w": 1.3}]
    for r in reps:
        load = f"{r.get('passengers')}/{r.get('capacity')}" if r.get("passengers") is not None and r.get("capacity") else "–"
        out["rows"].append({"when": fmt_when(r.get("timestamp")), "serial": r.get("serial", ""),
                            "plate": f"{r.get('plate', '')} · {r.get('company', '')}".strip(" ·"),
                            "type": PR_TYPES.get(r.get("complaint"), (r.get("complaint") or "Other").title()),
                            "load": load, "details": (r.get("description") or "–")[:240],
                            "status": PR_STATUS.get(r.get("status", "open"), r.get("status") or "")})
    if not reps:
        out["notes"].append("No passenger reports match these choices.")


def _r_fleet(out, puvs, cits, reps, scope, params, start, end):
    show = params.get("show") or ""
    rows = []
    for p in puvs:
        pax, cap, temp = _num(p.get("passengers")), _num(p.get("capacity")), _num(p.get("temp"))
        st = (p.get("sensor") or {}).get("state", "never")
        if show == "over" and not (pax > cap > 0):
            continue
        if show == "hot" and temp < HOT_C:
            continue
        if show == "offline" and st == "online":
            continue
        rows.append((p, pax, cap, temp, st))
    rows.sort(key=lambda x: (-(x[1] / x[2]) if x[2] else 0, _up(x[0].get("plate"))))
    loads = [x[1] / x[2] * 100 for x in rows if x[2]]
    out["cards"] = [{"label": "Vehicles", "value": str(len(rows)), "sub": f"{sum(1 for x in rows if x[4] == 'online')} sensor boxes online"},
                    {"label": "Over the limit", "value": str(sum(1 for x in rows if x[1] > x[2] > 0)), "sub": "right now"},
                    {"label": "High temperature", "value": str(sum(1 for x in rows if x[3] >= HOT_C)), "sub": f"{HOT_C:g}°C or more"},
                    {"label": "Average load", "value": f"{round(sum(loads) / len(loads))}%" if loads else "–", "sub": "of the passenger limit"}]
    top = rows[:14]
    out["chart"] = {"title": "How full each vehicle is (% of its limit)", "labels": [x[0].get("plate", "") for x in top],
                    "values": [round(x[1] / x[2] * 100) if x[2] else 0 for x in top]}
    out["columns"] = [{"key": "plate", "label": "Vehicle", "align": "L", "w": 2.3},
                      {"key": "driver", "label": "Driver", "align": "L", "w": 1.7},
                      {"key": "load", "label": "Passengers", "align": "R", "w": 1.2},
                      {"key": "pct", "label": "Load", "align": "R", "w": 0.9},
                      {"key": "temp", "label": "Cabin temp.", "align": "R", "w": 1.1},
                      {"key": "sensor", "label": "Sensor box", "align": "L", "w": 1.3},
                      {"key": "loc", "label": "Location", "align": "L", "w": 2.2},
                      {"key": "upd", "label": "Last update", "align": "L", "w": 1.3}]
    for p, pax, cap, temp, st in rows:
        out["rows"].append({"plate": f"{p.get('plate', '')} · {p.get('company', '')}".strip(" ·"),
                            "driver": p.get("driver") or "–", "load": f"{int(pax)}/{int(cap)}",
                            "pct": f"{round(pax / cap * 100)}%" if cap else "–",
                            "temp": f"{temp:.1f}°C" if temp else "–", "sensor": SENSOR.get(st, st),
                            "loc": p.get("loc_name") or "–", "upd": str(p.get("last_update") or "–")})
    if not rows:
        out["notes"].append("No vehicles match these choices.")


def _per_plate(cits, reps):
    agg = defaultdict(lambda: {"c": 0, "r": 0, "f": 0.0, "last": "", "company": "", "plate": ""})
    for c in cits:
        a = agg[_up(c.get("plate"))]
        a["c"] += 1
        a["f"] += fine_amount(c.get("fine"))
        a["last"] = max(a["last"], str(cit_when(c)))
        a["company"] = a["company"] or c.get("company", "")
        a["plate"] = c.get("plate", "")
    for r in reps:
        a = agg[_up(r.get("plate"))]
        a["r"] += 1
        a["last"] = max(a["last"], str(r.get("timestamp", "")))
        a["company"] = a["company"] or r.get("company", "")
        a["plate"] = a["plate"] or r.get("plate", "")
    return agg


def _r_repeat(out, puvs, cits, reps, scope, params, start, end):
    try:
        need = max(2, int(params.get("min_incidents") or 2))
    except ValueError:
        need = 2
    drivers = {_up(p.get("plate")): p.get("driver") or "" for p in scope["puvs"]}
    agg = _per_plate(cits, reps)
    rows = sorted(((k, a) for k, a in agg.items() if a["c"] + a["r"] >= need),
                  key=lambda kv: (-(kv[1]["c"] + kv[1]["r"]), -kv[1]["f"], kv[0]))
    out["filters"].append(f"At least {need} incidents")
    out["cards"] = [{"label": "Repeat offenders", "value": str(len(rows)), "sub": f"vehicles with {need}+ incidents"},
                    {"label": "Their incidents", "value": str(sum(a["c"] + a["r"] for _, a in rows)), "sub": "citations and passenger reports"},
                    {"label": "Their fines", "value": money(sum(a["f"] for _, a in rows)), "sub": "issued in the period"}]
    top = rows[:12]
    out["chart"] = {"title": "Incidents per vehicle", "labels": [a["plate"] for _, a in top],
                    "values": [a["c"] + a["r"] for _, a in top]}
    out["columns"] = [{"key": "plate", "label": "Vehicle", "align": "L", "w": 2.4},
                      {"key": "driver", "label": "Driver now", "align": "L", "w": 1.8},
                      {"key": "c", "label": "Citations", "align": "R", "w": 1.1},
                      {"key": "r", "label": "Passenger reports", "align": "R", "w": 1.5},
                      {"key": "t", "label": "Total", "align": "R", "w": 0.9},
                      {"key": "f", "label": "Fines", "align": "R", "w": 1.4},
                      {"key": "last", "label": "Last incident", "align": "L", "w": 1.9}]
    for k, a in rows:
        out["rows"].append({"plate": f"{a['plate']} · {a['company']}".strip(" ·"), "driver": drivers.get(k) or "–",
                            "c": str(a["c"]), "r": str(a["r"]), "t": str(a["c"] + a["r"]), "f": money(a["f"]),
                            "last": fmt_when(a["last"])})
    if not rows:
        out["notes"].append(f"No vehicle had {need} or more incidents in this period. Good news.")


def _r_operators(out, puvs, cits, reps, scope, params, start, end):
    ops = defaultdict(lambda: {"v": 0, "over": 0, "c": 0, "r": 0, "f": 0.0, "bad": set()})
    for p in puvs:
        o = ops[p.get("company") or "Unknown"]
        o["v"] += 1
        if _num(p.get("passengers")) > _num(p.get("capacity")) > 0:
            o["over"] += 1
    for c in cits:
        o = ops[c.get("company") or "Unknown"]
        o["c"] += 1
        o["f"] += fine_amount(c.get("fine"))
        o["bad"].add(_up(c.get("plate")))
    for r in reps:
        o = ops[r.get("company") or "Unknown"]
        o["r"] += 1
        o["bad"].add(_up(r.get("plate")))
    rows = sorted(ops.items(), key=lambda kv: (-(kv[1]["c"] + kv[1]["r"]), kv[0].lower()))
    total_v = sum(o["v"] for _, o in rows)
    clean_v = sum(max(0, o["v"] - len(o["bad"])) for _, o in rows)
    out["cards"] = [{"label": "Operators", "value": str(len(rows)), "sub": _plural(total_v, "vehicle")},
                    {"label": "Clean record", "value": _pct(clean_v, total_v), "sub": "of vehicles had no incident"},
                    {"label": "Incidents", "value": str(sum(o["c"] + o["r"] for _, o in rows)), "sub": "citations and passenger reports"},
                    {"label": "Fines", "value": money(sum(o["f"] for _, o in rows)), "sub": "issued in the period"}]
    top = rows[:12]
    out["chart"] = {"title": "Incidents per operator", "labels": [k for k, _ in top], "values": [o["c"] + o["r"] for _, o in top]}
    out["columns"] = [{"key": "op", "label": "Operator", "align": "L", "w": 3},
                      {"key": "v", "label": "Vehicles", "align": "R", "w": 1},
                      {"key": "c", "label": "Citations", "align": "R", "w": 1.1},
                      {"key": "r", "label": "Passenger reports", "align": "R", "w": 1.5},
                      {"key": "f", "label": "Fines", "align": "R", "w": 1.4},
                      {"key": "over", "label": "Over limit now", "align": "R", "w": 1.3},
                      {"key": "clean", "label": "Clean record", "align": "R", "w": 1.2}]
    for k, o in rows:
        clean = max(0, o["v"] - len(o["bad"]))
        out["rows"].append({"op": k, "v": str(o["v"]), "c": str(o["c"]), "r": str(o["r"]), "f": money(o["f"]),
                            "over": str(o["over"]), "clean": _pct(clean, o["v"]) if o["v"] else "–"})
    out["notes"].append("Clean record: share of an operator's vehicles with no citation or passenger report in the period.")


def _r_enforcers(out, puvs, cits, reps, scope, params, start, end):
    users = scope.get("users") or {}
    agg = defaultdict(lambda: {"n": 0, "ticket": 0, "apprehend": 0, "warning": 0, "f": 0.0, "pend": 0, "last": ""})
    for c in cits:
        a = agg[c.get("officer") or "Unknown"]
        a["n"] += 1
        act = c.get("action") or ("ticket" if fine_amount(c.get("fine")) else "warning")
        if act in ("ticket", "apprehend", "warning"):
            a[act] += 1
        a["f"] += fine_amount(c.get("fine"))
        a["pend"] += c.get("status") == "PENDING"
        a["last"] = max(a["last"], str(cit_when(c)))
    for uname, u in users.items():           # enforcers with nothing logged still show up
        if u.get("role") == "enforcer":
            agg[uname]
    rows = sorted(agg.items(), key=lambda kv: (-kv[1]["n"], kv[0]))
    name = lambda k: (users.get(k) or {}).get("full_name") or k
    active = sum(1 for _, a in rows if a["n"])
    out["cards"] = [{"label": "Active enforcers", "value": str(active), "sub": f"of {len(rows)} listed"},
                    {"label": "Citations", "value": str(sum(a["n"] for _, a in rows)), "sub": "logged in the period"},
                    {"label": "Fines issued", "value": money(sum(a["f"] for _, a in rows)), "sub": "tickets and apprehensions"}]
    top = [kv for kv in rows if kv[1]["n"]][:12]
    out["chart"] = {"title": "Citations per enforcer", "labels": [name(k) for k, _ in top], "values": [a["n"] for _, a in top]}
    out["columns"] = [{"key": "who", "label": "Enforcer", "align": "L", "w": 2.6},
                      {"key": "n", "label": "Citations", "align": "R", "w": 1.1},
                      {"key": "t", "label": "Tickets", "align": "R", "w": 1},
                      {"key": "a", "label": "Apprehensions", "align": "R", "w": 1.4},
                      {"key": "w", "label": "Warnings", "align": "R", "w": 1.1},
                      {"key": "f", "label": "Fines", "align": "R", "w": 1.4},
                      {"key": "p", "label": "Pending", "align": "R", "w": 1},
                      {"key": "last", "label": "Last activity", "align": "L", "w": 1.9}]
    for k, a in rows:
        out["rows"].append({"who": name(k) + (f" ({k})" if name(k) != k else ""), "n": str(a["n"]), "t": str(a["ticket"]),
                            "a": str(a["apprehend"]), "w": str(a["warning"]), "f": money(a["f"]), "p": str(a["pend"]),
                            "last": fmt_when(a["last"]) or "–"})
    if not rows:
        out["notes"].append("No enforcer accounts or citations yet.")


def _r_drivers(out, puvs, cits, reps, scope, params, start, end):
    by_plate = {_up(p.get("plate")): p for p in puvs}
    agg = defaultdict(lambda: {"plates": set(), "c": 0, "r": 0, "f": 0.0, "last": ""})
    for p in puvs:                                 # every driver of these vehicles, even with a clean record
        if p.get("driver"):
            agg[p["driver"]]["plates"].add(p.get("plate", ""))
    for c in cits:
        p = by_plate.get(_up(c.get("plate")))
        d = (p or {}).get("driver") or "No driver on record"
        a = agg[d]
        a["plates"].add(c.get("plate", ""))
        a["c"] += 1
        a["f"] += fine_amount(c.get("fine"))
        a["last"] = max(a["last"], str(cit_when(c)))
    for r in reps:
        d = r.get("driver") or (by_plate.get(_up(r.get("plate"))) or {}).get("driver") or "No driver on record"
        a = agg[d]
        a["plates"].add(r.get("plate", ""))
        a["r"] += 1
        a["last"] = max(a["last"], str(r.get("timestamp", "")))
    rows = sorted(agg.items(), key=lambda kv: (-(kv[1]["c"] + kv[1]["r"]), kv[0].lower()))
    clean = sum(1 for _, a in rows if not (a["c"] or a["r"]))
    out["cards"] = [{"label": "Drivers", "value": str(len(rows)), "sub": f"{clean} with a clean record"},
                    {"label": "Citations", "value": str(sum(a["c"] for _, a in rows)), "sub": "against your drivers"},
                    {"label": "Passenger reports", "value": str(sum(a["r"] for _, a in rows)), "sub": "about their trips"},
                    {"label": "Fines", "value": money(sum(a["f"] for _, a in rows)), "sub": "issued in the period"}]
    top = [kv for kv in rows if kv[1]["c"] or kv[1]["r"]][:12]
    out["chart"] = {"title": "Incidents per driver", "labels": [k for k, _ in top], "values": [a["c"] + a["r"] for _, a in top]}
    out["columns"] = [{"key": "who", "label": "Driver", "align": "L", "w": 2.4},
                      {"key": "veh", "label": "Vehicle", "align": "L", "w": 1.8},
                      {"key": "c", "label": "Citations", "align": "R", "w": 1.1},
                      {"key": "r", "label": "Passenger reports", "align": "R", "w": 1.5},
                      {"key": "f", "label": "Fines", "align": "R", "w": 1.4},
                      {"key": "last", "label": "Last incident", "align": "L", "w": 1.9}]
    for k, a in rows:
        out["rows"].append({"who": k, "veh": ", ".join(sorted(x for x in a["plates"] if x)) or "–", "c": str(a["c"]),
                            "r": str(a["r"]), "f": money(a["f"]), "last": fmt_when(a["last"]) or "Clean record"})
    out["notes"].append("Citations are matched to the driver currently assigned to the vehicle.")


# ── CSV ─────────────────────────────────────────────────────────────────────────────────────
def render_csv(rep: dict) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"MaxSeat Alert · {rep['title']}"])
    w.writerow([rep["period"]] + ([rep["scope"]] if rep["scope"] else []))
    if rep["filters"]:
        w.writerow(["Filters: " + "; ".join(rep["filters"])])
    w.writerow([f"Generated {rep['generated']}"])
    w.writerow([])
    w.writerow([c["label"] for c in rep["columns"]])
    for r in rep["rows"]:
        w.writerow([r.get(c["key"], "") for c in rep["columns"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")     # BOM so Excel shows ₱ and ° correctly


# ── PDF ─────────────────────────────────────────────────────────────────────────────────────
def render_pdf(rep: dict) -> bytes:
    from fpdf import FPDF                                  # loaded only when someone downloads a PDF
    from fpdf.fonts import FontFace

    landscape = len(rep["columns"]) >= 7
    pdf = FPDF(orientation="L" if landscape else "P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.set_margins(14, 14, 14)
    pdf.add_font("DejaVu", "", os.path.join(FONT_DIR, "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"))
    pdf.set_title(f"MaxSeat Alert - {rep['title']}")
    pdf.set_author("MaxSeat Alert")
    title, generated = rep["title"], rep["generated"]

    def footer():
        pdf.set_y(-11)
        pdf.set_font("DejaVu", "", 7.5)
        pdf.set_text_color(*MUTED)
        pdf.cell(0, 5, f"MaxSeat Alert · {title} · generated {generated}", align="L")
        pdf.set_x(pdf.l_margin)
        pdf.cell(0, 5, f"Page {pdf.page_no()} of {{nb}}", align="R")
    pdf.footer = footer
    pdf.alias_nb_pages()
    pdf.add_page()
    W = pdf.w - pdf.l_margin - pdf.r_margin

    # header band
    y0 = pdf.get_y()
    if os.path.exists(LOGO):
        try:
            pdf.image(LOGO, x=pdf.l_margin, y=y0, h=14)
        except Exception:
            pass
    pdf.set_xy(pdf.l_margin + 40, y0)
    pdf.set_font("DejaVu", "B", 16)
    pdf.set_text_color(*INK)
    pdf.cell(W - 40, 8, rep["title"], new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(pdf.l_margin + 40)
    pdf.set_font("DejaVu", "", 9.5)
    pdf.set_text_color(*MUTED)
    line2 = rep["period"] + (f"  ·  {rep['scope']}" if rep["scope"] else "")
    pdf.cell(W - 40, 5.5, line2, new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(max(pdf.get_y(), y0 + 15) + 2)
    pdf.set_draw_color(*GREEN)
    pdf.set_line_width(0.6)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + W, pdf.get_y())
    pdf.ln(3)
    pdf.set_font("DejaVu", "", 9)
    pdf.set_text_color(*MUTED)
    pdf.multi_cell(W, 4.6, rep["description"], new_x="LMARGIN", new_y="NEXT")
    if rep["filters"]:
        pdf.set_text_color(*INK)
        pdf.multi_cell(W, 4.6, "Filters: " + "  ·  ".join(rep["filters"]), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # summary cards
    cards = rep["cards"]
    if cards:
        gap = 3
        cw = (W - gap * (len(cards) - 1)) / len(cards)
        y = pdf.get_y()
        for i, c in enumerate(cards):
            x = pdf.l_margin + i * (cw + gap)
            pdf.set_fill_color(*MINT)
            pdf.set_draw_color(*LINE)
            pdf.set_line_width(0.2)
            pdf.rect(x, y, cw, 21, style="DF", round_corners=True, corner_radius=2)
            pdf.set_fill_color(*GREEN)
            pdf.rect(x, y + 3, 1.2, 15, style="F")
            pdf.set_xy(x + 4, y + 2.6)
            pdf.set_text_color(*MUTED)
            fs = 7
            pdf.set_font("DejaVu", "B", fs)
            while fs > 5.2 and pdf.get_string_width(c["label"].upper()) > cw - 6:   # long labels shrink to fit
                fs -= 0.4
                pdf.set_font("DejaVu", "B", fs)
            pdf.cell(cw - 6, 4, c["label"].upper())
            pdf.set_xy(x + 4, y + 7)
            size = 14 if len(c["value"]) <= 9 else (11 if len(c["value"]) <= 13 else 9)
            pdf.set_font("DejaVu", "B", size)
            pdf.set_text_color(*INK)
            pdf.cell(cw - 6, 7, c["value"])
            pdf.set_xy(x + 4, y + 14.6)
            pdf.set_font("DejaVu", "", 7)
            pdf.set_text_color(*MUTED)
            sub = c.get("sub") or ""
            while sub and pdf.get_string_width(sub) > cw - 6:
                sub = sub[:-2] + "…"
            pdf.cell(cw - 6, 4, sub)
        pdf.set_y(y + 25)

    # bar chart
    ch = rep.get("chart")
    if ch and ch.get("values") and any(ch["values"]):
        h = 46
        if pdf.get_y() + h + 12 > pdf.h - pdf.b_margin:
            pdf.add_page()
        pdf.set_font("DejaVu", "B", 9.5)
        pdf.set_text_color(*INK)
        pdf.cell(W, 6, ch["title"], new_x="LMARGIN", new_y="NEXT")
        top = pdf.get_y() + 2
        base = top + h - 10
        vals, labels = ch["values"], ch["labels"]
        vmax = max(vals) or 1
        n = len(vals)
        slot = W / n
        bw = max(1.2, min(slot * 0.62, 14))
        pdf.set_draw_color(*LINE)
        pdf.set_line_width(0.2)
        for k in range(1, 4):
            yy = base - (base - top - 4) * k / 3
            pdf.line(pdf.l_margin, yy, pdf.l_margin + W, yy)
        every = max(1, round(n / 16))
        for i, v in enumerate(vals):
            x = pdf.l_margin + i * slot + (slot - bw) / 2
            bh = (base - top - 4) * v / vmax
            if v:
                pdf.set_fill_color(*GREEN)
                pdf.rect(x, base - bh, bw, bh, style="F")
                if n <= 31:
                    pdf.set_font("DejaVu", "B", 6.5)
                    pdf.set_text_color(*INK)
                    pdf.set_xy(x - 3, base - bh - 4)
                    pdf.cell(bw + 6, 3.5, str(v), align="C")
            if i % every == 0:
                pdf.set_font("DejaVu", "", 6.5)
                pdf.set_text_color(*MUTED)
                lbl = str(labels[i])
                while lbl and pdf.get_string_width(lbl) > slot * every - 1:
                    lbl = lbl[:-2] + "…"
                pdf.set_xy(pdf.l_margin + i * slot - (slot * every - slot) / 2, base + 1.2)
                pdf.cell(slot * every, 3.5, lbl, align="C")
        pdf.set_draw_color(*INK)
        pdf.line(pdf.l_margin, base, pdf.l_margin + W, base)
        pdf.set_y(top + h - 2)

    # table
    cols = rep["columns"]
    if rep["rows"]:
        pdf.set_font("DejaVu", "B", 9.5)
        pdf.set_text_color(*INK)
        pdf.cell(W, 7, f"Details ({len(rep['rows'])} row{'s' if len(rep['rows']) != 1 else ''})", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("DejaVu", "", 7.6 if landscape else 8)
        pdf.set_draw_color(*LINE)
        pdf.set_line_width(0.15)
        head = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=GREEN)
        even = FontFace(color=INK, fill_color=MINT)      # light stripe on every other row
        odd = FontFace(color=INK, fill_color=(255, 255, 255))
        with pdf.table(col_widths=tuple(c["w"] for c in cols), headings_style=head, line_height=4.6,
                       text_align=tuple({"L": "LEFT", "R": "RIGHT", "C": "CENTER"}[c["align"]] for c in cols),
                       borders_layout="HORIZONTAL_LINES", padding=1.4, repeat_headings=1) as table:
            hr = table.row()
            for c in cols:
                hr.cell(c["label"])
            for i, r in enumerate(rep["rows"]):
                row = table.row(style=even if i % 2 else odd)
                for c in cols:
                    row.cell(str(r.get(c["key"], "")))
    for note in rep["notes"]:
        pdf.ln(2)
        pdf.set_font("DejaVu", "", 8)
        pdf.set_text_color(*MUTED)
        pdf.multi_cell(W, 4.4, note, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
