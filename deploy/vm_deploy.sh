#!/bin/bash
# VM で新しい版を組み立て、書き込まずに確かめてから入れ替える。手順は docs/cloud_deployment_guide.md の 2.3。
#   vm_deploy.sh stage <tar>    今の .env と data を写した新しい版を <アプリ>.next に作り、イメージを作る（動いている版には触れない）
#   vm_deploy.sh check          新しい版で機器とセンサーを読む（書き込まない）
#   vm_deploy.sh eval           新しい版で判断だけを行う（書き込まない。Gemini を呼ぶ）
#   vm_deploy.sh switch         入れ替えて起動する（ここから自動制御がエアコンを操作する）。起動に失敗したら前の版に戻す
#   vm_deploy.sh rollback       前の版に戻す（switch が途中で止まったときの復旧にも使う）
#   vm_deploy.sh cleanup-ipsec  使わなくなった strongSwan と、IKE・ESP の許可を消す
# 秘密（.env の値）は画面に出さない。switch と rollback は SSH が切れても最後まで進む（記録は <アプリ>.deploy.log）。
set -euo pipefail

# この家の値（HA と VM の Tailscale のアドレス）はリポジトリに入れず、VM の ~/.aircon-deploy.env に置く
# （HA_URL="${HA_URL:-http://100.x.y.z}" のように書く）。下の既定値は見本。
SITE_ENV="${SITE_ENV:-$HOME/.aircon-deploy.env}"
# shellcheck disable=SC1090
[ ! -f "$SITE_ENV" ] || . "$SITE_ENV"

NAME=sharp-aircon-controller
HA_URL="${HA_URL:-http://100.64.0.10}"
SUMMARY_HOST="${SUMMARY_HOST:-100.64.0.20}"
SUMMARY_PORT=8001
SUMMARY_URL="http://$SUMMARY_HOST:$SUMMARY_PORT/api/summary"
NEXT_IMAGE="aircon-next-$NAME"      # compose が付ける名前（<プロジェクト>-<サービス>）
PREV_IMAGE="aircon-prev"

die() { echo "中止: $*" >&2; exit 1; }
label() { sudo docker inspect -f "{{index .Config.Labels \"com.docker.compose.$1\"}}" "$NAME" 2>/dev/null || true; }

APP="${APP_DIR:-$(label project.working_dir)}"
APP="${APP:-$HOME/$NAME}"
APP="${APP%/}"
PROJECT="$(basename "$APP" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"   # compose のプロジェクト名の決まり
IMAGE="$PROJECT-$NAME"
NEXT="$APP.next"
PREV="$APP.prev"
LOG="$APP.deploy.log"
MARK="$APP.rollback"                   # ある間は、$APP が前の版で、PREV_IMAGE がそのイメージ

# docker に聞けなかったときを「コンテナなし」と取り違えない
container() { local ids; ids="$(sudo docker ps -q "$@" -f "name=^/$NAME\$")" || die "docker の状態を確かめられません"; [ -n "$ids" ]; }
exists() { container -a; }
running() { container; }
source_hash() { sudo sha256sum "$APP/.env" "$APP/data/layout.json" | cut -d' ' -f1; }
next_cli() { (cd "$NEXT" && sudo docker compose -p aircon-next run --rm -T --name "aircon-next-run-$$" --no-deps --entrypoint python "$NAME" -m src.cli "$@"); }

# 確かめたイメージをそのまま使う（作り直さない）
up() {
    sudo docker tag "$1" "$IMAGE" || return 1
    (cd "$APP" && sudo docker compose -p "$PROJECT" up -d --no-build --force-recreate)
}

# 止まったことを確かめる。止まらなければ 1（二重に動かさないため、続けない）
stop_app() {
    exists || return 0
    sudo docker stop -t 30 "$NAME" >/dev/null || return 1
    sudo docker rm "$NAME" >/dev/null || return 1
    ! exists
}

# 判断の記録、レビューの回数・料金、停止前のモードを引き継ぐ。
# 料金: アプリは、状態ファイルが無いと 0 から数え、読めないと上限まで使ったものとして扱う。そのため、元に無ければ先のものを残し、
# 写せなければ読めない中身にする（使いすぎない）。停止前のモードは、元に無いか写せなければ消す（古いモードで起動しない）。
carry_data() {
    local f ok=0
    for f in decisions.jsonl decisions.jsonl.1 review_state.json ha_last_modes.json; do
        if ! sudo test -f "$1/data/$f"; then
            [ "$f" != ha_last_modes.json ] || sudo rm -f "$2/data/$f"
        elif ! { sudo cp -p "$1/data/$f" "$2/data/$f.tmp" && sudo mv "$2/data/$f.tmp" "$2/data/$f"; }; then
            echo "$f を引き継げませんでした" >&2
            ok=1
            sudo rm -f "$2/data/$f.tmp"
            case "$f" in
                review_state.json) echo '引き継ぎの失敗' | sudo tee "$2/data/$f" >/dev/null ;;
                ha_last_modes.json) sudo rm -f "$2/data/$f" ;;
            esac
        fi
    done
    return $ok
}

