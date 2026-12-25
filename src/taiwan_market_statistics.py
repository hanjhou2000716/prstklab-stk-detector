"""Official Taiwan daily market breadth, turnover and institution evidence."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import date, datetime
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup

TWSE_FMTQIK_URL = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
TWSE_BREADTH_URL = "https://openapi.twse.com.tw/v1/opendata/twtazu_od"
TWSE_INSTITUTION_URL = "https://www.twse.com.tw/rwd/zh/fund/BFI82U"
TWSE_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TWSE_MI_INDEX_REPORT_URL = "https://www.twse.com.tw/exchangeReport/MI_INDEX"
TWSE_TAIEX_HISTORY_URL = "https://openapi.twse.com.tw/v1/indicesReport/MI_5MINS_HIST"
TWSE_MIS_TAIEX_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw"
HEADERS = {"User-Agent": "PRStK-Lab-public-research/1.0"}


def _number(value: Any) -> int | None:
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    # Seven-digit ROC dates must be recognized before any Gregorian parser.
    # Otherwise a malformed value such as ``1150-09-07`` can look like a
    # valid year 1150 date and enter the public report.
    compact = raw.replace("/", "").replace("-", "")
    if len(compact) == 7 and compact.isdigit():
        try:
            return date(int(compact[:3]) + 1911, int(compact[3:5]), int(compact[5:7])).isoformat()
        except ValueError:
            return None
    parts = re.split(r"[/-]", raw)
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        year = int(parts[0])
        if len(parts[0]) == 3:
            try:
                return date(year + 1911, int(parts[1]), int(parts[2])).isoformat()
            except ValueError:
                return None
        # A Gregorian year before the ROC epoch is not a plausible TWSE
        # observation and is treated as malformed input.
        if len(parts[0]) != 4 or year < 1911:
            return None
    for fmt in ("%Y%m%d", "%Y/%m/%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
            return parsed.isoformat() if parsed.year >= 1911 else None
        except ValueError:
            continue
    return None


def _dated_row(rows: Any, date_fields: tuple[str, ...], target_date: str | None) -> dict[str, Any] | None:
    candidates: list[tuple[str, dict[str, Any]]] = []
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        observed = next((_date(item.get(field)) for field in date_fields if item.get(field)), None)
        if observed:
            candidates.append((observed, item))
    if target_date:
        target = _date(target_date)
        if not target:
            return None
        exact = [item for observed, item in candidates if observed == target]
        return exact[0] if exact else None
    return max(candidates, key=lambda pair: pair[0])[1] if candidates else None


def _breadth_scope(row: dict[str, Any]) -> tuple[str, bool]:
    raw = " ".join(
        str(row.get(key) or "").strip()
        for key in ("統計範圍", "統計口徑", "證券種類", "市場範圍", "類型", "Type")
    ).strip()
    if "股票" in raw and not any(term in raw for term in ("權證", "受益證券", "債券")):
        return raw, True
    # TWSE's ``整體市場`` row is the stock-market breadth row in this
    # endpoint.  Still retain the source label and a sanity bound so a
    # mixed-securities response cannot be presented as stock breadth.
    if raw in {"整體市場", "All"}:
        return raw, True
    return raw or "統計範圍未提供", False


def parse_twse_market_statistics(
    *,
    turnover_rows: Any = None,
    breadth_rows: Any = None,
    institution_payload: Any = None,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Parse the three official payloads without filling missing fields."""
    errors: list[str] = []
    turnover: dict[str, Any] | None = None
    breadth: dict[str, Any] | None = None
    institutional: dict[str, Any] | None = None

    normalized_target = _date(target_date) if target_date else None
    rows = turnover_rows if isinstance(turnover_rows, list) else []
    row = _dated_row(rows, ("Date", "日期"), normalized_target)
    if row:
        observed = _date(row.get("Date") or row.get("日期"))
        trade_value = _number(row.get("TradeValue"))
        taiex = _finite_float(row.get("TAIEX"))
        change = _finite_float(row.get("Change"))
        if observed and (trade_value is not None or taiex is not None):
            turnover = {
                "observed_date": observed,
                "trade_volume": _number(row.get("TradeVolume")),
                "trade_value": trade_value,
                "unit": "元",
                "currency": "TWD",
                "transactions": _number(row.get("Transaction")),
                "taiex": taiex,
                "change": change,
                "source": "TWSE FMTQIK official daily market statistics",
                "source_url": TWSE_FMTQIK_URL,
                "is_proxy": False,
            }
    if turnover is None or turnover.get("trade_value") is None:
        errors.append("turnover_unavailable")

    breadth_list = breadth_rows if isinstance(breadth_rows, list) else []
    breadth_candidates = [
        item for item in breadth_list
        if isinstance(item, dict) and str(item.get("類型") or item.get("Type") or "") in {"整體市場", "All"}
    ]
    breadth_row = _dated_row(breadth_candidates, ("出表日期", "Date"), normalized_target)
    if breadth_row:
        observed = _date(breadth_row.get("出表日期") or breadth_row.get("Date"))
        scope, scope_verified = _breadth_scope(breadth_row)
        values = {
            "advancing": _number(breadth_row.get("上漲") or breadth_row.get("Advancing")),
            "limit_up": _number(breadth_row.get("漲停") or breadth_row.get("LimitUp")),
            "declining": _number(breadth_row.get("下跌") or breadth_row.get("Declining")),
            "limit_down": _number(breadth_row.get("跌停") or breadth_row.get("LimitDown")),
            "unchanged": _number(breadth_row.get("持平") or breadth_row.get("Unchanged")),
            "untraded": _number(breadth_row.get("未成交") or breadth_row.get("Untraded")),
        }
        breadth_total = sum(value for value in values.values() if value is not None)
        reasonable = breadth_total <= 5_000 and values["advancing"] is not None and values["declining"] is not None
        if observed and reasonable:
            breadth = {
                "observed_date": observed,
                **values,
                "scope": scope,
                "scope_verified": scope_verified,
                "source": "TWSE MI_INDEX official stock breadth" if breadth_row.get("_source_url") == TWSE_MI_INDEX_URL else "TWSE official market breadth",
                "source_url": str(breadth_row.get("_source_url") or TWSE_BREADTH_URL),
                "is_proxy": False,
            }
        else:
            errors.append("breadth_invalid_values")
    else:
        errors.append("breadth_unavailable")

    if isinstance(institution_payload, dict) and str(institution_payload.get("stat") or "") == "OK":
        fields = institution_payload.get("fields") or []
        data = institution_payload.get("data") or []
        names = {str(name): index for index, name in enumerate(fields)}

        def row_value(label: str) -> int | None:
            record = next((item for item in data if isinstance(item, list) and item and str(item[0]) == label), None)
            if record is None:
                return None
            index = names.get("買賣差額")
            return _number(record[index]) if index is not None and index < len(record) else None

        institutional_date = _date(institution_payload.get("date"))
        if normalized_target and institutional_date != normalized_target:
            institutional_date = None
        if institutional_date and row_value("合計") is not None:
            institutional = {
                "observed_date": institutional_date,
                "foreign_net": row_value("外資及陸資(不含外資自營商)"),
                "investment_trust_net": row_value("投信"),
                "dealer_net": row_value("自營商(自行買賣)"),
                "total_net": row_value("合計"),
                "unit": "元",
                "currency": "TWD",
                "source": "TWSE BFI82U official institution trading statistics",
                "source_url": f"{TWSE_INSTITUTION_URL}?dayDate={institution_payload.get('date')}&response=json",
                "is_proxy": False,
            }
        else:
            errors.append("institutional_flow_invalid_date_or_value")
    else:
        errors.append("institutional_flow_unavailable")

    observed_dates: list[str] = []
    for value in (turnover, breadth, institutional):
        if not isinstance(value, dict):
            continue
        observed = value.get("observed_date")
        if isinstance(observed, str) and observed:
            observed_dates.append(observed)
    turnover_complete = bool(turnover and turnover.get("trade_value") is not None)
    status = "complete" if turnover_complete and breadth and institutional else "partial" if turnover or breadth or institutional else "unavailable"
    return {
        "status": status,
        "observed_date": max(observed_dates) if observed_dates else None,
        "turnover": turnover,
        "breadth": breadth,
        "institutional_flows": institutional,
        "source": "TWSE official daily market statistics",
        "source_url": TWSE_FMTQIK_URL,
        "errors": errors,
        "is_proxy": False,
    }



