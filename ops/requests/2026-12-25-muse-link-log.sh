# ミューズの接続が切れる間隔を調べる（読むだけ）。発話や返事の中身は記録に無い。相手のアドレスは伏せる。
set -u
u=stackchan-muse-bridge
sudo -n systemctl show $u -p ActiveState -p NRestarts -p ActiveEnterTimestamp
port=$(systemctl cat $u | sed -n 's/^Environment=MUSE_LOCAL_PORT=//p')
curl -fsS -m 5 "http://127.0.0.1:$port/status"; echo
sudo -n journalctl -u $u --since "2026-12-24 21:00" --no-pager -o short-iso \
  | grep -E "connected|disconnected|replaces|auth failed|stored|no reply|Stopp|Started" \
  | sed -E 's/peer=[^ ]+/peer=*/; s/ [^ ]+ python\[[0-9]+\]://' | cut -c1-120 | tail -75
