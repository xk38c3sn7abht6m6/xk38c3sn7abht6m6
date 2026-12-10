#!/usr/bin/env python3
"""TryHackMe profil istatistiklerini ceker ve thm/stats.json'a yazar.
Kisisel sitenin Worker'i bu dosyayi okur (/api/thm).

Kullanim:
    python scripts/thm_stats.py --username KULLANICI_ADIN --out thm

Yalnizca sitede gosterilen alanlar kaydedilir (bkz. PUBLIC_FIELDS).

Cikis kodlari:
    0  basarili
    1  hata
    3  TryHackMe engelliyor ve playwright kurulu degil
       (workflow bu durumda playwright kurup --browser ile tekrar dener)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API_URL = "https://tryhackme.com/api/v2/public-profile?username={}"
PROFILE_URL = "https://tryhackme.com/p/{}"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
CHALLENGE_MARKERS = ("Security Checkpoint", "Attention Required", "cf-chl", "_vcrcs")
REQUIRED_KEYS = ("username", "level", "totalPoints")


class ChallengeError(RuntimeError):
    """TryHackMe JSON yerine bot-korumasi sayfasi dondu."""


# ==========================================================================
# Veri cekme
# ==========================================================================

def _looks_like_challenge(body: str) -> bool:
    return any(m in body for m in CHALLENGE_MARKERS)


RETRY_STATUSES = {429, 500, 502, 503, 504}


def http_get(url: str, accept: str, attempts: int = 2) -> tuple[bytes, str]:
    """GET; gecici hatada (429/5xx/zaman asimi) 5 sn bekleyip bir kez daha dener.
    Bot korumasi sayfasi hemen ChallengeError olur: beklemek onu cozmez."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://tryhackme.com/",
    })
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            code, body = exc.code, exc.read(1000).decode("utf-8", "replace")
            if code in (403, 429, 503) and _looks_like_challenge(body):
                raise ChallengeError(f"HTTP {code}: bot korumasi sayfasi")
            error = RuntimeError(f"HTTP {code} {url.split('?')[0]}: {body[:200]!r}")
            transient = code in RETRY_STATUSES
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error, transient = RuntimeError(f"baglanti hatasi {url.split('?')[0]}: {exc}"), True
        if not transient or attempt == attempts:
            # 403/429/5xx/baglanti hatasi: TryHackMe bu sunucuyu engelliyor olabilir -> tarayici denenir
            if transient or (isinstance(error, RuntimeError) and str(error).startswith(("HTTP 401", "HTTP 403"))):
                raise ChallengeError(f"engellendi ya da ulasilamadi ({error})")
            raise error
        print(f"uyari: {error}; 5 sn sonra tekrar deneniyor", file=sys.stderr)
        time.sleep(5)
    raise RuntimeError("ulasilamaz")


def parse_payload(text: str) -> dict:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # JSON yerine HTML: neredeyse her zaman bot korumasi -> tarayici denenir
        raise ChallengeError(f"JSON yerine baska bir sayfa geldi: {text[:120]!r}")
    if payload.get("status") != "success" or "data" not in payload:
        raise RuntimeError(f"beklenmeyen cevap (kullanici adi dogru mu?): {text[:200]!r}")
    data = payload["data"]
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise RuntimeError(f"API cevabinda eksik alan: {missing}; TryHackMe formati degismis olabilir")
    if data.get("isPrivateProfile"):
        print("uyari: profil gizli gorunuyor, bazi degerler 0 gelebilir", file=sys.stderr)
    return data


def fetch_direct(username: str) -> dict:
    raw, _ = http_get(API_URL.format(username), "application/json")
    return parse_payload(raw.decode("utf-8", "replace"))


def fetch_with_browser(username: str) -> dict:
    """Profili headless Chrome'da acar; koruma kendi kendine gecince
    API'yi ayni sayfanin icinden cagirir (ayni kaynak, cerez ekli)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("hata: bot korumasi var ve playwright kurulu degil "
              "(pip install playwright && python -m playwright install --with-deps chromium)",
              file=sys.stderr)
        raise SystemExit(3)

    with sync_playwright() as p:
        args = ["--disable-blink-features=AutomationControlled"]
        try:  # GitHub runner'larinda gercek Chrome kurulu; daha az "bot" gorunur
            browser = p.chromium.launch(headless=True, channel="chrome", args=args)
        except Exception:
            browser = p.chromium.launch(headless=True, args=args)
        try:
            ctx = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                      viewport={"width": 1280, "height": 800})
            ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
            page = ctx.new_page()
            page.goto(PROFILE_URL.format(username), wait_until="domcontentloaded", timeout=60_000)
            try:
                page.wait_for_function(
                    "!['Security Checkpoint','Just a moment','Attention Required']"
                    ".some(t => document.title.includes(t))", timeout=45_000)
            except Exception:
                raise RuntimeError(f"bot korumasi gecilemedi (baslik: {page.title()!r})")
            page.wait_for_timeout(1500)
            res = page.evaluate(
                """async (url) => {
                    const r = await fetch(url, {credentials: 'include', headers: {Accept: 'application/json'}});
                    return {status: r.status, text: await r.text()};
                }""", API_URL.format(username))
            if res["status"] != 200:
                raise RuntimeError(f"tarayici icinde API {res['status']} dondu: {res['text'][:200]!r}")
            data = parse_payload(res["text"])
        finally:
            browser.close()
    return data


# Repoya yalnizca sitede gosterilen alanlar yazilir. TryHackMe'nin
# dondurdugu diger alanlar (ulke, uyelik turu, sosyal hesaplar, hakkinda vb.)
# hic kaydedilmez.
PUBLIC_FIELDS = ("username", "avatar", "level", "totalPoints", "completedRoomsNumber",
                 "badgesNumber", "rank", "streak", "largestStreak", "topPercentage",
                 "leagueTier", "dateSignUp")


def public_subset(data: dict) -> dict:
    out = {k: data.get(k) for k in PUBLIC_FIELDS if data.get(k) is not None}
    path = data.get("enrolledPath")
    if isinstance(path, dict) and path.get("title"):
        out["enrolledPath"] = {"title": str(path["title"])}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="TryHackMe istatistiklerini stats.json'a yazar")
    ap.add_argument("--username", required=True, help="TryHackMe kullanici adi")
    ap.add_argument("--out", type=Path, default=Path("thm"), help="cikti klasoru (varsayilan: thm)")
    ap.add_argument("--browser", action="store_true", help="dogrudan headless tarayici ile cek")
    args = ap.parse_args()

    try:
        if args.browser:
            data = fetch_with_browser(args.username)
        else:
            try:
                data = fetch_direct(args.username)
            except ChallengeError as exc:
                print(f"uyari: {exc}; tarayiciya geciliyor", file=sys.stderr)
                data = fetch_with_browser(args.username)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"hata: veri cekilemedi: {exc}", file=sys.stderr)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    out = {"status": "success",
           "updated": dt.datetime.now(dt.timezone.utc).date().isoformat(),
           "data": public_subset(data)}
    path = args.out / "stats.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
