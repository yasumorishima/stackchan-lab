# 中継の置き場を、使っていないフォルダの自動掃除から外す（user 2026-12-24）。中身は非公開の stackchan-cache。
set -u
export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15"
commit=1e3f523cee168e83fd6b0aef571b10e74a20a895
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
git init -q "$tmp/c"
git -C "$tmp/c" remote add origin git@github.com:yasumorishima/stackchan-cache.git
timeout 300 git -C "$tmp/c" fetch -q --depth 1 --filter=blob:none origin "$commit" &&
  git -C "$tmp/c" show "$commit:ops/muse-bridge-keep.sh" > "$tmp/install.sh" ||
  { echo "手順を取れないので止める"; exit 1; }
timeout 120 bash "$tmp/install.sh"
