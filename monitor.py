import os
import json
import time
import requests as req
from urllib.parse import urljoin
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup

NAMES_ZH = {
    "Aoarashi": "青嵐", "Isuzu": "五十鈴", "Chigi no Shiro": "千木の白",
    "Yugen": "又玄", "Wako": "和光", "Kinrin": "金輪",
    "Kiwami Choan": "極長安", "Choan": "長安",
    "Unkaku": "雲鶴", "Tenju": "天授", "Eiju": "栄寿",
}

URL = "https://www.marukyu-koyamaen.co.jp/english/shop/products/catalog/matcha/principal"
LOGIN_URL = os.environ.get("LOGIN_URL") or "https://www.marukyu-koyamaen.co.jp/english/shop/my-account/"
SHOP_USER = os.environ.get("SHOP_USER", "")
SHOP_PASS = os.environ.get("SHOP_PASS", "")
SESSION_COOKIE = os.environ.get("SESSION_COOKIE", "")  # 瀏覽器複製下來的整串 Cookie（選用）

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CHECK_INTERVAL = 30
STATE_FILE = "matcha_state.json"
TZ = timezone(timedelta(hours=8))
REMIND_MINUTES = 10

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def send_telegram(msg):
    try:
        r = req.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"},
            timeout=10,
        )
        print(f"Telegram: {r.status_code} {r.text[:120]}")
        return r.ok
    except Exception as e:
        print(f"Telegram 發送失敗: {e}")
        return False


