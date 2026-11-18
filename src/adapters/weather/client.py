"""郵便番号 → 現在地（HeartRails Geo / zipcloud）と、現在の天気（Open-Meteo）。いずれもキー不要・無料。

同期 API。呼び出し側（aggregator / web）は asyncio.to_thread で呼ぶ。失敗時は例外を出さず None を返す。
"""
import logging
import math
import re
import time
from dataclasses import replace
from datetime import date, timedelta, timezone
from typing import Optional

import httpx

from src.domain.climate import OutdoorWeather

logger = logging.getLogger(__name__)

HEARTRAILS_URL = "https://geoapi.heartrails.com/api/json"
ZIPCLOUD_URL = "https://zipcloud.ibsnet.co.jp/api/search"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

WEATHER_TTL_SECONDS = 15 * 60
# 一時的な失敗では、直前の値をここまで使い続ける。自動運転は 30 分（就寝時 60 分）ごとなので、
# 1 回分の失敗を前回の値でしのげる長さにする（30 分だと前回の値がほぼ必ず期限切れになっていた）。
MAX_STALE_SECONDS = 75 * 60
FAILURE_TTL_SECONDS = 60     # 失敗後はこの間再試行しない（毎秒のアクセスを防ぐ）
TIMEOUT_SECONDS = 5.0        # 郵便番号の検索
WEATHER_TIMEOUT = httpx.Timeout(10.0, connect=10.0)  # 2026-11-17〜18 に TLS の接続が 5 秒で切れ続けた
WEATHER_ATTEMPTS = 2         # 接続エラー（TLS のタイムアウトなど）は 1 回だけやり直す

# WMO weather code → 日本語名
WEATHER_NAMES = {
    0: "快晴", 1: "晴れ", 2: "一部曇り", 3: "曇り", 45: "霧", 48: "霧氷",
    51: "弱い霧雨", 53: "霧雨", 55: "強い霧雨", 56: "着氷性の霧雨", 57: "強い着氷性の霧雨",
    61: "弱い雨", 63: "雨", 65: "強い雨", 66: "着氷性の雨", 67: "強い着氷性の雨",
    71: "弱い雪", 73: "雪", 75: "強い雪", 77: "雪の粒",
    80: "弱いにわか雨", 81: "にわか雨", 82: "激しいにわか雨", 85: "弱いにわか雪", 86: "強いにわか雪",
    95: "雷雨", 96: "雷雨（雹）", 99: "激しい雷雨（雹）",
}

# (lat, lon) -> (取得時刻 monotonic, OutdoorWeather or None, 次に再試行してよい時刻 monotonic, 取得した JST の日付)
_weather_cache: dict = {}
# (JST の日付, その日に最後に取れた予報の最高気温)。季節の判定用。現在地は 1 か所の前提
_today_high: Optional[tuple] = None
JST = timezone(timedelta(hours=9), name="JST")


def weather_name(code: Optional[int]) -> str:
    if code is None:
        return "不明"
    return WEATHER_NAMES.get(int(code), "不明")