stage() {
    local tar="${1:-}" token="" hash
    [ -f "$tar" ] || die "tar を指定してください: vm_deploy.sh stage /tmp/aircon.tar"
    sudo test -f "$APP/.env" || die "$APP に .env がありません（APP_DIR で場所を指定できます）"
    sudo test -f "$APP/data/layout.json" || die "$APP に data/layout.json がありません"
    hash="$(source_hash)"
    sudo rm -rf "$NEXT"
    mkdir "$NEXT"
    tar -xf "$tar" -C "$NEXT"
    [ -f "$NEXT/src/adapters/homeassistant/client.py" ] || die "HA 経由の版ではありません"
    sudo install -m 600 "$APP/.env" "$NEXT/.env"
    sudo cp -a "$APP/data/." "$NEXT/data/"   # リポジトリの見本の layout.json を、本番のもので上書きする
    if ! sudo grep -Eq '^HA_TOKEN=[[:space:]]*[^[:space:]]' "$NEXT/.env"; then
        read -rsp 'HA_TOKEN（VM 用ユーザーの長期アクセストークン。表示されません）: ' token; echo
        [ -n "$token" ] || die "HA_TOKEN が空です"
    fi
    # トークンは引数にせず標準入力で渡す（ps に出さない）
    printf '%s' "$token" | sudo python3 "$NEXT/deploy/vm_config.py" "$NEXT" "$HA_URL" "$SUMMARY_HOST" "$SUMMARY_PORT"
    (cd "$NEXT" && sudo docker compose -p aircon-next build)
    [ "$(source_hash)" = "$hash" ] || die "組み立ての間に .env か layout.json が変わりました。もう一度 stage を行ってください"
    echo "$hash" > "$NEXT/.stage-source"       # 最後に書く。これが無い .next は switch しない
    echo "組み立て完了: $NEXT（動いている版はそのまま）。次は check"
}

same_source() { [ "$(source_hash)" = "$(cat "$NEXT/.stage-source")" ] || die "stage の後に今の版の .env か layout.json が変わりました。stage からやり直してください"; }

check() {
    [ -f "$NEXT/.stage-source" ] || die "先に stage を行ってください"
    same_source
    [ "$(timedatectl show -p NTPSynchronized --value)" = yes ] || die "VM の時刻が同期していません"
    tailscale ip -4 | grep -qxF "$SUMMARY_HOST" || die "VM の Tailscale のアドレスが $SUMMARY_HOST ではありません"
    curl -fsS -o /dev/null --max-time 10 "$HA_URL/" || die "HA に届きません: $HA_URL"
    local out
    out="$(next_cli status)" || die "状態を読めませんでした"
    printf '%s' "$out" | python3 "$NEXT/deploy/vm_config.py" --report "$NEXT/deploy/ha_entities.json" || die "読めていない機器があります"
}