def parse_twse_mi_index_breadth(payload: Any, *, target_date: str | None = None) -> list[dict[str, Any]]:
    """Extract stock breadth from the official TWSE MI_INDEX summary table."""
    if not isinstance(payload, dict):
        return []
    normalized_target = _date(target_date) if target_date else _date(payload.get("date"))
    for table in payload.get("tables") or []:
        if not isinstance(table, dict):
            continue
        title = str(table.get("title") or "")
        if "\u6f32\u8dcc\u8b49\u5238\u6578\u5408\u8a08" not in title:
            continue
        fields = [str(item) for item in (table.get("fields") or [])]
        rows = table.get("data") or []
        category_index = next((i for i, name in enumerate(fields) if name == "\u985e\u578b"), None)
        stock_index = next((i for i, name in enumerate(fields) if name in {"\u80a1\u7968", "Stock"}), None)
        if category_index is None or stock_index is None:
            continue

        def count(value: Any) -> int | None:
            match = re.search(r"\d[\d,]*", str(value or ""))
            return _number(match.group(0)) if match else None

        def limit_count(value: Any) -> int | None:
            match = re.search(r"\((\d[\d,]*)\)", str(value or ""))
            return _number(match.group(1)) if match else None

        values: dict[str, int | None] = {}
        for row in rows:
            if not isinstance(row, list) or category_index >= len(row) or stock_index >= len(row):
                continue
            label = str(row[category_index] or "").strip()
            if label.startswith("\u4e0a\u6f32"):
                values["advancing"] = count(row[stock_index])
                values["limit_up"] = limit_count(row[stock_index])
            elif label.startswith("\u4e0b\u8dcc"):
                values["declining"] = count(row[stock_index])
                values["limit_down"] = limit_count(row[stock_index])
            elif label.startswith("\u6301\u5e73"):
                values["unchanged"] = count(row[stock_index])
            elif label.startswith("\u672a\u6210\u4ea4"):
                values["untraded"] = count(row[stock_index])
        if values.get("advancing") is not None and values.get("declining") is not None:
            return [{
                "\u985e\u578b": "\u6574\u9ad4\u5e02\u5834",
                "\u51fa\u8868\u65e5\u671f": normalized_target,
                "\u4e0a\u6f32": values.get("advancing"),
                "\u6f32\u505c": values.get("limit_up"),
                "\u4e0b\u8dcc": values.get("declining"),
                "\u8dcc\u505c": values.get("limit_down"),
                "\u6301\u5e73": values.get("unchanged"),
                "\u672a\u6210\u4ea4": values.get("untraded"),
                "_source_url": TWSE_MI_INDEX_URL,
            }]
    return []