def normalize_postal(postal) -> Optional[str]:
    """ハイフン・空白・全角数字を許して 7 桁の数字にする。不正なら None。"""
    text = str(postal or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    digits = re.sub(r"[\s\-ー－‐]", "", text)
    return digits if re.fullmatch(r"\d{7}", digits) else None


def _finite(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _coords(lat, lon) -> Optional[tuple]:
    lat, lon = _finite(lat), _finite(lon)
    if lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    return lat, lon


def _lookup_heartrails(client: httpx.Client, digits: str) -> Optional[dict]:
    response = client.get(HEARTRAILS_URL, params={"method": "searchByPostal", "postal": digits})
    response.raise_for_status()
    locations = (response.json().get("response") or {}).get("location") or []
    if not locations:
        return None
    first = locations[0]
    coords = _coords(first.get("y"), first.get("x"))
    if coords is None:
        return None
    return {"postal": digits, "prefecture": first.get("prefecture", ""), "city": first.get("city", ""),
            "town": first.get("town", ""), "lat": coords[0], "lon": coords[1]}


def _lookup_zipcloud(client: httpx.Client, digits: str) -> Optional[dict]:
    """バックアップ。zipcloud は座標を返さないので、住所の市区町村で HeartRails の座標を引く。"""
    response = client.get(ZIPCLOUD_URL, params={"zipcode": digits})
    response.raise_for_status()
    results = response.json().get("results") or []
    if not results:
        return None
    first = results[0]
    prefecture, city, town = first.get("address1", ""), first.get("address2", ""), first.get("address3", "")
    geo = client.get(HEARTRAILS_URL, params={"method": "getTowns", "prefecture": prefecture, "city": city})
    geo.raise_for_status()
    towns = (geo.json().get("response") or {}).get("location") or []
    coords = next((c for c in (_coords(t.get("y"), t.get("x")) for t in towns) if c), None)
    if coords is None:
        return None
    return {"postal": digits, "prefecture": prefecture, "city": city, "town": town,
            "lat": coords[0], "lon": coords[1]}


def lookup_postal_code(postal: str) -> Optional[dict]:
    """郵便番号から {"postal","prefecture","city","town","lat","lon"} を返す。不正・未登録・通信失敗は None。"""
    digits = normalize_postal(postal)
    if digits is None:
        return None
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            for lookup in (_lookup_heartrails, _lookup_zipcloud):
                try:
                    found = lookup(client, digits)
                except (httpx.HTTPError, ValueError, AttributeError) as exc:
                    logger.warning("郵便番号の検索に失敗しました (%s): %s", lookup.__name__, exc)
                    continue
                if found:
                    return found
    except httpx.HTTPError as exc:
        logger.warning("郵便番号の検索に失敗しました: %s", exc)
    return None


def _parse_weather(data: dict) -> Optional[OutdoorWeather]:
    current = data.get("current") or {}
    temperature, humidity = _finite(current.get("temperature_2m")), _finite(current.get("relative_humidity_2m"))
    if temperature is None or humidity is None or not 0 <= humidity <= 100:
        return None
    daily = data.get("daily") or {}

    def today(key):
        values = daily.get(key) or []
        return values[0] if values else None

    code = _finite(current.get("weather_code"))
    code = int(code) if code is not None else None
    pop = _finite(today("precipitation_probability_max"))
    return OutdoorWeather(
        temperature=temperature, humidity=humidity, weather_name=weather_name(code), weather_code=code,
        temp_max=_finite(today("temperature_2m_max")), temp_min=_finite(today("temperature_2m_min")),
        pop=int(pop) if pop is not None else None,
        apparent_temperature=_finite(current.get("apparent_temperature")),
        precipitation=_finite(current.get("precipitation")), wind_speed=_finite(current.get("wind_speed_10m")))


def fetch_weather(lat: float, lon: float) -> Optional[OutdoorWeather]:
    """現在地の外気・天気を返す（15 分キャッシュ）。取得できないときは None。"""
    coords = _coords(lat, lon)
    if coords is None:
        return None
    key = (round(coords[0], 3), round(coords[1], 3))
    now = time.monotonic()
    cached = _weather_cache.get(key)
    if cached:
        fetched_at, value, retry_at, fetched_day = cached
        if now < retry_at:
            return _for_today(value, fetched_day)
        if value is not None and now - fetched_at < WEATHER_TTL_SECONDS and fetched_day == _today_jst():
            return value
    params = {"latitude": coords[0], "longitude": coords[1], "timezone": "Asia/Tokyo",
              "current": "temperature_2m,relative_humidity_2m,weather_code,apparent_temperature,precipitation,wind_speed_10m",
              "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"}
    result, forecast_day = None, None
    for attempt in range(1, WEATHER_ATTEMPTS + 1):
        try:
            with httpx.Client(timeout=WEATHER_TIMEOUT) as client:
                response = client.get(OPEN_METEO_URL, params=params)
                response.raise_for_status()
                data = response.json()
                result, forecast_day = _parse_weather(data), _forecast_day(data)
            break
        except httpx.TransportError as exc:  # connect / TLS handshake / read timeouts: worth one more try
            if attempt < WEATHER_ATTEMPTS:
                logger.info("天気の取得をやり直します（%s）", _describe(exc))
                continue
            logger.warning("天気の取得に失敗しました（%s）", _describe(exc))
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            logger.warning("天気の取得に失敗しました（%s）", _describe(exc))
            break
    now = time.monotonic()  # retries may have taken a while; back off from when they ended
    today = _today_jst()
    if result is not None:
        # The daily values belong to the forecast's own date (a request across midnight can return yesterday).
        day = forecast_day or today
        result = _for_today(result, day)
        _weather_cache[key] = (now, result, 0.0, today)
        if result.temp_max is not None:
            remember_today_high(result.temp_max, day)
        return result
    previous = cached[1] if cached and cached[1] is not None and now - cached[0] < MAX_STALE_SECONDS else None
    previous = _for_today(previous, cached[3]) if previous is not None else None
    _weather_cache[key] = (cached[0] if previous else now, previous, now + FAILURE_TTL_SECONDS,
                           cached[3] if previous else today)
    return previous


def _for_today(value: Optional[OutdoorWeather], day: Optional[date]) -> Optional[OutdoorWeather]:
    """Daily values (high, low, rain chance) belong to their own date; drop them on another day."""
    if value is None or day == _today_jst():
        return value
    return replace(value, temp_max=None, temp_min=None, pop=None)


def _describe(exc: Exception) -> str:
    """Status code or exception type only: the request URL carries the home's coordinates."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _forecast_day(data: dict) -> Optional[date]:
    try:
        return date.fromisoformat(((data.get("daily") or {}).get("time") or [None])[0])
    except (TypeError, ValueError):
        return None


def _today_jst() -> date:
    from src.core.ai_engine import current_time_jst  # lazy: share the engine's (patchable) clock without a cycle
    now = current_time_jst()
    return (now.astimezone(JST) if now.tzinfo else now).date()


def remember_today_high(temp_max: float, day: Optional[date] = None) -> None:
    """Keep today's forecast high: it does not change within the day, so the season stays stable
    even while the weather API is failing."""
    global _today_high
    _today_high = (day or _today_jst(), temp_max)  # one assignment: readers on other threads never see it half-set


def today_high(day: Optional[date] = None) -> Optional[float]:
    entry = _today_high
    return entry[1] if entry is not None and entry[0] == (day or _today_jst()) else None


def clear_cache() -> None:
    global _today_high
    _weather_cache.clear()
    _today_high = None