def login(sess):
    """標準 WooCommerce 登入：抓表單 → 帶上 nonce 等隱藏欄位 → POST。"""
    r = sess.get(LOGIN_URL, timeout=20)
    if r.status_code != 200:
        raise Exception(f"登入頁 HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    form = next((f for f in soup.find_all("form") if f.find("input", {"type": "password"})), None)
    if form is None:
        raise Exception("登入頁找不到密碼欄位（可能網址不對，或被 Cloudflare 擋）")
    data = {i["name"]: i.get("value", "") for i in form.find_all("input") if i.get("name")}
    pw_name = form.find("input", {"type": "password"})["name"]
    user_el = next((i for i in form.find_all("input")
                    if i.get("name") and i.get("type") in (None, "text", "email")), None)
    if user_el is None:
        raise Exception("找不到帳號欄位")
    data[user_el["name"]] = SHOP_USER
    data[pw_name] = SHOP_PASS
    for b in form.find_all("button"):
        if b.get("name"):
            data[b["name"]] = b.get("value", "")
    action = urljoin(LOGIN_URL, form.get("action") or "")
    r2 = sess.post(action, data=data, timeout=20, headers={"Referer": LOGIN_URL})
    if not any(c.name.startswith("wordpress_logged_in") for c in sess.cookies):
        raise Exception(f"登入失敗（HTTP {r2.status_code}，沒拿到登入 cookie；帳密錯誤或有驗證碼）")
    print("✅ 登入成功")


def make_session():
    sess = req.Session()
    sess.headers.update(HEADERS)
    if SESSION_COOKIE:
        sess.headers["Cookie"] = SESSION_COOKIE
        print("使用 SESSION_COOKIE")
    elif SHOP_USER and SHOP_PASS:
        login(sess)
    else:
        print("⚠️ 未設定登入資訊，將以訪客身分抓取（看不到缺貨狀態）")
    return sess


def fetch_products(sess):
    r = sess.get(URL, timeout=20)
    if r.status_code != 200:
        raise Exception(f"HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    products = soup.select("li.product, article.product")
    if not products:
        raise Exception("找不到商品元素")
    result = {}
    for p in products:
        name_el = p.select_one("h2, h3, h4, .product-name")
        if name_el:
            result[name_el.get_text(strip=True)] = (
                "sold_out" if "outofstock" in p.get("class", []) else "in_stock")
    print(f"DEBUG items={len(result)} sold_out={sum(v == 'sold_out' for v in result.values())}")
    return result


def format_status(current):
    in_stock = [NAMES_ZH.get(n, n) for n, s in current.items() if s == "in_stock"]
    sold_out = [NAMES_ZH.get(n, n) for n, s in current.items() if s == "sold_out"]
    lines = []
    if in_stock:
        lines.append("✅ 有貨：" + "、".join(in_stock))
    if sold_out:
        lines.append("❌ 缺貨：" + "、".join(sold_out))
    return "\n".join(lines)


def check(old_state, sess):
    current_products = fetch_products(sess)
    now = datetime.now(TZ)
    now_str = now.strftime("%m/%d %H:%M")
    old_products = old_state.get("products", {})
    restock_at = dict(old_state.get("restock_at", {}))
    auth_warned = old_state.get("auth_warned", False)
    newly_in_stock, remind_list, newly_sold_out = [], [], []

    for name, status in current_products.items():
        old_status = old_products.get(name)
        if old_status == "sold_out" and status == "in_stock":
            newly_in_stock.append(name)
            restock_at[name] = now.isoformat()
        elif status == "in_stock" and name in restock_at:
            elapsed = (now - datetime.fromisoformat(restock_at[name])).total_seconds()
            if elapsed <= REMIND_MINUTES * 60:
                remind_list.append((name, int(elapsed / 60)))
            else:
                del restock_at[name]
        elif status == "sold_out":
            restock_at.pop(name, None)
            if old_status == "in_stock":
                newly_sold_out.append(name)

    # 登入失效偵測：全部都有貨且過去曾經有缺貨 → 很可能是登入掉了（只提醒一次）
    all_in = all(s == "in_stock" for s in current_products.values())
    had_sold_out = any(s == "sold_out" for s in old_products.values())
    if all_in and had_sold_out and not auth_warned:
        send_telegram("⚠️ 抹茶監控：所有商品突然都變成有貨，可能是登入失效，請檢查 Secrets（SESSION_COOKIE 或帳密）。")
        auth_warned = True
    elif not all_in:
        auth_warned = False

    status_text = format_status(current_products)
    if newly_in_stock:
        names = "、".join(NAMES_ZH.get(n, n) for n in newly_in_stock)
        send_telegram(f"🍵 <b>補貨了！快去買！</b>\n\n✅ 新補貨：{names}\n\n{status_text}\n\n🔗 {URL}\n⏰ {now_str}")
    if remind_list:
        lines = "\n".join(f"✅ {NAMES_ZH.get(n, n)}（補貨 {m} 分鐘）" for n, m in remind_list)
        send_telegram(f"⏰ <b>還有貨！</b>\n\n{lines}\n\n{status_text}\n\n🔗 {URL}\n⏰ {now_str}")
    if newly_sold_out:
        names = "、".join(NAMES_ZH.get(n, n) for n in newly_sold_out)
        send_telegram(f"😢 <b>{names} 賣完了</b>\n\n{status_text}\n⏰ {now_str}")

    print(f"[{now_str}] {current_products}")
    return {"products": current_products, "restock_at": restock_at, "auth_warned": auth_warned}


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"products": {}, "restock_at": {}}
    with open(STATE_FILE) as f:
        saved = json.load(f)
    if "products" not in saved:
        return {"products": saved, "restock_at": {}}
    return saved


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    loop_mode = os.environ.get("LOOP_MODE", "false").lower() == "true"
    #diag = (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    #       or os.environ.get("DEBUG_NOTIFY", "").lower() == "true")
        diag = False
    try:
        sess = make_session()
    except Exception as e:
        send_telegram(f"⚠️ 抹茶監控登入失敗：{e}")
        raise

    if loop_mode:
        print(f"🍵 監控啟動，每 {CHECK_INTERVAL} 秒檢查一次...")
        state = {"products": {}, "restock_at": {}}
        while True:
            try:
                state = check(state, sess)
            except Exception as e:
                print(f"[錯誤] {e}")
            time.sleep(CHECK_INTERVAL)
    else:
        state = load_state()
        try:
            new_state = check(state, sess)
        except Exception as e:
            send_telegram(f"⚠️ 抹茶監控抓取失敗：{e}")
            raise
        save_state(new_state)
        if diag:
            cur = new_state["products"]
            n_out = sum(v == "sold_out" for v in cur.values())
            send_telegram(f"🔧 <b>診斷</b>\n商品數：{len(cur)}\n缺貨數：{n_out}\n\n"
                          f"{format_status(cur)}\n\n（缺貨數 > 0 = 登入成功）")
