#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DMIT 活动巡查（GitHub Actions 版）：只在发现新活动时发邮件，并附上套餐购买链接。"""
import os, json, re, html, smtplib, ssl, urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.header import Header

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE, "state.json")
LOG_PATH = os.path.join(BASE, "monitor.log")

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
    """优先从环境变量读取（GitHub Secrets），否则回退本地 config.json。"""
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

def get_home_events():
    h = fetch("https://www.dmit.io/", timeout=20)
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

def collect_events():
    all_ev = []
    for name, fn in [("官网活动页", get_home_events), ("官方公告站", get_news_events)]:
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

def extract_plans(event_url):
    plans, seen = [], set()
    try:
        h = fetch(event_url, timeout=25)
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

def build_mail(new_events):
    lines = [f"DMIT 有新活动！发现 {len(new_events)} 个，附套餐购买链接：",
             f"检查时间：{now_str()}", ""]
    for ev in new_events:
        lines.append(f"=== {ev['name']} ===")
        lines.append(f"活动页：{ev['url']}")
        plans = extract_plans(ev["url"])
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

def main():
    log("=== DMIT 活动巡查开始 ===")
    events = collect_events()
    state = load_state()

    if state is None:
        # 无状态：把当前所有活动都当作新活动发送（宁可重复，不漏报）
        log(f"缓存无状态，当前 {len(events)} 个活动按新活动处理")
        if events:
            send_mail(f"【DMIT抢购提醒】发现 {len(events)} 个活动 {now_str()}", build_mail(events))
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
    send_mail(f"【DMIT抢购提醒】发现 {len(new)} 个新活动 {now_str()}", build_mail(new))
    log(f"活动提醒邮件已发送：{len(new)} 个新活动")

if __name__ == "__main__":
    main()
