#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DMIT 活动巡查（GitHub Actions 版）：只在发现新活动时发邮件，并附上套餐购买链接。
官网 dmit.io 启用了 Cloudflare 人机验证，改用 Playwright 浏览器抓取；
公告站 dmit.news 仍用标准库轻量抓取。"""
import os, json, re, html, smtplib, ssl, urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.header import Header
from playwright.sync_api import sync_playwright

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE, "state.json")
LOG_PATH = os.path.join(BASE, "monitor.log")

# CI 上用 xvfb 有头模式（HEADLESS=0），本地默认无头
HEADLESS = os.environ.get("HEADLESS", "1") != "0"

CST = timezone(timedelta(hours=8))
def now_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")

def log(msg):
    line = f"[{now_str()}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

def load_cfg():
    env = os.environ
    cfg = {
        "smtp_host": env.get("SMTP_HOST", "smtp.qq.com"),
        "smtp_port": int(env.get("SMTP_PORT", "465")),
        "sender": env.get("SENDER", ""),
        "receiver": env.get("RECEIVER", ""),
        "authcode": env.get("AUTHCODE", ""),
    }
    if not cfg["sender"] or not cfg["authcode"]:
        cfg_path = os.path.join(BASE, "config.json")
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                return json.load(f)
    return cfg

def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None

def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
}
def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

# ---- Playwright 抓取（绕过 Cloudflare 人机验证） ----
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# 完整的反自动化指纹伪装
STEALTH_JS = """
Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});
Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});
window.chrome={runtime:{}};
Object.defineProperty(navigator,'hardwareConcurrency',{get:()=>8});
Object.defineProperty(navigator,'deviceMemory',{get:()=>8});
const origQuery=window.navigator.permissions.query;
window.navigator.permissions.query=(p)=>p.name==='notifications'?Promise.resolve({state:'denied'}):origQuery(p);
"""

def is_challenge(page, html=None):
    title = (page.title() or "").lower()
    if "just a moment" in title or "challenge" in title:
        return True
    if html is not None and "Just a moment" in html[:3000]:
        return True
    return False

def try_click_turnstile(page):
    """尝试点击 Cloudflare Turnstile 复选框（若存在）。"""
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" in (frame.url or ""):
                for sel in ["input[type=checkbox]", ".ctp-checkbox-container", "#challenge-stage", "label"]:
                    try:
                        el = frame.locator(sel).first
                        if el.count() > 0:
                            el.click(timeout=3000)
                            log("已尝试点击 Turnstile 复选框")
                            return True
                    except Exception:
                        pass
    except Exception:
        pass
    return False

def fetch_browser(ctx, url, timeout=60000):
    """用共享 context 打开页面，等待 Cloudflare 挑战通过（含点击验证框）。"""
    page = ctx.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        for i in range(45):  # 最多 45 秒
            if not is_challenge(page):
                return page.content()
            if i % 5 == 0 and i > 0:
                try_click_turnstile(page)
            page.wait_for_timeout(1000)
        h = page.content()
        if is_challenge(page, h):
            raise RuntimeError("Cloudflare 挑战未通过（仍是验证页）")
        return h
    finally:
        page.close()

FIXED_PAGES = {
    "cloud-instance", "baremetal-instance", "ip-transit", "colocation",
    "tos", "about-us", "contact", "network", "locations", "pricing",
    "aup", "privacy", "location", "sla", "faq", "affiliate", "knowledge-base",
}
PROMO_SLUG = re.compile(
    r"(christmas|new[-]?year|sale|promo|special|event|offer|deal|discount|"
    r"upgrade|launch|clearance|flash|black[-]?friday|anniversary|summer|"
    r"winter|spring|autumn|gift|bonus|creditback|cashback|weekend)", re.I
)
PROMO_KW = re.compile(
    r"(promotion|promo|sale|discount|event|special offer|deal|credit ?back|"
    r"cash ?back|free gift|giveaway|launch|new year|christmas|black friday|"
    r"anniversary|flash sale|clearance|促销|优惠|活动|折扣|返现|赠送|秒杀|上新|新年|圣诞|双十一|限时)", re.I
)

def get_home_events(ctx):
    h = fetch_browser(ctx, "https://www.dmit.io/")
    links = re.findall(r'href="([^"]*?/pages/[^"]*)"', h)
    events, seen = [], set()
    for href in links:
        full = href if href.startswith("http") else "https://www.dmit.io" + href
        slug = full.split("/pages/", 1)[-1].split("?")[0].strip("/")
        first = slug.split("/")[0]
        if not slug or first in FIXED_PAGES or slug in FIXED_PAGES:
            continue
        if not PROMO_SLUG.search(slug):
            continue
        if full in seen:
            continue
        seen.add(full)
        events.append({"id": "site:" + slug, "name": slug.replace("-", " ").title(),
                       "url": full, "kind": "官网活动专题页"})
    return events

def get_news_events():
    h = fetch("https://dmit.news/", timeout=20)
    pairs = re.findall(r'<a[^>]+href="(/\d{4}-\d{2}-\d{2}-[^"]+)"[^>]*>(.*?)</a>', h, re.S)
    events = []
    for href, inner in pairs:
        title = html.unescape(re.sub(r"<[^>]+>", " ", inner))
        title = re.sub(r"\s+", " ", title).strip()
        if PROMO_KW.search(title):
            events.append({"id": "news:" + href, "name": title,
                           "url": "https://dmit.news" + href, "kind": "官方活动公告"})
    return events

def collect_events(ctx):
    all_ev = []
    tasks = [("官网活动页", lambda: get_home_events(ctx)), ("官方公告站", get_news_events)]
    for name, fn in tasks:
        try:
            got = fn()
            log(f"源[{name}] 发现 {len(got)} 个活动")
            all_ev.extend(got)
        except Exception as e:
            log(f"源[{name}] 抓取失败: {type(e).__name__}: {e}")
    uniq, seen = [], set()
    for ev in all_ev:
        if ev["id"] not in seen:
            seen.add(ev["id"])
            uniq.append(ev)
    return uniq

def extract_plans(event_url, ctx):
    plans, seen = [], set()
    try:
        h = fetch_browser(ctx, event_url)
    except Exception as e:
        log(f"活动页抓取失败: {type(e).__name__}: {e}")
        return plans
    links = re.findall(r'href="([^"]*cart\.php[^"]*)"[^>]*>(.*?)</a>', h, re.S)
    for href, inner in links:
        if href in seen:
            continue
        seen.add(href)
        txt = html.unescape(re.sub(r"<[^>]+>", " ", inner))
        txt = re.sub(r"\s+", " ", txt).strip()
        name = re.split(r"\d+\.?\d*\s*USD", txt)[0].strip(" .:/")
        name = name[:60] if name else txt[:50]
        pm = re.search(r"(\d+\.?\d*)\s*USD", txt)
        price = f"{pm.group(1)} USD/年" if pm else ""
        full = href if href.startswith("http") else "https://www.dmit.io/" + href.lstrip("/")
        plans.append({"name": name, "price": price, "url": full})
    return plans

def send_mail(subject, body):
    cfg = load_cfg()
    if not cfg.get("sender") or not cfg.get("authcode"):
        raise RuntimeError("未配置邮箱（SENDER/AUTHCODE 缺失）")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = cfg["sender"]
    msg["To"] = cfg["receiver"]
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=25, context=ctx) as s:
        s.login(cfg["sender"], cfg["authcode"])
        s.sendmail(cfg["sender"], [cfg["receiver"]], msg.as_string())

def build_mail(new_events, ctx):
    lines = [f"DMIT 有新活动！发现 {len(new_events)} 个，附套餐购买链接：",
             f"检查时间：{now_str()}", ""]
    for ev in new_events:
        lines.append(f"=== {ev['name']} ===")
        lines.append(f"活动页：{ev['url']}")
        plans = extract_plans(ev["url"], ctx)
        if plans:
            lines.append(f"套餐（{len(plans)} 个，直接点链接抢）：")
            for p in plans:
                line = f"• {p['name']}"
                if p["price"]:
                    line += f"  [{p['price']}]"
                line += f"\n  {p['url']}"
                lines.append(line)
        else:
            lines.append("（该活动页未提取到直接购买链接，请打开活动页查看）")
        lines.append("")
    return "\n".join(lines)

def run(ctx):
    events = collect_events(ctx)
    state = load_state()
    if state is None:
        log(f"缓存无状态，当前 {len(events)} 个活动按新活动处理")
        if events:
            send_mail(f"【DMIT抢购提醒】发现 {len(events)} 个活动 {now_str()}", build_mail(events, ctx))
            log("活动提醒邮件已发送")
        else:
            log("当前无活动，不发送")
        save_state({"seen": [e["id"] for e in events], "last_check": now_str()})
        return
    old = set(state.get("seen", []))
    new = [e for e in events if e["id"] not in old]
    save_state({"seen": list(old | {e["id"] for e in events}), "last_check": now_str()})
    if not new:
        log("没有新活动，静默")
        return
    log(f"发现 {len(new)} 个新活动，开始提取套餐链接")
    send_mail(f"【DMIT抢购提醒】发现 {len(new)} 个新活动 {now_str()}", build_mail(new, ctx))
    log(f"活动提醒邮件已发送：{len(new)} 个新活动")

def main():
    log("=== DMIT 活动巡查开始 ===")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled",
                  "--disable-dev-shm-usage"],
        )
        ctx = browser.new_context(user_agent=BROWSER_UA, locale="en-US",
                                  viewport={"width": 1366, "height": 900})
        ctx.add_init_script(STEALTH_JS)
        try:
            run(ctx)
        finally:
            browser.close()

if __name__ == "__main__":
    main()
