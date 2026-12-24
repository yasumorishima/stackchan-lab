# ミューズの中継を Pi に常駐させ、本体サーバーとつなぐ（user 了承 2026-12-24）。
# 手順の中身は非公開の stackchan-cache にある。ここでは版を決めて取ってきて走らせるだけ。
set -u
export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15"
commit=b1b27d1256ab1c2b8f907268c36d0ab4f38bba8d
export BRIDGE_COMMIT=c469d2d25f44de135369f3098adba6cdf09eb92d
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
git init -q "$tmp/c"
git -C "$tmp/c" remote add origin git@github.com:yasumorishima/stackchan-cache.git
timeout 300 git -C "$tmp/c" fetch -q --depth 1 --filter=blob:none origin "$commit" &&
  git -C "$tmp/c" show "$commit:ops/muse-bridge-install.sh" > "$tmp/install.sh" ||
  { echo "手順を取れないので止める"; exit 1; }
timeout 900 bash "$tmp/install.sh"