wait_for() { # <回数> <コマンド...>  4 秒おきに試す
    local i n="$1"; shift
    for i in $(seq 1 "$n"); do "$@" && return 0; sleep 4; done
    return 1
}
summary() { curl -fsS --max-time 5 "$SUMMARY_URL" 2>/dev/null; }
listening() { summary >/dev/null; }
healthy() { local body; body="$(summary)" || return 1; printf '%s' "$body" | python3 "$APP/deploy/vm_config.py" --summary "$APP/deploy/ha_entities.json" >/dev/null; }
web_ui() { running && curl -fsS -o /dev/null --max-time 5 http://127.0.0.1:8000/ 2>/dev/null; }

switch() {
    check
    echo "入れ替えます。起動の直後から自動制御がエアコンを操作します。"
    local old=""
    same_source
    sudo rm -rf "$PREV" "$MARK"              # 古い .prev と、次に付ける PREV_IMAGE を取り違えない
    if exists; then
        old="$(sudo docker inspect -f '{{.Image}}' "$NAME")"
        sudo docker tag "$old" "$PREV_IMAGE"
    elif [ -f "$APP/docker-compose.yml" ]; then
        sudo docker tag "$IMAGE" "$PREV_IMAGE" || die "戻すためのイメージ $IMAGE がありません。今の版を一度起動してから行ってください"
    fi
    [ ! -f "$APP/docker-compose.yml" ] || touch "$MARK"
    stop_app || { [ -z "$old" ] || sudo docker start "$NAME" || true; rm -f "$MARK"; die "今の版を止められませんでした"; }
    if ! { carry_data "$APP" "$NEXT" && mv "$APP" "$PREV" && rm -f "$MARK" && mv "$NEXT" "$APP" && up "$NEXT_IMAGE" && wait_for 30 listening; }; then
        echo "新しい版が起動しないので、前の版に戻します（原因は $APP.failed と $LOG）" >&2
        rollback
        exit 1
    fi
    local rc=0
    if wait_for 60 healthy; then
        echo "起動し、自動制御の周期と3台の読み取りを確かめました。"
    elif ! running || ! wait_for 5 listening; then
        echo "新しい版が起動の後に止まったので、前の版に戻します（原因は $APP.failed と $LOG）" >&2
        rollback
        exit 1
    else
        echo "起動しましたが、読めていない機器があるか、周期が回っていません。下の要約を見て、戻すなら rollback:" >&2
        rc=1
    fi
    summary | python3 "$APP/deploy/vm_config.py" --summary "$APP/deploy/ha_entities.json" || rc=1
    echo "前の版は $PREV にあります"
    return $rc
}

# どの段階で止まっていても、前の版がある形に直してから起動する
rollback() {
    if [ -d "$PREV" ]; then
        stop_app || die "動いている版を止められません。何も動かしていません"
        if [ -d "$APP" ]; then
            carry_data "$APP" "$PREV" || true
            sudo rm -rf "$APP.failed"
            mv "$APP" "$APP.failed"
        fi
        touch "$MARK"
        mv "$PREV" "$APP"
    else
        # switch がフォルダを動かす前か、rollback がフォルダを戻した後に止まった: 前の版が $APP にある
        [ -f "$MARK" ] && [ -d "$APP" ] && ! running || die "戻す先 $PREV がありません（動いている版はそのまま）"
        stop_app || die "止まったコンテナを消せません"
    fi
    if [ ! -f "$APP/docker-compose.yml" ]; then
        rm -f "$MARK"
        echo "前の版はありません（初回の配備）。設定だけを $APP に戻しました"
        return 0
    fi
    up "$PREV_IMAGE"
    wait_for 15 web_ui || die "前の版を起動しましたが、画面（8000 番）が応答しません。sudo docker logs $NAME で確かめてください"
    rm -f "$MARK"
    echo "前の版を起動しました"
}

# SSH が切れても止まらないよう、端末から切り離して動かし、記録を追いかけて表示する
detached() {
    local from
    echo "=== $(date -Is) $1" >> "$LOG"
    from="$(wc -l < "$LOG")"
    APP_DIR="$APP" HA_URL="$HA_URL" SUMMARY_HOST="$SUMMARY_HOST" setsid -w bash "$0" "_$1" >>"$LOG" 2>&1 9>&- </dev/null &
    local pid=$!
    flock -u 9
    tail -n "+$((from + 1))" -f --pid="$pid" "$LOG" || true
    wait "$pid"
}

cleanup_ipsec() {
    local rule rules saved=""
    sudo systemctl disable --now strongswan 2>/dev/null || true
    sudo rm -f /etc/swanctl/conf.d/home.conf
    sudo DEBIAN_FRONTEND=noninteractive apt-get -y -q purge strongswan-swanctl charon-systemd
    for rule in "-p udp -m udp --dport 500 -j ACCEPT" "-p udp -m udp --dport 4500 -j ACCEPT" "-p esp -j ACCEPT"; do
        # shellcheck disable=SC2086
        while sudo iptables -w 5 -S INPUT | grep -qxF -- "-A INPUT $rule"; do sudo iptables -w 5 -D INPUT $rule; done
        # 起動時に読む側。netfilter-persistent save だと Docker・Tailscale の規則まで固定されるので、3行だけを消す
        [ ! -f /etc/iptables/rules.v4 ] || sudo sed -i "/^-A INPUT $rule\$/d" /etc/iptables/rules.v4
    done
    rules="$(sudo iptables -w 5 -S INPUT)" || die "iptables を確かめられません"
    [ ! -f /etc/iptables/rules.v4 ] || saved="$(sudo cat /etc/iptables/rules.v4)" || die "rules.v4 を読めません"
    printf '残っている INPUT の規則:\n%s\n' "$rules"
    if grep -E -- '^-A INPUT .*(--dport (500|4500)|-p esp) .*ACCEPT' <<<"$rules"$'\n'"$saved"; then
        die "IKE・ESP の許可が残っています（上の行）"
    fi
}

case "${1:-}" in stage | check | eval | switch | rollback | cleanup-ipsec | _switch | _rollback) ;; *) sed -n '2,9p' "$0"; exit 2 ;; esac
exec 9>"$APP.lock"
flock -w 10 9 || die "別の配備の操作が動いています"
case "$1" in
    stage) shift; stage "$@" ;;
    check) check ;;
    eval) [ -f "$NEXT/.stage-source" ] || die "先に stage を行ってください"; same_source; next_cli eval ;;
    switch | rollback) detached "$1" ;;
    _switch) switch ;;
    _rollback) rollback ;;
    cleanup-ipsec) cleanup_ipsec ;;
esac
