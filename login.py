import pyotp
from SmartApi import SmartConnect

from config import API_KEY, CLIENT_CODE, PIN, TOTP_SECRET
import requests

def get_session():
    PROXY_USER = "u637_16fb456b"
    PROXY_PASS = "pt05dVerO5N7Hl4h"
    PROXY_STATIC_IP = "79.183.75.16"  # <-- Enter THIS exact IP in Angel One SmartAPI Dashboard
    PROXY_PORT = "10637"
    PROXY_URL = f"http://{PROXY_USER}:{PROXY_PASS}@{PROXY_STATIC_IP}:{PROXY_PORT}"

    proxies_config = {
    "http": PROXY_URL,
    "https": PROXY_URL
    }

    # 2. Verify the proxy works before logging into Angel One
    check_ip = requests.get("https://api.ipify.org", proxies=proxies_config, timeout=10).text.strip()
    # print("Angel One will see this IP:", check_ip)  # Should print: 79.183.75.16

    # 1. Check raw broadband IP (without proxy)
    broadband_ip = requests.get("https://api.ipify.org", timeout=10).text.strip()

    # 2. Check IP going through your proxy (what Angel One sees)
    algo_ip = requests.get("https://api.ipify.org", proxies=proxies_config, timeout=10).text.strip()

    print("1. Raw Broadband IP :", broadband_ip)
    print("2. SmartAPI Algo IP :", algo_ip)

    if algo_ip == "79.183.75.16" and algo_ip != broadband_ip: 
        print("SUCCESS: Your code is using your purchased Static IP!")
    else:
        print("WARNING: Your code is NOT using the expected Static IP!")
    # 3. Initialize SmartConnect with the Static IP Proxy
    smart_api = SmartConnect(
        api_key=API_KEY,
        proxies=proxies_config
    )
    
    totp = pyotp.TOTP(TOTP_SECRET).now()    
    session = smart_api.generateSession(CLIENT_CODE, PIN, totp)

    if not session or not session.get("status"):
        raise RuntimeError(f"AngelOne login fail: {session}")

    print("=" * 50)
    # print("Angel One will see this IP:", check_ip)
    print("✅ Login Successful new")
    print("Client Code :", CLIENT_CODE)
    print("=" * 50)

    return smart_api, session