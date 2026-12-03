"""통신 3사 로밍 공지사항 직접 스크래핑 (각 사 공지 게시판에서 최신글 조회).

기존에는 roaming_dashboard Supabase DB(notices)를 읽었으나 published_at/url이
잘못 저장된 행이 있어 2022년 공지가 최신으로 노출되는 문제가 발생했다.
DB 의존을 제거하고 각 사 공지 페이지를 직접 파싱한다.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from typing import Dict, List

import requests

logger = logging.getLogger(__name__)

CARRIER_ORDER = ["SKT", "KT", "LGU"]
CARRIER_DISPLAY_NAMES: Dict[str, str] = {
    "SKT": "SKT",
    "KT": "KT",
    "LGU": "유플러스",
}

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
    ),
    "Accept-Language": "ko,en;q=0.8",
}

_SKT_LIST_URL = "https://m.tworld.co.kr/customer/svc-info/notice?category=roaming"
_KT_LIST_URL = "https://globalroaming.kt.com/news/list?gp=1&sp=1&type=&val="
_LGU_LIST_URL = "https://www.lguplus.com/plan/roaming/support/notice"
_LGU_LIST_URLS = [_LGU_LIST_URL, _LGU_LIST_URL + "?pageNo=1"]

_KT_ROW = re.compile(
    r'<td class="left">\s*<a href="(/news/view\?idx=\d+[^"]*)"[^>]*>(.*?)</a>\s*</td>\s*'
    r'<td[^>]*>(\d{4}-\d{2}-\d{2})</td>',
    re.S,
)
_SKT_ROW = re.compile(
    r'<span class="acco-notice-tit">\s*(.*?)\s*</span>.*?'
    r'<span class="acco-notice-date">\s*(\d{4})\.(\d{1,2})\.(\d{1,2})\.?\s*</span>',
    re.S,
)
_LGU_ROW = re.compile(
    r'<td[^>]*class="c-cell-subject"[^>]*>.*?<a href="(/plan/roaming/support/notice/\d+[^"]*)"[^>]*>(.*?)</a>'
    r'.*?class="c-cell-date">\s*(\d{4}-\d{2}-\d{2})',
    re.S,
)
# r.jina.ai 마크다운 폴백용: "| 공지 | [제목](url) | YYYY-MM-DD |" (고정 공지는 [ 앞에 '중요' 접두)
_JINA_PREFIX = "https://r.jina.ai/"
_LGU_MD_ROW = re.compile(
    r"\|\s*공지\s*\|\s*(?:중요)?\s*(.+?)\]\((https://www\.lguplus\.com/plan/roaming/support/notice/\d+[^)]*)\)"
    r"\s*\|\s*(\d{4}-\d{2}-\d{2})\s*\|"
)


def _strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


_UA_VARIANTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
]


def _fetch(url: str, attempts: int = 3, timeout: int = 30) -> str:
    """UA를 바꿔가며 재시도한다 (Vercel 데이터센터 IP 차단/타임아웃 완화용)."""
    last_exc: Exception | None = None
    for i in range(attempts):
        headers = {
            "User-Agent": _UA_VARIANTS[i % len(_UA_VARIANTS)],
            "Accept-Language": "ko,en;q=0.8",
        }
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            if resp.text.strip():
                return resp.text
            last_exc = RuntimeError("empty body")
        except Exception as exc:  # noqa: BLE001 - 통신사별 격리 목적
            last_exc = exc
            logger.warning("fetch attempt %d/%d failed for %s: %s", i + 1, attempts, url, exc)
        time.sleep(2 * (i + 1))
    raise last_exc if last_exc else RuntimeError("fetch failed")


def _collect_kt(limit: int) -> List[Dict[str, str]]:
    body = _fetch(_KT_LIST_URL)
    rows = [
        {
            "title": _strip_tags(title),
            "url": "https://globalroaming.kt.com" + html.unescape(href),
            "posted_at": date,
        }
        for href, title, date in _KT_ROW.findall(body)
    ]
    rows.sort(key=lambda r: r["posted_at"], reverse=True)  # 상단 고정 공지 보정
    return rows[:limit]


def _collect_skt(limit: int) -> List[Dict[str, str]]:
    body = _fetch(_SKT_LIST_URL)
    rows = [
        {
            "title": _strip_tags(title),
            "url": _SKT_LIST_URL,  # 모바일 공지는 아코디언 구조로 개별 URL 없음
            "posted_at": f"{y}-{int(m):02d}-{int(d):02d}",
        }
        for title, y, m, d in _SKT_ROW.findall(body)
    ]
    rows.sort(key=lambda r: r["posted_at"], reverse=True)
    return rows[:limit]


def _collect_lgu_via_jina(limit: int) -> List[Dict[str, str]]:
    """r.jina.ai 프록시 폴백 — 해외 데이터센터 IP(Vercel)에서 lguplus.com이
    Cloudflare 403으로 상시 차단될 때의 검증된 우회 경로(2026-11-11 실측)."""
    body = _fetch(_JINA_PREFIX + _LGU_LIST_URL, attempts=3, timeout=60)
    rows = [
        {
            "title": html.unescape(title).strip().lstrip("[").strip(),
            "url": url,
            "posted_at": date,
        }
        for title, url, date in _LGU_MD_ROW.findall(body)
    ]
    if not rows:
        raise RuntimeError("jina fallback parsed 0 rows")
    rows.sort(key=lambda r: r["posted_at"], reverse=True)
    return rows[:limit]


def _collect_lgu(limit: int) -> List[Dict[str, str]]:
    # 1) 직접 fetch (한국 IP 등 정상 경로)
    for url in _LGU_LIST_URLS:
        try:
            body = _fetch(url)
        except Exception as exc:  # noqa: BLE001 - 폴백 전환 판단용
            logger.warning("LGU direct fetch failed (%s): %s", url, exc)
            continue
        rows = [
            {
                "title": _strip_tags(title),
                "url": "https://www.lguplus.com" + html.unescape(href),
                "posted_at": date,
            }
            for href, title, date in _LGU_ROW.findall(body)
        ]
        if rows:
            rows.sort(key=lambda r: r["posted_at"], reverse=True)
            return rows[:limit]
        logger.warning("LGU direct fetch returned 0 rows: %s", url)
    # 2) 폴백: r.jina.ai 렌더 프록시
    logger.warning("LGU falling back to r.jina.ai proxy")
    return _collect_lgu_via_jina(limit)


_COLLECTORS = {
    "KT": _collect_kt,
    "SKT": _collect_skt,
    "LGU": _collect_lgu,
}


# --- 마지막 정상 산출 캐시 (일시 스크래핑 실패 시 빈 섹션 방지) ---
# Vercel 런타임은 LGU를 r.jina.ai 프록시에 의존하는데, 무료 프록시의 일시
# 타임아웃/레이트리밋으로 특정 날 발췌가 통째로 비는 사례가 있었다(2026-12-03).
# 직전 성공 산출을 Upstash Redis에 7일간 보관해 실패 시 폴백한다.
_NOTICES_CACHE_TTL = 7 * 24 * 3600


def _redis_cache_client():
    url = os.getenv("KV_REST_API_URL") or os.getenv("UPSTASH_REDIS_REST_URL")
    token = os.getenv("KV_REST_API_TOKEN") or os.getenv("UPSTASH_REDIS_REST_TOKEN")
    if not (url and token):
        return None
    try:
        from upstash_redis import Redis  # type: ignore

        return Redis(url=url, token=token)
    except Exception as exc:  # noqa: BLE001 - 캐시는 본 기능이 아니므로 실패 허용
        logger.warning("notice-cache redis init failed: %s", exc)
        return None


def _cache_notices(code: str, rows: List[Dict[str, str]]) -> None:
    if not rows:
        return
    try:
        client = _redis_cache_client()
        if client is not None:
            client.set(
                f"carrier_notices:{code}",
                json.dumps(rows, ensure_ascii=False),
                ex=_NOTICES_CACHE_TTL,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("notice-cache save failed (%s): %s", code, exc)


def _load_cached_notices(code: str) -> List[Dict[str, str]]:
    try:
        client = _redis_cache_client()
        if client is None:
            return []
        raw = client.get(f"carrier_notices:{code}")
        if isinstance(raw, (tuple, list)):  # upstash-redis 반환 래핑 방어
            raw = raw[0] if raw else None
        if not raw:
            return []
        rows = json.loads(raw)
        return rows if isinstance(rows, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("notice-cache load failed (%s): %s", code, exc)
        return []


def fetch_roaming_notices(
    database_url: str | None = None,  # 더 이상 사용하지 않음(호환 유지)
    limit_per_carrier: int = 3,
) -> Dict[str, List[Dict[str, str]]]:
    """통신사 코드별 최근 공지 목록을 각 사 게시판에서 직접 수집해 반환한다.

    통신사 단위로 격리: 한 사 실패는 해당 사만 빈 목록이며 리포트 발송을 막지 않는다.
    """
    result: Dict[str, List[Dict[str, str]]] = {code: [] for code in CARRIER_ORDER}
    for code in CARRIER_ORDER:
        try:
            result[code] = _COLLECTORS[code](limit_per_carrier)
            _cache_notices(code, result[code])
        except Exception as exc:  # noqa: BLE001 - 통신사별 격리 목적
            logger.error("Failed to scrape roaming notices for %s: %s", code, exc)
            cached = _load_cached_notices(code)
            if cached:
                logger.warning(
                    "%s: falling back to last-known notices (%d rows)", code, len(cached)
                )
                result[code] = cached
    return result