def parse_twse_mi_index_turnover(payload: Any, *, target_date: str) -> dict[str, Any] | None:
    """Today's turnover from MI_INDEX 大盤統計資訊 (總計 row).

    FMTQIK lags a session after the close, so the 14:20 post-close brief
    showed yesterday's 成交金額 (2026-12-24: 12/23 value).  MI_INDEX
    carries today's total at the close; its 總計(1~15) row matches the
    FMTQIK TradeValue definition (verified 2026-12-23 both 732,987,265,306).
    """
    if not isinstance(payload, dict) or _date(payload.get("date")) != _date(target_date):
        return None
    for table in payload.get("tables") or []:
        if not isinstance(table, dict) or "大盤統計資訊" not in str(table.get("title") or ""):
            continue
        fields = [str(item) for item in (table.get("fields") or [])]
        value_index = next((i for i, name in enumerate(fields) if name.startswith("成交金額")), None)
        volume_index = next((i for i, name in enumerate(fields) if name.startswith("成交股數")), None)
        count_index = next((i for i, name in enumerate(fields) if name.startswith("成交筆數")), None)
        if value_index is None:
            continue
        for row in table.get("data") or []:
            if not isinstance(row, list) or value_index >= len(row):
                continue
            if not str(row[0] or "").startswith("總計"):
                continue
            trade_value = _number(row[value_index])
            if trade_value is None:
                return None
            return {
                "observed_date": _date(target_date),
                "trade_volume": _number(row[volume_index]) if volume_index is not None and volume_index < len(row) else None,
                "trade_value": trade_value,
                "unit": "元",
                "currency": "TWD",
                "transactions": _number(row[count_index]) if count_index is not None and count_index < len(row) else None,
                "taiex": None,
                "change": None,
                "source": "TWSE MI_INDEX official daily market statistics",
                "source_url": TWSE_MI_INDEX_URL,
                "is_proxy": False,
            }
    return None


