"""IPsec 設定生成＆OCI VM 反映スクリプト。
PSK を安全に生成・保持し、OCI VM の strongSwan (swanctl) に設定を反映します。
RTX830 用の設定コマンドも deploy/secrets/rtx830_ipsec_config.txt に出力します。
"""
import os
import secrets
from pathlib import Path
import subprocess

REPO_DIR = Path(__file__).resolve().parents[2]
SECRETS_DIR = REPO_DIR / "deploy" / "secrets"
TMPL_FILE = REPO_DIR / "deploy" / "strongswan" / "home.conf.tmpl"
SSH_KEY = Path.home() / ".ssh" / "id_ed25519_oci"

VM_PUBLIC_IP = "203.0.113.10"
VM_PRIVATE_IP = "10.0.0.240"
HOME_ID = "home-rtx"
HOME_LAN = "192.168.0.0/16"

def main():
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    psk_file = SECRETS_DIR / "ipsec_psk.txt"
    if psk_file.exists():
        psk = psk_file.read_text(encoding="utf-8").strip()
        print("既存の PSK を使用します。")
    else:
        psk = secrets.token_hex(20)
        psk_file.write_text(psk, encoding="utf-8")
        print("新規 PSK を生成しました。")

    tmpl = TMPL_FILE.read_text(encoding="utf-8")
    conf = (
        tmpl.replace("@@VM_PUBLIC_IP@@", VM_PUBLIC_IP)
        .replace("@@VM_PRIVATE_IP@@", VM_PRIVATE_IP)
        .replace("@@HOME_ID@@", HOME_ID)
        .replace("@@HOME_LAN@@", HOME_LAN)
        .replace("@@PSK@@", psk)
    )

    out_conf = SECRETS_DIR / "home.conf"
    out_conf.write_text(conf, encoding="utf-8")
    print(f"VM 用設定ファイルを生成しました: {out_conf}")

    # RTX830 用設定生成
    rtx_config = f"""# ========================================================
# ヤマハ RTX830 用 IPsec (IKEv2) 設定コマンド
# ※既存の tunnel 番号や ipsec sa policy 番号と重複しない番号を選んでください
# ========================================================

# 1. IPsec トンネル定義（例: tunnel 1）
tunnel select 1
 ipsec tunnel 101
  ipsec sa policy 101 1 esp aes256-cbc sha256-hmac
  ipsec ike keepalive use 1 on dpd 30 5
  ipsec ike nat-traversal 1 on
  ipsec ike version 1 2
  ipsec ike engine 1 auto
  ipsec ike local name 1 {HOME_ID} key-id
  ipsec ike remote name 1 {VM_PUBLIC_IP} ipv4-addr
  ipsec ike pre-shared-key 1 text {psk}
  ipsec ike remote address 1 {VM_PUBLIC_IP}
 ipsec auto connect 1 on
tunnel enable 1

# 2. 静的ルート（OCI VM のプライベート IP 宛てをトンネルへ向ける）
ip route {VM_PRIVATE_IP}/32 gateway tunnel 1

# （オプション: OCI サブネット全体 10.0.0.0/24 宛てにする場合）
# ip route 10.0.0.0/24 gateway tunnel 1
"""
    out_rtx = SECRETS_DIR / "rtx830_ipsec_config.txt"
    out_rtx.write_text(rtx_config, encoding="utf-8")
    print(f"RTX830 用設定コマンドを生成しました: {out_rtx}")

    # VM へ scp 転送
    print("OCI VM へ home.conf を転送中...")
    scp_cmd = [
        "scp", "-i", str(SSH_KEY),
        str(out_conf),
        f"ubuntu@{VM_PUBLIC_IP}:/tmp/home.conf"
    ]
    subprocess.run(scp_cmd, check=True)

    # safe-ssh で反映
    print("OCI VM 上で swanctl をロード中...")
    apply_cmd = [
        "safe-ssh", "run", VM_PUBLIC_IP,
        "-u", "ubuntu", "-k", str(SSH_KEY),
        "--json", "--",
        "sudo install -m 600 /tmp/home.conf /etc/swanctl/conf.d/home.conf && rm /tmp/home.conf && sudo swanctl --load-all && sudo swanctl --list-conns"
    ]
    res = subprocess.run(apply_cmd, capture_output=True, text=True, check=True)
    print(res.stdout)

if __name__ == "__main__":
    main()