def _finite_float(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _mi_index_report_date(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("date", "Date", "日期"):
        observed = _date(payload.get(key))
        if observed:
            return observed
    for key in ("stat", "title", "reportDate"):
        raw = str(payload.get(key) or "")
        match = re.search(r"(?:(\d{3})年(\d{1,2})月(\d{1,2})日|(20\d{2})[/-](\d{1,2})[/-](\d{1,2}))", raw)
        if not match:
            continue
        if match.group(1):
            return _date(f"{match.group(1)}/{match.group(2)}/{match.group(3)}")
        return _date(f"{match.group(4)}-{match.group(5)}-{match.group(6)}")
    return None


def _index_report_values(
    fields: list[Any], rows: list[Any], *, target_date: str,
) -> dict[str, Any] | None:
    labels = [re.sub(r"\s+", "", str(item or "")) for item in fields]
    positions = {
        "index": next((i for i, item in enumerate(labels) if item in {"指數", "Index"}), None),
        "price": next((i for i, item in enumerate(labels) if item in {"收盤指數", "ClosingIndex"}), None),
        "sign": next((i for i, item in enumerate(labels) if "漲跌(+/-)" in item or "漲跌(±)" in item), None),
        "change": next((i for i, item in enumerate(labels) if "漲跌點數" in item or "PointsChange" in item), None),
        "percent": next((i for i, item in enumerate(labels) if "漲跌百分比" in item or "PercentChange" in item), None),
    }
    if positions["index"] is None or positions["price"] is None:
        return None
    if positions["change"] is None or positions["percent"] is None:
        return None
    for row in rows:
        if isinstance(row, dict):
            normalized_row = {
                re.sub(r"\s+", "", str(key or "")): value
                for key, value in row.items()
            }
            values = [normalized_row.get(labels[i]) for i in range(len(labels))]
            name = str(normalized_row.get(labels[positions["index"]]) or "").strip()
        elif isinstance(row, (list, tuple)):
            values = list(row)
            if max(i for i in positions.values() if i is not None) >= len(values):
                continue
            name = str(values[positions["index"]] or "").strip()
        else:
            continue
        if name != "發行量加權股價指數":
            continue
        price = _finite_float(values[positions["price"]])
        change = _finite_float(values[positions["change"]])
        raw_percent = str(values[positions["percent"]] or "").replace("%", "").replace("％", "")
        percent = _finite_float(raw_percent)
        if price is None or price <= 0 or change is None or percent is None:
            return None
        sign_value = re.sub(r"<[^>]+>", "", str(values[positions["sign"]] or "")).strip() if positions["sign"] is not None else ""
        sign = -1 if sign_value in {"-", "−", "－"} else 1 if sign_value in {"+", "＋"} else None
        if sign is None:
            if change < 0 or percent < 0:
                sign = -1
            elif change > 0 or percent > 0:
                sign = 1
            else:
                sign = 1
        change = abs(change) * sign
        percent = abs(percent) * sign
        previous = price - change
        if previous <= 0:
            return None
        return _official_taiex_quote(
            observed_date=target_date,
            price=price,
            previous_close=previous,
            change=change,
            change_percent=percent,
            source_url=f"{TWSE_MI_INDEX_REPORT_URL}?date={target_date.replace('-', '')}&type=IND&response=json",
            source_label="TWSE",
            source_name="TWSE MI_INDEX official TAIEX close",
        )
    return None


def parse_twse_mi_index_taiex(payload: Any, *, target_date: str) -> dict[str, Any] | None:
    """Parse only the dated official capitalization-weighted index row."""
    target = _date(target_date)
    if not target or _mi_index_report_date(payload) != target or not isinstance(payload, dict):
        return None
    status = str(payload.get("stat") or "OK").strip().upper()
    if status not in {"OK", "SUCCESS"} and _date(status) != target:
        return None
    tables = payload.get("tables")
    for table in tables if isinstance(tables, list) else []:
        if not isinstance(table, dict) or "價格指數" not in str(table.get("title") or ""):
            continue
        quote = _index_report_values(table.get("fields") or [], table.get("data") or [], target_date=target)
        if quote:
            quote["source_url"] = f"{TWSE_MI_INDEX_REPORT_URL}?date={target.replace('-', '')}&type=IND&response=json"
            return quote
    fields = payload.get("fields1") or payload.get("fields") or []
    rows = payload.get("data1") or payload.get("data") or []
    return _index_report_values(fields, rows, target_date=target)


def parse_twse_mi_index_taiex_html(html: str, *, target_date: str) -> dict[str, Any] | None:
    """Parse the official all-indexes HTML report when the JSON contract fails."""
    target = _date(target_date)
    if not target:
        return None
    soup = BeautifulSoup(str(html or ""), "html.parser")
    page_text = soup.get_text(" ", strip=True)
    match = re.search(r"(?:(\d{3})年(\d{1,2})月(\d{1,2})日|(20\d{2})[/-](\d{1,2})[/-](\d{1,2}))", page_text)
    if not match:
        return None
    observed = (
        _date(f"{match.group(1)}/{match.group(2)}/{match.group(3)}")
        if match.group(1) else _date(f"{match.group(4)}-{match.group(5)}-{match.group(6)}")
    )
    if observed != target:
        return None
    try:
        tables = pd.read_html(StringIO(str(html or "")))
    except (ValueError, ImportError):
        return None
    for table in tables:
        fields = ["".join(str(part) for part in item) if isinstance(item, tuple) else str(item) for item in table.columns]
        normalized = [re.sub(r"\s+", "", item) for item in fields]
        row = next(
            (list(values) for values in table.itertuples(index=False, name=None)
             if any(str(value).strip() == "發行量加權股價指數" for value in values)),
            None,
        )
        if row is None:
            continue
        # The official report puts the price-index table first; locate columns
        # by labels so changes elsewhere in the page cannot shift the values.
        index_idx = next((i for i, value in enumerate(normalized) if value == "指數"), None)
        price_idx = next((i for i, value in enumerate(normalized) if value == "收盤指數"), None)
        sign_idx = next((i for i, value in enumerate(normalized) if "漲跌(+/-)" in value), None)
        change_idx = next((i for i, value in enumerate(normalized) if "漲跌點數" in value), None)
        percent_idx = next((i for i, value in enumerate(normalized) if "漲跌百分比" in value), None)
        if None in (index_idx, price_idx, sign_idx, change_idx, percent_idx):
            continue
        assert index_idx is not None and price_idx is not None and sign_idx is not None
        assert change_idx is not None and percent_idx is not None
        return _index_report_values(
            [fields[index_idx], fields[price_idx], fields[sign_idx], fields[change_idx], fields[percent_idx]],
            [[row[index_idx], row[price_idx], row[sign_idx], row[change_idx], row[percent_idx]]],
            target_date=target,
        )
    return None


def _official_taiex_quote(
    *, observed_date: str, price: float, previous_close: float | None,
    change: float | None, change_percent: float | None, source_url: str,
    source_label: str, source_name: str,
) -> dict[str, Any]:
    return {
        "ticker": "TAIEX",
        "symbol": "^TWII",
        "name": "臺灣加權指數",
        "market": "taiwan",
        "currency": "點",
        "price": round(price, 2),
        "previous_close": round(previous_close, 2) if previous_close is not None else None,
        "change": round(change, 2) if change is not None else None,
        "change_percent": round(change_percent, 2) if change_percent is not None else None,
        "quote_date": observed_date,
        "quote_time": f"{observed_date}T13:30:00+08:00",
        "quote_basis": "TWSE_TAIEX_DAILY_CLOSE",
        "quote_source": source_name,
        "source": source_name,
        "source_url": source_url,
        "source_label": source_label,
        "source_tier": "official",
        "instrument_id": "twse:taiex",
        "freshness": "recent_close",
        "data_status": "最近收盤",
        "quote_delayed": True,
        "stale_used": False,
        "backup_used": False,
        "cross_checked": False,
        "crosscheck_status": "官方收盤資料",
        "alert_eligible": False,
        "routine_eligible": True,
    }


def taiex_quote_from_market_statistics(
    statistics: Any, *, expected_date: str,
) -> dict[str, Any] | None:
    """Reuse the TWSE FMTQIK close already fetched with the market statistics."""
    if not isinstance(statistics, dict):
        return None
    turnover = statistics.get("turnover")
    if not isinstance(turnover, dict) or turnover.get("is_proxy") is not False:
        return None
    observed = _date(turnover.get("observed_date"))
    target = _date(expected_date)
    if not observed or observed != target or turnover.get("source_url") != TWSE_FMTQIK_URL:
        return None
    price = _finite_float(turnover.get("taiex"))
    change = _finite_float(turnover.get("change"))
    if price is None or price <= 0:
        return None
    previous = price - change if change is not None else None
    if previous is not None and previous <= 0:
        return None
    percent = round(change / previous * 100, 2) if change is not None and previous is not None else None
    return _official_taiex_quote(
        observed_date=observed,
        price=price,
        previous_close=previous,
        change=change,
        change_percent=percent,
        source_url=TWSE_FMTQIK_URL,
        source_label="TWSE",
        source_name="TWSE FMTQIK official TAIEX close",
    )


def parse_twse_taiex_history(
    rows: Any, *, target_date: str,
) -> dict[str, Any] | None:
    """Parse TWSE monthly index history for one calendar-verified session."""
    target = _date(target_date)
    if not target or not isinstance(rows, list):
        return None
    dated: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        observed = _date(row.get("Date") or row.get("日期"))
        close = _finite_float(row.get("ClosingIndex") or row.get("收盤指數"))
        if observed and close is not None and close > 0:
            dated[observed] = close
    price = dated.get(target)
    if price is None:
        return None
    previous_dates = [observed for observed in dated if observed < target]
    previous_date = max(previous_dates) if previous_dates else None
    previous = dated.get(previous_date) if previous_date else None
    change = round(price - previous, 2) if previous is not None else None
    percent = round(change / previous * 100, 2) if change is not None and previous else None
    return _official_taiex_quote(
        observed_date=target,
        price=price,
        previous_close=previous,
        change=change,
        change_percent=percent,
        source_url=TWSE_TAIEX_HISTORY_URL,
        source_label="TWSE",
        source_name="TWSE official TAIEX index history",
    )



def parse_twse_mis_taiex(payload: Any, *, target_date: str) -> dict[str, Any] | None:
    """Parse the TWSE MIS t00 row as today's official close.

    MI_INDEX/FMTQIK/history publish well after the 14:20 post-close slot
    (2026-12-21 they still showed 12/18 at 20:00), while MIS carries the
    final 13:30 close immediately. Only a same-date row stamped at or
    after the 13:30 close counts; an intraday row is never a close.
    """
    target = _date(target_date)
    if not target or not isinstance(payload, dict):
        return None
    rows = payload.get("msgArray")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("c") or "") != "t00":
            continue
        if _date(row.get("d")) != target:
            return None
        stamp = str(row.get("t") or row.get("%") or "").strip()
        if stamp < "13:30:00":
            return None
        price = _finite_float(row.get("z"))
        previous = _finite_float(row.get("y"))
        if price is None or price <= 0 or previous is None or previous <= 0:
            return None
        change = round(price - previous, 2)
        percent = round(change / previous * 100, 2)
        return _official_taiex_quote(
            observed_date=target,
            price=price,
            previous_close=previous,
            change=change,
            change_percent=percent,
            source_url=TWSE_MIS_TAIEX_URL,
            source_label="TWSE",
            source_name="TWSE MIS official TAIEX close",
        )
    return None


def fetch_twse_taiex_recent_close(
    *, target_date: str, session: requests.Session | None = None,
    diagnostics: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Fetch the dated official MI_INDEX close, then the monthly history fallback."""
    target = _date(target_date)
    if not target:
        if diagnostics is not None:
            diagnostics.append({"source": "twse_taiex_history", "outcome": "target_date_unverified"})
        return None
    client = session or requests.Session()
    checked_at = datetime.now(ZoneInfo("Asia/Taipei")).isoformat()
    source_attempts: list[dict[str, str]] = []
    json_url = f"{TWSE_MI_INDEX_REPORT_URL}?date={target.replace('-', '')}&type=IND&response=json"
    html_url = f"{TWSE_MI_INDEX_REPORT_URL}?date={target.replace('-', '')}&type=ALLBUT0999&response=html"

    def record(source: str, outcome: str, body: str = "", *, observed_date: str = "") -> None:
        attempt = {
            "source": source,
            "target_date": target,
            "outcome": outcome,
            "checked_at": checked_at,
            "observed_date": observed_date,
            "response_sha256": hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest() if body else "",
        }
        source_attempts.append(attempt)
        if diagnostics is not None:
            diagnostics.append(attempt)

    json_body = ""
    try:
        response = client.get(
            TWSE_MI_INDEX_REPORT_URL,
            params={"date": target.replace("-", ""), "type": "IND", "response": "json"},
            headers=HEADERS,
            timeout=5,
        )
        response.raise_for_status()
        json_body = str(getattr(response, "text", "") or "")
        payload = response.json()
        quote = parse_twse_mi_index_taiex(payload, target_date=target)
        if quote:
            record("twse_mi_index_json", "verified", json_body or json.dumps(payload, ensure_ascii=False, sort_keys=True), observed_date=target)
            quote["source_url"] = json_url
            quote["source_attempts"] = list(source_attempts)
            return quote
        record("twse_mi_index_json", "not_published_or_date_mismatch", json_body or json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except requests.Timeout:
        record("twse_mi_index_json", "timeout")
    except requests.RequestException:
        record("twse_mi_index_json", "connection_failed")
    except (ValueError, TypeError):
        record("twse_mi_index_json", "response_parse_failed", json_body)

    # Same-day close: MIS is available at 13:30, hours before the
    # after-trading reports publish. Past targets keep the report chain.
    taipei_today = datetime.now(ZoneInfo("Asia/Taipei"))
    if target == taipei_today.date().isoformat() and taipei_today.time() >= datetime.strptime("13:30", "%H:%M").time():
        mis_body = ""
        try:
            response = client.get(
                "https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
                params={"ex_ch": "tse_t00.tw", "json": "1", "delay": "0"},
                headers=HEADERS,
                timeout=5,
            )
            response.raise_for_status()
            mis_body = str(getattr(response, "text", "") or "")
            payload = response.json()
            quote = parse_twse_mis_taiex(payload, target_date=target)
            if quote:
                record("twse_mis_t00", "verified", mis_body or json.dumps(payload, ensure_ascii=False, sort_keys=True), observed_date=target)
                quote["source_attempts"] = list(source_attempts)
                return quote
            record("twse_mis_t00", "not_published_or_date_mismatch", mis_body or json.dumps(payload, ensure_ascii=False, sort_keys=True))
        except requests.Timeout:
            record("twse_mis_t00", "timeout")
        except requests.RequestException:
            record("twse_mis_t00", "connection_failed")
        except (ValueError, TypeError):
            record("twse_mis_t00", "response_parse_failed", mis_body)

    html_body = ""
    try:
        response = client.get(
            TWSE_MI_INDEX_REPORT_URL,
            params={"date": target.replace("-", ""), "type": "ALLBUT0999", "response": "html"},
            headers=HEADERS,
            timeout=5,
        )
        response.raise_for_status()
        html_body = str(response.text or "")
        quote = parse_twse_mi_index_taiex_html(html_body, target_date=target)
        if quote:
            record("twse_mi_index_html", "verified", html_body, observed_date=target)
            quote["source_url"] = html_url
            quote["source_attempts"] = list(source_attempts)
            return quote
        record("twse_mi_index_html", "not_published_or_date_mismatch", html_body)
    except requests.Timeout:
        record("twse_mi_index_html", "timeout")
    except requests.RequestException:
        record("twse_mi_index_html", "connection_failed")
    except (ValueError, TypeError):
        record("twse_mi_index_html", "response_parse_failed", html_body)
    year, month = map(int, target[:7].split("-"))
    current_month = date(year, month, 1)
    previous_month = date(year - 1, 12, 1) if month == 1 else date(year, month - 1, 1)
    attempts: list[dict[str, str]] = []

    def fetch_month(month_start: date, label: str) -> list[dict[str, Any]] | None:
        try:
            response = client.get(
                TWSE_TAIEX_HISTORY_URL,
                params={"date": month_start.strftime("%Y%m%d")},
                headers=HEADERS,
                timeout=5,
            )
            response.raise_for_status()
            payload = response.json()
            body = str(getattr(response, "text", "") or json.dumps(payload, ensure_ascii=False, sort_keys=True))
            if not isinstance(payload, list):
                attempts.append({"source": label, "target_date": target, "checked_at": checked_at,
                                 "outcome": "response_shape_invalid", "response_sha256": hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()})
                return None
            returned_dates = [
                observed for row in payload if isinstance(row, dict)
                if (observed := _date(row.get("Date") or row.get("日期")))
            ]
            attempts.append({
                "source": label, "target_date": target, "checked_at": checked_at,
                "observed_date": max(returned_dates) if returned_dates else "",
                "outcome": "received",
                "response_sha256": hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest(),
            })
            return [row for row in payload if isinstance(row, dict)]
        except (OSError, ValueError, TypeError, requests.RequestException) as exc:
            outcome = "connection_failed" if isinstance(exc, requests.RequestException) else "response_parse_failed"
            attempts.append({"source": label, "target_date": target, "checked_at": checked_at, "outcome": outcome})
            return None

    current_rows = fetch_month(current_month, "twse_taiex_history_current_month")
    quote = parse_twse_taiex_history(current_rows, target_date=target) if current_rows is not None else None
    if current_rows is not None and quote is not None and quote.get("change") is None:
        previous_rows = fetch_month(previous_month, "twse_taiex_history_previous_month")
        if previous_rows is not None:
            quote = parse_twse_taiex_history(
                [*current_rows, *previous_rows], target_date=target,
            )
    if quote is not None:
        attempts.append({"source": "twse_taiex_history", "target_date": target,
                         "observed_date": target, "checked_at": checked_at, "outcome": "verified"})
    elif current_rows is not None:
        attempts.append({"source": "twse_taiex_history", "target_date": target,
                         "checked_at": checked_at, "outcome": "date_or_values_unavailable"})
    if diagnostics is not None:
        diagnostics.extend(attempts)
    if quote:
        quote["source_attempts"] = [*source_attempts, *attempts]
    return quote

def fetch_twse_market_statistics(
    *, now: datetime | None = None, session: requests.Session | None = None,
) -> dict[str, Any]:
    """Fetch official daily statistics for the latest completed Taiwan session.

    The turnover feed is used to resolve the latest completed market date, so
    intraday runs do not ask breadth and institution endpoints for today's
    unfinished session.  MI_INDEX supplies current stock breadth when the
    legacy OpenAPI feed is stale.
    """
    client = session or requests.Session()
    anchor = now or datetime.now(ZoneInfo("Asia/Taipei"))
    requested_target = anchor.date().isoformat()

    # These statistics are supplementary and may not delay the fixed report
    # slot. Fetch once, preserve partial provenance, and let a later snapshot
    # refresh the data without creating another Telegram notification.
    retry_attempts = 0
    retry_wait_seconds = 0.0
    request_timeout_seconds = 5

    last_result: dict[str, Any] = {}
    for attempt in range(retry_attempts + 1):
        payloads: dict[str, Any] = {}
        errors: list[str] = []

        try:
            response = client.get(TWSE_FMTQIK_URL, params={}, headers=HEADERS, timeout=request_timeout_seconds)
            response.raise_for_status()
            payloads["turnover"] = response.json()
        except (OSError, ValueError, requests.RequestException) as exc:
            errors.append(f"turnover:{type(exc).__name__}")

        resolved_target = requested_target
        latest_turnover = _dated_row(payloads.get("turnover"), ("Date", "日期"), None)
        if latest_turnover:
            observed = _date(latest_turnover.get("Date") or latest_turnover.get("日期"))
            if observed and observed <= requested_target:
                resolved_target = observed

        try:
            response = client.get(TWSE_BREADTH_URL, params={}, headers=HEADERS, timeout=request_timeout_seconds)
            response.raise_for_status()
            payloads["breadth"] = response.json()
        except (OSError, ValueError, requests.RequestException) as exc:
            errors.append(f"breadth:{type(exc).__name__}")

        try:
            response = client.get(
                TWSE_INSTITUTION_URL,
                params={"dayDate": resolved_target.replace("-", ""), "response": "json"},
                headers=HEADERS,
                timeout=request_timeout_seconds,
            )
            response.raise_for_status()
            payloads["institution"] = response.json()
        except (OSError, ValueError, requests.RequestException) as exc:
            errors.append(f"institution:{type(exc).__name__}")

        parsed = parse_twse_market_statistics(
            turnover_rows=payloads.get("turnover"),
            breadth_rows=payloads.get("breadth"),
            institution_payload=payloads.get("institution"),
            target_date=resolved_target,
        )
        if parsed.get("breadth") is None:
            try:
                response = client.get(
                    TWSE_MI_INDEX_URL,
                    params={
                        "date": resolved_target.replace("-", ""),
                        "type": "MS",
                        "response": "json",
                    },
                    headers=HEADERS,
                    timeout=request_timeout_seconds,
                )
                response.raise_for_status()
                mi_rows = parse_twse_mi_index_breadth(response.json(), target_date=resolved_target)
            except (OSError, ValueError, requests.RequestException) as exc:
                mi_rows = []
                errors.append(f"breadth_mi_index:{type(exc).__name__}")
            if mi_rows:
                parsed = parse_twse_market_statistics(
                    turnover_rows=payloads.get("turnover"),
                    breadth_rows=[*mi_rows, *(payloads.get("breadth") or [])],
                    institution_payload=payloads.get("institution"),
                    target_date=resolved_target,
                )

        # FMTQIK lags a session after the close (2026-12-22 14:35 it
        # still resolved to 12/21), which used to pin breadth and
        # institutional flows to yesterday even though MI_INDEX already
        # carried today's close.  After the cash close, try today's
        # breadth/flows directly and merge only components actually
        # observed today; stale components keep their own dates.
        if resolved_target < requested_target and anchor.time() >= datetime.strptime("13:30", "%H:%M").time():
            today_breadth_rows: list[dict[str, Any]] = []
            today_turnover = None
            try:
                response = client.get(
                    TWSE_MI_INDEX_URL,
                    params={"date": requested_target.replace("-", ""), "type": "MS", "response": "json"},
                    headers=HEADERS, timeout=request_timeout_seconds,
                )
                response.raise_for_status()
                mi_payload = response.json()
                today_breadth_rows = parse_twse_mi_index_breadth(
                    mi_payload, target_date=requested_target,
                )
                today_turnover = parse_twse_mi_index_turnover(
                    mi_payload, target_date=requested_target,
                )
            except (OSError, ValueError, requests.RequestException) as exc:
                errors.append(f"breadth_today:{type(exc).__name__}")
            today_institution = None
            try:
                response = client.get(
                    TWSE_INSTITUTION_URL,
                    params={"dayDate": requested_target.replace("-", ""), "response": "json"},
                    headers=HEADERS, timeout=request_timeout_seconds,
                )
                response.raise_for_status()
                today_institution = response.json()
            except (OSError, ValueError, requests.RequestException) as exc:
                errors.append(f"institution_today:{type(exc).__name__}")
            if today_turnover is not None:
                parsed["turnover"] = today_turnover
            if today_breadth_rows or today_institution is not None or today_turnover is not None:
                today_parsed = parse_twse_market_statistics(
                    turnover_rows=None,
                    breadth_rows=today_breadth_rows,
                    institution_payload=today_institution,
                    target_date=requested_target,
                )
                for key in ("breadth", "institutional_flows"):
                    component = today_parsed.get(key)
                    if isinstance(component, dict) and component.get("observed_date") == requested_target:
                        parsed[key] = component
                observed_dates = [
                    str(parsed[key]["observed_date"])
                    for key in ("turnover", "breadth", "institutional_flows")
                    if isinstance(parsed.get(key), dict) and parsed[key].get("observed_date")
                ]
                if observed_dates:
                    parsed["observed_date"] = max(observed_dates)
                if parsed.get("breadth") and parsed.get("institutional_flows") and parsed.get("turnover"):
                    parsed["status"] = "complete"
        parsed["errors"] = list(dict.fromkeys([*parsed.get("errors", []), *errors]))
        parsed["retry_attempt"] = attempt
        parsed["retry_attempts_configured"] = retry_attempts
        parsed["retry_wait_seconds"] = retry_wait_seconds
        parsed["resolved_target_date"] = resolved_target
        last_result = parsed
        if parsed.get("status") == "complete" or attempt >= retry_attempts:
            return parsed
        time.sleep(retry_wait_seconds)
    return last_result


__all__ = ["fetch_twse_market_statistics", "parse_twse_market_statistics", "parse_twse_mi_index_breadth"]
