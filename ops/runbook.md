# 運用 runbook — セットアップ・復旧・secrets・X 連携(plan #22 から拡張)

設計正本: [../docs/design/05-ops-runtime.md](../docs/design/05-ops-runtime.md)(構成の理由は設計側)。
本書は手を動かす手順のみ。時刻の前提: システムのタイムゾーンが JST であること。

節の番号はコードのメッセージが参照しているので変えない。

- §1〜§5: launchd のセットアップ(plist の生成、bootstrap、スリープ対策、Full Disk Access、確認)
- §6: 配信時刻の変更
- §7: バックアップと復旧
- §8: secrets のローテーション
- §9〜§10: X OAuth 2.0 のセットアップと興味シグナルの取り込み
- §11: 深掘りカードへの質問への返事(既存のインストールの更新を含む)
- §12: ソースの見直し(週 1 回の健康診断を受けて止める・URL を直す)
- §13: 深掘りノートのレビュー(別系統の AI が見る。既定は off)
- §14: Codex が失敗したときの予備(Claude API でやり直す。既定は off)
- §15: 配信の記帳に失敗したとき(届いた 1 通を台帳に入れてから再走する)
- §16: 配信が日をまたいで届かなかったとき(日付を指定して送り直す)
- §17: 分析の確かめ(Codex の記事の分析を Claude API が確かめて直す。既定は off)
- §19: 処理できなかった操作の通知を受けたとき
- §22: 朝バッチが起動で落ちたと知らされたとき

## 前提

- `~/.config/intel/config.toml` と関心プロファイル、`.env`(chmod 600)が配置済み(`intel doctor` #1〜2 が PASS。#1 はプロファイルの欠落と front matter の不正も検査する)
- 手動の `intel run` / `intel poll` が動くこと(先に動作確認してから無人化する)
- launchd の poller が動いている間に手動で `intel poll` を起動すると、「別の poller が実行中」を stderr に出して終了する。手動で動作確認するときは、先に launchd の poller を止める。
- codex CLI が入り、`codex login` が済んでいること(`intel doctor` #6 が PASS)。配布の形・確かめた版・
  更新の手順は §1 の末尾

## 1. plist の生成(プレースホルダ置換)

先に、launchd のジョブが使う codex を、普段使いの codex と別の場所に、確かめた版で入れる(GH#796)。同じ場所にすると、
普段使いの codex を更新したときに、隔離を確かめていない版が無人のジョブで動く。認証は `codex login` の結果を共用する。
すでに plist を入れてある Mac を切り替えるときも、この節を最初から行い、最後に morning と poller を入れ直す(§11 の 2)。

```sh
npm install -g --prefix "${HOME}/.local/share/intel-codex" @openai/codex@0.177.4 \
  && [ "$("${HOME}/.local/share/intel-codex/bin/codex" --version)" = "codex-cli 0.177.4" ] \
  && echo "ジョブ用の codex を入れた"
```

「ジョブ用の codex を入れた」と出なければ、先へ進まない。前に入れた版が残っていると、次の手順はその版で通ってしまう。

`ops/launchd/*.plist` の `__PLACEHOLDER__` を実環境の値に置換し、一時ディレクトリで
lint を通してから `~/Library/LaunchAgents/` へ**コピー**する(symlink は macOS が
無視することがあるため不可。lint 前に設置すると壊れた plist が残るため tmp を経由)。
コピー先が無ければ作る。途中で失敗したらそこで止まるので、失敗したまま §2 に進まない。

下の手順が行うことは次のとおり。

- 朝バッチの analyze と、poller が起動する `intel answer`(深掘りカードへの質問への返事。GH#126)は、codex を
  subprocess で起動する。launchd の PATH に codex の dir が無いと、全チャンクが「codex not found」で degraded になる(#72)。
  そのため、上で入れた codex の dir を、両方の plist の `__CODEX_DIR__` に入れる。
- npm 版の codex は先頭行が `#!/usr/bin/env node` の script で、起動に node が要る(配布の形はこの節の末尾)。node が
  codex と別の dir にあると launchd の PATH では起動できないので、そのときは node の dir も `:` でつないで入れる(GH#221)。
- sed で置換するため、パスに sed か XML のメタ文字を含む環境は対象外。先に検知して止める。
- launchd は exec の前に stdout と stderr を開くので、ログの置き場を先に作る。コピー先の `~/Library/LaunchAgents` も
  作る。新しい Mac や新しいユーザーでは、ほかのアプリが作るまで無い(GH#220)。
- 生成した PATH だけで codex を起動できることを確かめる(launchd は plist の PATH と HOME で起動する)。node が
  見つからないなどの失敗を、無人の実行より前に見つける(GH#221)。
- 生成した PATH で、選んだ codex(と npm 版なら node)に解決されることを確かめる。uv の dir など PATH の前の側に
  別の版の codex があると、起動できても違う版が動く(GH#347)。

リポジトリの root で:

```sh
UV_BIN="$(command -v uv)"
[ -n "$UV_BIN" ] || { echo "uv が見つからない(PATH を確認)"; exit 1; }
CODEX_BIN="${HOME}/.local/share/intel-codex/bin/codex"
[ -x "$CODEX_BIN" ] || { echo "ジョブ用の codex が無い(この節の最初の手順で入れる)"; exit 1; }
CODEX_PATH_DIRS="$(dirname "${CODEX_BIN}")"
NODE_BIN=""
if head -n 1 "${CODEX_BIN}" | grep -q '^#!.*node'; then
  NODE_BIN="$(command -v node)"
  [ -n "$NODE_BIN" ] || { echo "node が見つからない(npm 版の codex は Node.js が要る)"; exit 1; }
  [ "$(dirname "${NODE_BIN}")" = "${CODEX_PATH_DIRS}" ] \
    || CODEX_PATH_DIRS="${CODEX_PATH_DIRS}:$(dirname "${NODE_BIN}")"
fi
case "${UV_BIN}${CODEX_BIN}${NODE_BIN}$(pwd)${HOME}" in
  (*[\|\&\<\>]*) echo "パスに | & < > を含む環境は本手順のsed置換が壊れるため非対応"; exit 1;;
esac
mkdir -p "${HOME}/.local/state/intel/logs"
mkdir -p "${HOME}/Library/LaunchAgents" || exit 1
TMP_DIR="$(mktemp -d)"
for name in com.intel.morning com.intel.poller; do
  sed -e "s|__UV_BIN__|${UV_BIN}|g" \
      -e "s|__UV_DIR__|$(dirname "${UV_BIN}")|g" \
      -e "s|__CODEX_DIR__|${CODEX_PATH_DIRS}|g" \
      -e "s|__REPO_DIR__|$(pwd)|g" \
      -e "s|__HOME__|${HOME}|g" \
      "ops/launchd/${name}.plist" > "${TMP_DIR}/${name}.plist"
  plutil -lint "${TMP_DIR}/${name}.plist" || exit 1
  GEN_PATH="$(plutil -extract EnvironmentVariables.PATH raw -o - "${TMP_DIR}/${name}.plist")" || exit 1
  env -i PATH="${GEN_PATH}" HOME="${HOME}" codex --version >/dev/null \
    || { echo "${name}: 生成した PATH で codex を起動できない(codex と node の dir を確認)"; exit 1; }
  [ "$(env -i PATH="${GEN_PATH}" /bin/sh -c 'command -v codex')" = "${CODEX_BIN}" ] \
    || { echo "${name}: 生成した PATH の codex が ${CODEX_BIN} でない(PATH の前の側の別の版を確認)"; exit 1; }
  [ -z "${NODE_BIN}" ] || [ "$(env -i PATH="${GEN_PATH}" /bin/sh -c 'command -v node')" = "${NODE_BIN}" ] \
    || { echo "${name}: 生成した PATH の node が ${NODE_BIN} でない(PATH の前の側の別の版を確認)"; exit 1; }
  cp "${TMP_DIR}/${name}.plist" "${HOME}/Library/LaunchAgents/${name}.plist" || exit 1
done
rm -rf "${TMP_DIR}"
```

**Codex CLI の配布の形と版**(GH#221・GH#222):

- 対応する配布の形は 2 つ。npm の `@openai/codex`(`codex` は node で動く script なので Node.js が要る)と、
  Node.js の要らない単体の実行ファイル。plist を作る手順は `codex` の先頭行で見分け、npm 版のときだけ node の dir も
  PATH に入れる。ジョブ用の codex の入れ方と版の上げ方は、npm 版だけを書く(単体の実行ファイルでは試していない)。
- 動作と隔離(`intel doctor` #6)を確かめた版は `codex-cli 0.177.4`(`codex --version` の表示。
  2026-12-18 に、launchd に入れた plist の PATH の下で #6 が PASS)。
- 対応の範囲: 実装は `--strict-config`・permission profile のキー・`--disable` で外す feature 名に頼る
  (設計 00 §5)。これを受け付けない版(古い版や、feature 名を変えた新しい版)では codex が起動の時点で
  エラーで止まり、doctor #6 が FAIL する(起動引数が黙って無視されることはない)。例外の型は codex の stderr の
  書き出しで決まり、決まった書き出し(`Error: Unknown feature flag` など)なら `LLMUnavailableError`、
  それ以外は `LLMError` になる。例外とログには stderr の中身を載せず、当たった書き出しか終了コードだけが出る
  (`codex の起動設定エラー(Error: Unknown feature flag)`・`codex 非0終了(1)`。GH#202)。
  確かめたのは上の版だけなので、ほかの版は下の手順で doctor #6 を通してから使う。
- npm 版の codex は、plist の PATH に入れた dir の node で動く。node の置き場が変わったら、上の手順で plist を
  作り直し、morning と poller の両方を入れ直す(§11 の 2)。
- 手で動かす `intel run` や `intel doctor` は、その shell の PATH の codex(普段使いのもの)を使う。ジョブと同じ codex を
  使うときは、`PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor` のように、PATH の先頭に置く。

**Codex CLI を更新するとき**(無人運用へ反映する前に doctor #6 を通す):

1. モデルから見える道具の名前を、今の版で控える。続けて新しい版を一時的な場所に入れ、PATH の先頭に置いて doctor を
   走らせる:
   ```sh
   PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run python -m scripts.codex_tools_probe
   CODEX_TRY="$(mktemp -d)" \
     && npm install -g --prefix "${CODEX_TRY}" @openai/codex@<新しい版> \
     && [ "$("${CODEX_TRY}/bin/codex" --version)" = "codex-cli <新しい版>" ] \
     && PATH="${CODEX_TRY}/bin:${PATH}" uv run intel doctor
   ```
   doctor が動かなければ、新しい版を入れるところで失敗している。直してからやり直す。
   #6 が PASS になることを見る。FAIL なら更新しない(launchd のジョブは今の版のまま動き続ける)。#8 は、
   launchd の codex と版が違うので WARN になる。手順 3 の後に消える。
   #6 が機能の名前を挙げて WARN になったら、更新の前に `app/analysis/llm.py` を直す。版や機能の一覧を取得できない
   WARN なら、更新せずに原因を調べ、もう一度 doctor を走らせる。
   - 「外すかを決めていない機能」は、要らない道具を足すものを `_DISABLED_FEATURES` に、ほかを `_KEPT_FEATURES` に加える。
   - 「外す指定が効かなくなった機能」は、`_DISABLED_FEATURES` から名前を消す。同じ道具を足す別の名前の機能が
     新しい版の一覧に無いかを見て、あればその名前を `_DISABLED_FEATURES` に加える。一覧は、
     自分の設定を読ませずに次で出す:
     ```sh
     mkdir -p "${CODEX_TRY}/home" && HOME="${CODEX_TRY}/home" CODEX_HOME="${CODEX_TRY}/home" "${CODEX_TRY}/bin/codex" features list
     ```

   最後に、新しい版でもう一度確かめ、道具の名前を上の控えと比べてから、一時的な場所を消す:
   ```sh
   PATH="${CODEX_TRY}/bin:${PATH}" uv run intel doctor
   PATH="${CODEX_TRY}/bin:${PATH}" uv run python -m scripts.codex_tools_probe
   rm -rf "${CODEX_TRY}"
   ```
   #6 が PASS にならないときと、外へ届く道具や実行する道具が増えているときは、更新しない。
2. PASS したら、ジョブ用の場所に入れる。launchd のジョブは、入れた時点から新しい版で動く。朝バッチ(06:30 から
   終わるまで)の間は避ける。手順 1 で `_DISABLED_FEATURES` を直したときは、その code の反映と続けて行う(今の版は、
   知らない名前を外す指定で起動できない):
   ```sh
   npm install -g --prefix "${HOME}/.local/share/intel-codex" @openai/codex@<新しい版> \
     && [ "$("${HOME}/.local/share/intel-codex/bin/codex" --version)" = "codex-cli <新しい版>" ] \
     && PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor
   ```
3. doctor が動き、#6 が PASS になり、#8 に「codex が違う」も「codex を起動できない」も出ないことを見る。doctor が
   動かなかったら、入れるところで失敗している。どれかを満たさなければ、この節の最初の手順で、
   確かめた版に戻す。手順 2 で code も反映していたら、code も反映の前の commit に戻し、前の版と前の code で #6 が PASS に
   なることを見る(片方だけを戻すと、起動できないことがある)。
4. この節の「確かめた版」と最初の手順の版、README の「必要なもの」の版、`app/analysis/llm.py` の `_KEPT_FEATURES` の
   コメントの版を、新しい版に書き換える。

**doctor #8 が「codex が違う」か「codex を起動できない」を出したら**(GH#794):

launchd のジョブが使う codex は、doctor の #6 が確かめた codex と版が違うか、起動できない。#6 は、doctor を動かした
shell の PATH の codex を確かめるので、普段使いの codex だけを更新したときにも出る。ジョブ用の codex で確かめ直す。

```sh
PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor
```

- #6 が PASS になり、「codex が違う」も「codex を起動できない」も出なければ、ジョブの codex は確かめた版のまま。
  直すものは無い。
- まだ出るときは、plist の PATH がジョブ用の codex か node を指していない。この節の手順で plist を作り直し、morning と
  poller の両方を入れ直す(§11 の 2)。

## 2. bootstrap(ロード)

```sh
launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.morning.plist"
launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.poller.plist"
launchctl print "gui/$(id -u)/com.intel.morning" | head -5
launchctl print "gui/$(id -u)/com.intel.poller" | head -5
```

`launchctl print` の 2 行は、`state` の確認に使う。

アンロード(停止・設定変更時):

```sh
launchctl bootout "gui/$(id -u)/com.intel.morning"
launchctl bootout "gui/$(id -u)/com.intel.poller"
```

## 3. スリープ対策(pmset wake)

`StartCalendarInterval` はスリープ中スキップされるため、朝バッチ(06:30)の5分前に wake を予約する:

```sh
sudo pmset repeat wakeorpoweron MTWRFSU 06:25:00
pmset -g sched
```

2 行目の出力で、予約できたことを確かめる。

## 4. Full Disk Access(FDA)の付与

launchd 背景ジョブからの Obsidian Vault 書き込みが TCC で止まるため、`uv` の**実体バイナリ**に
FDA を付与する:

1. `readlink -f "$(command -v uv)"` で実体パスを確認する(symlink 先が実体)。
2. システム設定 → プライバシーとセキュリティ → フルディスクアクセス → `+` で
   上記バイナリを追加して有効化する(Finder で `Cmd+Shift+G` → パス貼り付け)。
3. 付与確認は `intel doctor`(#7 Vault 書込テスト)で行う。

## 5. セットアップ後の確認

1. `PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor` — #8(launchd 2ジョブ)が PASS になる。FAIL/WARN が残る項目を解消する。
2. 受信デーモン: Telegram でボタン付きメッセージに反応し、`✓` が付くこと。
3. **翌朝の無人配信**: 朝バッチ後にダイジェストが Telegram に届き、
   `~/.local/state/intel/logs/morning.log` に当日 run の JSON 行があること
   (これが plan #22 の完了判定。届かない場合は watchdog 通知 → 手動 `intel run`。日をまたいだら §16)。
   分析の障害(codex が起動できない・ログイン切れ、関心プロファイルが読めない、本文抽出の段が落ちたなど)で
   載せる記事が無かった日は、
   空のダイジェストを送らず、朝バッチ失敗通知に「分析の障害で今日のダイジェストを作れませんでした」と出る。
   原因を直してから今日のうちに `uv run intel run` で再走すれば届く(日をまたいだら、その記事は翌朝の
   ダイジェストの候補になる。GH#191)。
   朝バッチの失敗通知は、その日に初めて失敗した段がある再走で追加して届く。
   追加の通知には、今回失敗した段の一覧と新しい段が載る。同じ段だけの再走では追加されない。
   配信の段が失敗した通知には、日をまたいで送るための `intel deliver --date` の日付も載る。

## 6. 配信時刻の変更(宿題 H5 の確定時)

1. 雛形 `ops/launchd/com.intel.morning.plist` の `StartCalendarInterval`(Hour/Minute)を配信時刻の30分前に変更。
   `~/Library/LaunchAgents/` に配置済みの plist は直さない(手順 4 の §1 の再生成で雛形から上書きされ、元の時刻に戻る)。
   雛形の時刻は `tests/test_ops.py`(`test_morning_plist_contract`)が固定し、設計 05 §1・本書 §3・README にも書いてあるので、同じ変更で合わせる。
2. `sudo pmset repeat wakeorpoweron MTWRFSU <バッチ5分前>` を再設定。
3. `config.toml` の `[telegram] watchdog_time` を配信時刻+15分に変更。
4. §2 の bootout → §1 の再生成 → bootstrap で反映(poller も入れ直す。`watchdog_time` は poller が起動時に読むため)。

## 7. バックアップと復旧(設計 05 §5 / plan #23)

バックアップは朝バッチ末尾(backup 段)で自動作成される:
`~/Backups/intel/intel-YYYYMMDD.tar.gz`(chmod 600・日次14世代。置き場は
`config.toml` の `[storage] backup_dir` で変更可)。
別の DB を使うときは、バックアップの置き場も DB ごとに分ける。
`db_path` を変えても、未設定の `backup_dir` は常に `~/Backups/intel/` なので、試験用の設定では `backup_dir` も別に設定する。

**セットアップ時の確認(1回)**:

- `~/Backups/` が iCloud 等のクラウド同期対象外であることを確認する
  (secrets 入り tar.gz を同期経路に流さない。設計 05 §5)。
- 手動で `uv run intel run` を1回流し、`intel doctor` #10 が PASS になること。PASS には最新世代の gzip・tar を読めること、`intel.db` があり、整合性の検査に通ることも含む。
- 次の朝の実行が終わったら次を動かし、今朝の時刻が出ること。UTC なので、日付は前日になる。何も出なければ、
  記録ができていない。watchdog は、記録ができてからバックアップの停止を知らせる(GH#751)。doctor #10 は
  世代のファイルだけを見るので、記録が無くても PASS になる。`[storage].db_path` を設定していれば、`db=` の
  値をその path に替える。

  ```sh
  db=~/.local/share/intel/intel.db && [ -f "$db" ] && sqlite3 -init /dev/null "$db" "SELECT value FROM telegram_state WHERE key = 'backup_last_ok_at';"
  ```

**バックアップが止まったと知らされたとき**(GH#751):

watchdog の「バックアップが止まっています」は、最後の成功から 48 時間を超えたことを示す。backup は朝バッチの
最後の段なので、その前で朝バッチが止まっても出る。ダイジェストが届いていても、深掘りや期限切れの本文の削除が
抜けていることがある。

1. `ls -l ~/Backups/intel/` と `uv run intel doctor` の #10 で、最新の世代を見る。
2. 朝バッチがどこで終わったかを見る。`run 完了` の行が無い朝は、その前で process ごと止まっている。最後の行の
   `stage` が、止まった段の手掛かりになる。強制終了や再起動では、`morning-launchd.log` にも何も残らないことがある。

   ```sh
   grep -hE '"stage": "backup"|"msg": "run 完了"|"level": "ERROR"' ~/.local/state/intel/logs/morning.log* | sort | tail -n 20
   tail -n 5 ~/.local/state/intel/logs/morning.log
   tail -n 40 ~/.local/state/intel/logs/morning-launchd.log
   ```

3. 原因を直して `uv run intel run` で再走する。同じ日の再走は、届いたダイジェストを送り直さない。
4. 次の朝の watchdog に、この行が出ないことを見る。

新しい世代ができているのに出るときは、`morning.log` の「バックアップが成功した時刻を残せない」を探す。
下の手順で古い世代から復旧した直後も、DB に入っている時刻が古いので、次のバックアップが成功するまで出ることがある。

**復旧手順**(リハーサルを1回実施すること):

各手順を順に、同じ端末へ貼る(前の手順の変数を使う)。手順 0 と 3 の一覧に対象が出たら、消えるまで次へ進まない。

#### 手順 0. 書き込みプロセスを止める

復旧中の DB への書き込みを防ぐ。`bootout` の成否だけで止まったと扱わず、下の (a) と (b) で何も出なくなるまで先へ進まない。

```sh
launchctl bootout "gui/$(id -u)/com.intel.morning" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.intel.poller" 2>/dev/null || true
```

(a) 2 ジョブが外れたこと。`launchctl print` が「見つからない」(exit 113)で終わるときだけ、外れたとみなす。何か出たら
(exit 0 はまだロードされている、ほかの exit は確かめられない)、`bootout` をやり直すか原因を調べる。poller が残ると、
KeepAlive で起動し直す。

```sh
for job in com.intel.morning com.intel.poller; do
  err="$(launchctl print "gui/$(id -u)/${job}" 2>&1 >/dev/null)"; rc=$?
  [ "${rc}" -eq 113 ] || echo "${job}: 外れたと確かめられない(exit ${rc}) ${err}"
done
```

(b) intel のプロセスが残っていないこと。poller が起動した `intel answer`(`python -m app.cli answer`)は別セッションで
動くので、poller を止めても終わらずに残りうる(設計 05 §1.2)。手で起動した intel コマンド(`uv run intel …` の uv が環境を
整えている間も含む)も、`bootout` では止まらない。一覧が出たら終わるのを待ち、もう一度実行する。返事を作っている
answer は、LLM の待ちで数分以上かかることがある。

```sh
pgrep -fl 'app\.cli|(^|[ /])intel( |$)'
```

#### アーカイブを展開して確かめる

`[storage].backup_dir` を設定していれば、`BACKUP_DIR` の値を書き換える。一覧から、復旧する日付を選ぶ。

```sh
BACKUP_DIR="${HOME}/Backups/intel"
ls "${BACKUP_DIR}"/intel-*.tar.gz
```

`<日付>` を、選んだ日付に書き換えて展開する。

```sh
RESTORE_OK=
RESTORE_PLACED=
RESTORE_UNPACKED=
if RESTORE_DIR="$(mktemp -d)"; then
  if tar -xzf "${BACKUP_DIR}/intel-<日付>.tar.gz" -C "${RESTORE_DIR}"; then
    RESTORE_UNPACKED=1
  else
    echo "復旧を停止: アーカイブを展開できません"
  fi
else
  echo "復旧を停止: 展開先を作れません"
fi
```

展開した DB を、設定類や既存の DB に触れる前に確かめる。

```sh
if [ "${RESTORE_UNPACKED}" = 1 ]; then
  if [ ! -f "${RESTORE_DIR}/intel.db" ]; then
    echo "復旧を停止: 展開先に intel.db がありません"
  elif integrity="$(cd "${RESTORE_DIR}" && sqlite3 -init /dev/null -noheader -list 'file:intel.db?mode=ro&immutable=1' 'PRAGMA integrity_check;')"; then
    if [ "${integrity}" = "ok" ]; then
      RESTORE_OK=1
    else
      echo "復旧を停止: 展開した DB の整合性確認が ok ではありません"
    fi
  else
    echo "復旧を停止: 展開した DB の整合性を確認できません"
  fi
else
  echo "復旧を停止: 展開できていないため DB を確認しません"
fi
```

#### 手順 1. 設定類を配置する

必要な場合だけ行う。`.env` は chmod 600 を保つ。

```sh
if [ "${RESTORE_OK}" = 1 ]; then
  if ! mkdir -p "${HOME}/.config/intel"; then
    echo "復旧を停止: 設定類の配置先を作れません"
    RESTORE_OK=
  elif ! cp -a "${RESTORE_DIR}/config/." "${HOME}/.config/intel/"; then
    echo "復旧を停止: 設定類を配置できません"
    RESTORE_OK=
  elif ! chmod 600 "${HOME}/.config/intel/.env"; then
    echo "復旧を停止: .env の権限を設定できません"
    RESTORE_OK=
  fi
else
  echo "復旧を停止: 展開した DB の確認が済んでいません"
fi
```

#### 手順 1b. 関心プロファイルを配置する

アーカイブに `profile/` があるときだけ行う。関心プロファイルを設定ディレクトリの外に置いていた場合にできる(GH#199)。
置かないと、分析・深掘り・返事が止まる(設計 05 §5)。先に、中のファイルの名前を見る。

```sh
if [ "${RESTORE_OK}" = 1 ] && [ -d "${RESTORE_DIR}/profile" ]; then
  if ! ls "${RESTORE_DIR}/profile/"; then
    echo "復旧を停止: profile を確認できません"
    RESTORE_OK=
  fi
fi
```

`<ファイル名>` を、上で出た名前に書き換える。置く場所は、展開した `config.toml` の `[analysis].profile_path` が指す場所。
未設定なら設定ディレクトリの `interest-profile.md` で、設定していれば `PROFILE_PATH` も書き換える。

- 相対パスなら、intel を動かすディレクトリ(launchd の WorkingDirectory = repo)からのパスなので、絶対パスに直して書く。
- その場所が symlink なら、リンクの先へ置くか、リンクをこのファイルで置き換える。

```sh
PROFILE_PATH="${HOME}/.config/intel/interest-profile.md"
if [ "${RESTORE_OK}" = 1 ] && [ -d "${RESTORE_DIR}/profile" ]; then
  if ! mkdir -p "$(dirname -- "${PROFILE_PATH}")"; then
    echo "復旧を停止: profile の配置先を作れません"
    RESTORE_OK=
  elif ! cp -p "${RESTORE_DIR}/profile/<ファイル名>" "${PROFILE_PATH}"; then
    echo "復旧を停止: profile を配置できません"
    RESTORE_OK=
  fi
fi
```

#### 手順 2. 復旧先の DB のパスを決める

`config.toml` の `[storage].db_path` を設定していれば、`DB_PATH` をその値に書き換える。未設定なら、既定の値のままでよい。

```sh
DB_PATH="${HOME}/.local/share/intel/intel.db"
```

#### 手順 3. DB を開いているプロセスが無いことを確かめる

補助の確認。手順 0 の (b) に出ない sqlite3 なども含む。一覧が出たら、閉じるか終わるのを待ってから、もう一度実行する。
何も出なくなってから次へ進む。

```sh
[ -f "${DB_PATH}" ] && lsof -- "${DB_PATH}"
```

#### 手順 4. 確かめた DB を配置する

古い WAL と SHM は、復元した本体と一緒に使わない。migration の印(`.migrate.incomplete`)も、残すと手順 5 で配置した DB の
`.bak` を取れないため、一緒に退避する。退避先は、復旧のたびに `<DB>.pre-restore.<日時>.<乱数>` の directory を新しく作る。
復旧をやり直しても前の退避は残り、いちばん古いものが、最初に復旧する前の DB になる。一式を
`<DB>.pre-restore.copying.<乱数>` へコピーし終えてから、その名前に変えて元のファイルを消す。`copying` の付いた退避は、
途中で止まった不完全なもの。元のファイルは残っているので、手順 0 からやり直せる。

```sh
if [ "${RESTORE_OK}" = 1 ]; then
  if mkdir -p "${DB_PATH%/*}" && RESTORE_COPYING="$(mktemp -d "${DB_PATH}.pre-restore.copying.XXXXXX")"; then
    for suffix in "" "-wal" "-shm" ".migrate.incomplete"; do
      if [ -f "${DB_PATH}${suffix}" ] && ! cp -p "${DB_PATH}${suffix}" "${RESTORE_COPYING}/"; then
        echo "復旧を停止: 既存 DB 一式を退避できません"
        RESTORE_OK=
        break
      fi
    done
    if [ "${RESTORE_OK}" = 1 ]; then
      if ! mv "${RESTORE_COPYING}" "${DB_PATH}.pre-restore.$(date +%Y%m%d-%H%M%S).${RESTORE_COPYING##*.}"; then
        echo "復旧を停止: 退避の名前を変えられません"
        RESTORE_OK=
      elif ! rm -f -- "${DB_PATH}" "${DB_PATH}-wal" "${DB_PATH}-shm" "${DB_PATH}.migrate.incomplete"; then
        echo "復旧を停止: 退避した既存 DB を取り除けません"
        RESTORE_OK=
      fi
    fi
    if [ "${RESTORE_OK}" = 1 ]; then
      if mv "${RESTORE_DIR}/intel.db" "${DB_PATH}"; then
        if chmod 700 "${DB_PATH%/*}" && chmod 600 "${DB_PATH}"; then
          RESTORE_PLACED=1
        else
          echo "復旧を停止: 配置した DB の権限を設定できません"
        fi
      else
        echo "復旧を停止: 展開した DB を配置できません"
      fi
    fi
  else
    echo "復旧を停止: DB の配置先か、既存 DB の退避先を作れません"
  fi
else
  echo "復旧を停止: 展開した DB の確認が済んでいません"
fi
```

#### 手順 5. 足りない migration を当てる

今のコードより古いバックアップには、後から足した migration が入っていない。検査だけの doctor(フラグなし)は migration を
当てず、未適用があると #3 が FAIL になる(README のセットアップの 5 と同じ)。`--cost` は migration を当て、当月コストを
表示するだけで、未適用が無ければ何も当てない。手順 4 で印も退避したので、配置した DB の適用前を隣の `.bak` に取る(設計 01 §10)。

```sh
if [ "${RESTORE_PLACED}" = 1 ] && [ -f "${DB_PATH}" ]; then
  if ! uv run intel doctor --cost; then
    echo "復旧を停止: doctor --cost が失敗しました"
    RESTORE_PLACED=
  fi
else
  echo "復旧を停止: DB が配置されていないため doctor --cost を実行しません"
fi
```

#### 手順 6. 健全性を確かめる

#3 が「適用済み」になること。

```sh
if [ "${RESTORE_PLACED}" = 1 ] && [ -f "${DB_PATH}" ]; then
  uv run intel doctor || echo "復旧を停止: doctor が失敗しました"
else
  echo "復旧を停止: doctor --cost が済んでいません"
fi
```

問題が無ければ、launchd を再 bootstrap する(§2)。別の日付でやり直すなら、手順 7 で展開先を消してから、
手順 0 へ戻る。

#### 手順 7. 展開したファイルを消す

展開先には `.env` と X の token が入っている。途中でやめるときも、同じ端末で消す。

```sh
if [ -n "${RESTORE_DIR}" ] && rm -rf -- "${RESTORE_DIR}"; then
  RESTORE_DIR=
else
  echo "展開先を消せていません: ${RESTORE_DIR}"
fi
```

#### 手順 8. 退避した DB を消す

次の朝バッチまで通り、前の DB から取り出すものが無いと決めたら消す。退避した DB には、期限を過ぎた X の投稿の本文も
残り、日次バックアップ後の掃除の対象にもならないので、長く置かない。`DB_PATH` は手順 2 と同じ値にする。
先に、消すものを見る。選ぶのは、手順 4 が作る名前の directory と、GH#792 より前の手順で退避した 4 つのファイルだけ。
zsh の `no matches found` は、手順 4 の退避が無いことを示す。

```sh
DB_PATH="${HOME}/.local/share/intel/intel.db"
saved_restores() {
  for saved in "${DB_PATH}.pre-restore" "${DB_PATH}-wal.pre-restore" \
    "${DB_PATH}-shm.pre-restore" "${DB_PATH}.migrate.incomplete.pre-restore"; do
    if [ -f "${saved}" ]; then "$@" "${saved}"; fi
  done
  for saved in "${DB_PATH}.pre-restore."*; do
    case "${saved#"${DB_PATH}.pre-restore."}" in
      copying.[A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9]|\
      [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9].[A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9])
        if [ -d "${saved}" ]; then "$@" "${saved}"; fi
        ;;
    esac
  done
}
saved_restores ls -ld
```

一覧のとおりでよければ、同じ端末で消す。

```sh
saved_restores rm -rf --
```

Obsidian Vault はバックアップ対象外。Daily / Items ノートの生成部分は DB から書き出せる(ただし通常の `intel run` の export が書くのは当日分と、まだ反映していない感想のある分だけで、過去分を一括では書き直さない)。DeepDive ノートの本文は、解説と調査なら DB にも残る。対訳が残るのは、X の投稿を除き、本文が日本語以外と決まった記事の分だけで、`[retention].cache_ttl_days`(既定 30 日)で消える。どれも、公開した後のノートを DB から書き直すコマンドは無い。日本語の記事の原文ノート、GH#762 より前に公開した調査、GH#762 より前で取り込んでいない解説(§23)、ノートに足した手書きのメモ・take は vault にしか無い。vault は別に保全する(設計 05 §5)。

### migration が途中で失敗したとき

起動が `MigrationError` で止まり、DB の隣に `<DB>.migrate.incomplete` が残る。
既定では `intel.db.migrate.incomplete`。
`<DB>.bak` は失敗した migration 群の最初の適用前の状態を保つ。
`<DB>.bak.retry` はその群を再試行したときだけある、再試行前の状態。
新しい群を始めるときに、前の群の `.bak.retry` は消える。

- 前へ進める: 未適用で失敗した SQL ファイルを直す。次の起動、または `uv run intel doctor --cost` で残りを適用する。適用済みのファイルは編集しない。成功すると印が消える。
- 元へ戻す: 上の復旧手順 0・2・3 に従い、DB に書くプロセスを止め、`DB_PATH` を決め、開いているプロセスが無いことを確認する。現在の DB と `-wal`・`-shm` を別の場所に退避する。`<DB>.bak` を DB の path へコピーして置き、印を消す。`.bak` は移動しない。古い WAL・SHM を復元した DB と一緒に使わない。再起動前に DB の整合性を確認する。

### 台帳がコードより先に進んだとき

起動が `台帳の <番号> は <ファイル名> だがファイルは None` の `MigrationError` で止まり、doctor の #3 が
「台帳の不整合」になる。DB に、今のコードに無い migration が適用されている。開発用の checkout からの
適用は止めている(設計 01 §10)ので、残る原因は次のどれか。

- 本番の checkout で branch を切り替えて動かした。
- merge した migration を revert した。
- GH#745 より古いコードの worktree や clone から動かした。
- launchd の plist が無い・使えない machine で、独立した clone から動かした。

同じ番号・同じファイル名・同じ中身の migration がすぐ main に入るなら、merge して pull すれば直る。
台帳が比べるのは番号とファイル名だけなので、適用した後に中身を直したものは、この方法で直さない。

戻すときは、次の順に、本番の checkout の同じシェルで行う。

1. 上の復旧手順 0・2・3 に従い、DB に書くプロセスを止め、`DB_PATH` を決め、DB を開いているプロセスが
   無いことを確かめる。
2. 今のコードに無い migration を出す。以降の `-init` などは、個人の `.sqliterc` で接続先や
   出力の形が変わらないようにするため。

   ```sh
   sqlite3 -init /dev/null -noheader -list "${DB_PATH}" 'SELECT filename FROM schema_migrations ORDER BY version;' | while read -r f; do
     [ -f "migrations/${f}" ] || echo "今のコードに無い: ${f}"
   done
   ```

3. 出た migration の中身で、戻し方を選ぶ。

   - 表・列・索引を足しただけなら、足したものと台帳の行を消す。適用した後に書いたほかのデータは残る。
     先に、今の DB のコピーを 1 回だけ取る。

     ```sh
     UNDO_READY=
     if [ -e "${DB_PATH}.before-undo" ]; then
       echo "中止: 前に取ったコピーがあります"
     elif sqlite3 -init /dev/null "${DB_PATH}" ".backup '${DB_PATH}.before-undo'"; then
       UNDO_READY=1
     else
       echo "中止: コピーを取れません"
     fi
     ```

     次に、`<足した表>` と `<番号>` を書き換えて消す。2 本以上あるときは、番号の大きい方から 1 本ずつ
     繰り返す。列は `ALTER TABLE <表> DROP COLUMN <列>`、索引は `DROP INDEX <索引>` で消す。

     ```sh
     [ "${UNDO_READY}" = 1 ] && sqlite3 -init /dev/null -bail "${DB_PATH}" "BEGIN IMMEDIATE; DROP TABLE <足した表>; DELETE FROM schema_migrations WHERE version = <番号>; COMMIT;"
     ```

   - 既にあった行や表を書き換えたなら、足したものを消しても元に戻らないので、適用前のコピーの `<DB>.bak` へ
     戻す。適用した後に書いたデータは失う。次で `ok` だけが出れば、`.bak` を使える。「今のコードに無い」が
     出たら使わない。

     ```sh
     sqlite3 -init /dev/null -noheader -list "file:${DB_PATH}.bak?mode=ro&immutable=1" 'PRAGMA integrity_check;'
     sqlite3 -init /dev/null -noheader -list "file:${DB_PATH}.bak?mode=ro&immutable=1" 'SELECT filename FROM schema_migrations ORDER BY version;' | while read -r f; do
       [ -f "migrations/${f}" ] || echo "今のコードに無い: ${f}"
     done
     ```

     使えるなら、上の「migration が途中で失敗したとき」の「元へ戻す」の手順で置く。`.bak` は、適用した後の
     日次バックアップが成功すると消える。無いときと使えないときは、適用前の日付のバックアップから復旧手順で戻す。

4. `uv run intel doctor --cost` で、戻した DB にまだ入っていない migration を適用する。無ければ何もしない。
5. `uv run intel doctor` の #3 が PASS になってから、launchd を再 bootstrap する(§2)。`.before-undo` は、
   動作を確かめ終わったら消す。

## 8. secrets ローテーション(設計 05 §6)

- X: Developer Portal で再発行 → `.env` 差し替え → `intel doctor`
  (朝バッチは毎回 `.env` を読むので入れ直しは要らない)
- Telegram: BotFather で revoke → 再発行 → `.env` 差し替え → `intel doctor` → poller を入れ直す
  (allowlist は chat_id 不変なので変更不要)。poller は起動時に token を読んで持ち続けるので、
  入れ直すまでは失効した token で再接続を繰り返し、受信・夜アンケート・watchdog が止まったままになる
  (doctor は `.env` の新しい token で PASS するので、これでは気づけない)。朝バッチと `intel answer` は
  毎回 `.env` を読むので入れ直しは要らない。
  ```sh
  launchctl bootout "gui/$(id -u)/com.intel.poller"
  launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.poller.plist"
  ```
  確認: §5 の 2 と同じく、Telegram でボタン付きメッセージに反応し、`✓` が付くこと。

## 9. X OAuth 2.0 セットアップ(S1 = GH#58・設計 02 §2)

ブックマーク/いいね取込(S1)に必要。ホームTL・検索(OAuth 1.0a の4キー)とは別の認証。

1. **X Developer Portal**: 対象アプリの User authentication settings で OAuth 2.0 を有効化
   - Type of App: **Native App(public client)を推奨**(client secret 不要)。
     Web App(confidential)にした場合のみ client secret を `.env` の
     `X_OAUTH2_CLIENT_SECRET` に置く(chmod 600)
   - App permissions: Read
   - Callback URI: `http://127.0.0.1:8791/callback`
     (config `[x_oauth2].callback_port` を変えた場合は合わせる。**完全一致必須**)
2. **config.toml** に Client ID を記入:
   ```toml
   [x_oauth2]
   client_id = "<OAuth 2.0 Client ID>"
   ```
3. **認可フローを実行**(ブラウザが開く → X で承認):
   ```sh
   uv run intel x-auth
   ```
   完了すると `~/.config/intel/x-oauth2-token.json`(chmod 600)が生成され、
   `@ユーザー名` が表示される。token は refresh で自動更新される(手編集しない)
4. **確認**: `uv run intel doctor` の #13(X OAuth2 token)が PASS
5. **再認可**: `intel x-auth` を再実行(refresh 失敗時も同様)。取込を続けたまま
   token を作り直すときはこちら
6. **無効化**(取込をやめる): 先に config.toml の `[x_signals].daily_read_cap` を 0 にする
   (§10 で再配分した枠は `[x].daily_read_cap` へ戻してよい。内訳合計は
   `combined_daily_read_cap` 以下のまま)。そのうえで X の設定 → アプリ連携から revoke し、
   token ファイルを削除する。cap が正のまま token を消すと、朝の x_signals 段が毎回失敗し、
   doctor #13 も FAIL になる(cap = 0 なら段ごと省かれ、#13 は SKIP。GH#346)。
   poller は §2 の手順で入れ直す。入れ直すまで、週 1 回の健康診断が前の設定で失敗を知らせる(GH#781)

## 10. X 興味シグナル取込の有効化(S1b = GH#58・設計 02 §2)

前提: §9(OAuth 2.0 セットアップ)が完了していること(`intel doctor` #13 = PASS)。

1. **予算の再配分**: 合算上限(165/日)の内側で取込枠を作る。例:
   ```toml
   [x]
   daily_read_cap = 115   # 130 から 15 を取込へ再配分
   [x_signals]
   daily_read_cap = 15
   ```
   (内訳合計 > combined_daily_read_cap は起動時 ConfigError)。
   poller は §2 の手順で入れ直す。入れ直すまで、週 1 回の健康診断が取り込みの失敗を知らせない(GH#781)
2. **cold start(任意・初回のみ)**: kind ごと直近 N 件(既定 100、指定範囲 5〜200)を種にする:
   ```sh
   uv run intel x-signals --backfill --limit 100
   ```
   `--backfill` なしの `--limit` はエラーで止まる。最悪コスト = 3 kind × N × 1 件の上限。
   1 件の上限は既定の単価で $0.044(ポストと expansions の includes。GH#386)。
   既定 100 で $13.2、上限 200 で $26.4(GH#608)。
   backfill は日次の取込の枠(`[x_signals].daily_read_cap`)と別枠で、同じ日の朝バッチも
   通常どおり日次の枠まで取り込む。その日の読取は backfill のぶんだけ増える(GH#178)
3. 以降は**朝バッチが毎日差分を自動取込**(x_signals 段)。確認は
   `sqlite3 ~/.local/share/intel/intel.db "SELECT kind, count(*) FROM x_signals GROUP BY kind"`

## 11. 深掘りカードへの質問への返事(GH#126・設計 05 §1.2)

poller が起動する `intel answer` は codex を使う。poller.plist の PATH に codex の dir が
無いと、返事は全件「答えを作れませんでした」になる(#72 と同じ理由)。plist は**コピー配置**
なので、コードを更新して poller を再起動しただけでは古い PATH のまま残る。

**既存のインストールを更新するとき**(PATH に codex の dir が入る前の poller.plist を使っている場合):

1. §1 を実行して plist を再生成・コピーする(morning.plist も上書きされる)。
2. poller と morning を入れ直す。launchd はロードしたときの plist の内容を使い続けるので、コピーし直した
   だけでは PATH は変わらない(npm 版の codex で node の dir が足されたときは morning の PATH も変わる)。
   朝バッチ(06:30 から終わるまで)の間は避ける(bootout は動いているジョブを止める):
   ```sh
   launchctl bootout "gui/$(id -u)/com.intel.poller"
   launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.poller.plist"
   launchctl bootout "gui/$(id -u)/com.intel.morning"
   launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.morning.plist"
   launchctl print "gui/$(id -u)/com.intel.poller" | grep -A3 "environment"
   launchctl print "gui/$(id -u)/com.intel.morning" | grep -A3 "environment"
   ```
   最後の 2 行の PATH に、codex の dir(npm 版で node が別の dir なら node の dir も)があることを見る。
3. 確認: 深掘りカードにリプライし、「📝 記録しました。返事を作っています」の後に返事が届くこと。
   ログは `~/.local/state/intel/logs/answer.log`(子の起動失敗・異常終了は `poller.log`)。

- 古い PATH のまま受け付けた質問は「答えを作れませんでした」で確定し、自動では作り直さない。
  更新後に、その知らせへ「もう一度」とリプライすれば、元の質問に答え直す(GH#236。元の質問を返事の
  材料に添える)。
- 1 日の上限は `[dig].answer_daily_cap`(既定 20)。`0` にすると返事をせず感想の記録だけになる。
  poller は設定を起動のときに読むので、変えたら §2 の手順で入れ直す。
- カードのボタン(GH#141): 📖 詳しく は質問と同じ流れ(同じ 1 日の上限・同じ `answer.log`)。📝 要約は新しいカードに付かない(GH#403)。既に送ったカードに残る分は、同じ流れで受け付ける。作れなかった依頼は、ボタンを押し直しても作り直さない。「答えを作れませんでした」の知らせへのリプライでやり直す(GH#730)。
- 調べ直しの依頼(GH#137): 「この観点でもう一度調べて」のようなリプライは、返事の末尾に「次の朝の深掘りで調べ直します」が付き、`dig_queue` に積まれる(観点 = リプライの原文)。次の朝の深掘り(`[dig].daily_cap` を共有)で、新しい解説ノートとカードが届く(前回のノートには frontmatter の `previous` でつながる)。積まれなかった依頼は `answer.log` に ERROR が出る。取り消すには、未消化一覧(どの日のものでもよい)へのリプライで「<番号> パス」と送る(番号はカードの「🔎 深掘り #番号」)。返事が届く前(返事を作っている間)にパス・指定し直しをしたときは、その操作が残り、調べ直しは積まれない。返事に知らせは付かず、`answer.log` には INFO が出る(GH#235)。元記事の本文が保存の期間(既定で RSS 30 日・X 7 日)を過ぎて DB に無い記事は、調べ直せない。返事の末尾に「元記事の本文の保存の期間が過ぎて材料が無いため、この記事は調べ直せません」が付き、積まれない(`answer.log` には INFO。GH#197)。
- take の記録(GH#106): LLM が結論・感想(take)と分けたリプライは(分けるのは本人のリプライだけを渡す
  別の呼び出しで、記事やノートの中の文では分け方が変わらない。GH#245)、`intel answer` が返事を送った後に
  解説ノートの末尾へ原文を足す(ノートは書き直さず追記だけ。frontmatter の status は変えない)。vault に書けないときは
  `answer.log` に ERROR が出て、poller が 10 分おきに `intel answer` を起動して再試行する
  (poller を入れ直すまでは、次にリプライしたときにだけ再試行する)。
- vault が応答しないとき(GH#145): `intel answer` は vault への 1 回のアクセスを 10 秒で打ち切り、
  その実行では vault に触れずに返事を作る(材料にノートが入らない)。take は記録せず次の実行に回す。
  `answer.log` に「vault が応答しなかった」の ERROR が出たら、macOS のプライバシーの確認
  (書類フォルダへのアクセス。対象は uv)が出ていないかを Mac の画面で見る。出ていれば許可する。
  見分け方:
  ```sh
  log show --last 30m --predicate 'process == "tccd" AND eventMessage CONTAINS "AUTHREQ_PROMPTING"'
  ```
  確認を出さないようにするには、§4 の FDA を uv の実体に付け直す(uv を更新したときは付け直しが要る)。
  `intel doctor` の #7(書込テスト)も同じ 10 秒で打ち切り、「書込テストが応答しない」の FAIL にして
  残りの検査へ進む(GH#248)。
  vault のファイルを自分のシェルで開いて確かめるときも、時間の上限を付ける
  (`perl -e 'alarm 5; exec @ARGV' head -c 1 <file>`。上限なしだとシェルも止まる)。
- 朝の深掘りのノートの公開(GH#234): `intel run` の dig 段と `intel dig` も、vault への書き出しを
  1 件ごとに 10 秒で打ち切り、カードの送信と後続の段へ進む。`morning.log` に「vault が応答しないので、
  ノートの公開をこの実行では止める」の ERROR が出て、朝バッチなら dig 段の失敗通知が届く。確かめ方と
  対処は上と同じ。公開できなかった件の本文は台帳に残り、次の `intel run` か `intel dig` が公開してから
  カードを送る(`intel dig` はその日の上限に達していても、未公開のノートと未送信のカードだけを進める)。
  「別の実行のノートの公開が終わっていない」の ERROR は、vault が止まった実行(朝バッチなど)が
  まだ残っているときに出る。その実行が終わってから(`pgrep -fl 'intel (run|dig)'` で確かめる)
  `intel dig` をやり直す。
- 朝の深掘りの実行は 1 つずつ(DB の隣の `intel.db.dig.lock`。GH#196): `intel run` の dig 段と
  `intel dig` が重なると、後から来た方は待たずに何もしないで終わる(同じ候補を 2 度掘らない)。
  `morning.log` に「別の実行(朝バッチか intel dig)が調査段を進めている」の WARNING が出る。朝バッチは
  dig 段を失敗にせず purge・backup へ進み、`intel dig` は同じ旨を表示して終わる。カードは先の実行が送る。
  先の実行が終わってもカードが届かなければ(`pgrep -fl 'intel (run|dig)'` で終わったことを確かめる)、
  `intel dig` をやり直す。
- 朝の深掘りの「リプライ指定だが本文の抽出材料がない(指定を外した。次の朝からは知らせない)」
  (GH#197): 指定したアイテムの本文が DB に無いか短すぎる(保存の期間を過ぎた・抽出できなかった)。
  朝の深掘りは本文を取り直さないので、調査段は dig 段の失敗として 1 回だけ知らせ、指定を外す(キューの
  `requested_at` を消す。観点は残る)。対処は要らず、次の朝から同じ失敗は出ない。指定し直すと、
  また 1 回知らせる。掘りたければ、夜の未消化一覧の「⚡ {id} を今すぐ」を押すと、リンク先から本文を
  取り直して掘る(GH#446)。X の投稿そのものと、1 分に 1 回しか受けない host(Reddit)の記事には、この
  ボタンが付かない。リンク先が PDF や画像のとき、取得を断られたときは、⚡ でも掘れない(GH#729)。末尾が「(パスするか手動対応)」のときは指定を外せていない(選定の後に指定し
  直した・DB の更新に失敗した。後者は `morning.log` に「材料不足の指定を外せなかった」の ERROR)。
  指定は残り、次の朝にもう一度知らせる。
- 今すぐの深掘り(GH#388・設計 06 §3): 未消化一覧の「⚡ {id} を今すぐ」か、朝のダイジェストの記事と
  夜の追い掛け(🔖 深掘りした?)の「⚡ 今すぐ深掘り」を押すと、poller が
  `intel dig-now` を別プロセスで起動し、数分で解説ノートとカードが届く。ログは
  `~/.local/state/intel/logs/dig-now.log`(子の起動失敗・異常終了は `poller.log`)。件数の上限は無く、
  朝の 1 日の上限(`[dig].daily_cap`)にも数えない。レビューと予備の月の上限は朝と共通。
  - 朝バッチの dig 段の間に押したときは、段が終わってから作る(`dig-now.log` に「別の実行が調査段を
    進めているので、今は作らない」の INFO。poller が次の周期に起動し直す)。
  - 作れなかったときは「⚠️ {id} の今すぐの深掘りを作れませんでした。明朝の深掘りに回します」が届き、
    明朝の深掘り(リプライ指定と同じ優先)で掘る。対処は要らない。続くときは `dig-now.log` の ERROR を見る
    (codex の失敗なら朝の深掘りと同じ確かめ方。§11 の PATH、§14 の予備)。
    知らせの送信は 1 回だけ試みる。送れなかったときは `dig-now.log` の「今すぐの深掘りの知らせを
    送れなかった」の ERROR だけに残る(設計 06 §3)。
  - 「⚠️ {id} の深掘りは作り終えましたが、ノートを保存できていません。保存できればカードが自動で届きます」
    が届いたら、vault に書けていない(GH#730。出来事の調査も同じ形の知らせ)。`dig-now.log` の
    「ノート公開失敗」か「vault が応答しない」の ERROR を見て、上の「vault が応答しないとき」と同じ
    確かめ方で直す。作った中身は台帳に残っていて、直れば poller の 10 分おきの起動し直しでカードが届く。
    知らせは 1 件につき 1 回で、直るまで増えない。待たずに進めるなら、⚡ か 🔎 を押し直す。
  - 本文の無い記事で、リンク先からも取り直せなかったときは「⚠️ {id} は本文をリンク先から取り直せなかったため、
    今すぐの深掘りを作れませんでした」が届いて終わる。明朝の深掘りには回らないので、待たなくてよい(GH#446)。
  - `intel dig-now` が途中で止まった依頼(poller の入れ直しで子が止まったなど)は、作り直さずに明朝へ回し、
    明朝の深掘りに回す旨の知らせが届く(1 回押して LLM を呼ぶのは 1 回まで)。
  - カードが届かない(送信の失敗)ときは、poller が 10 分おきに `intel dig-now` を起動して送り直す。
    朝の深掘りのカードが送れなかったときも同じく送り直す(朝の失敗の通知は届く)。
  - 朝バッチの失敗の通知に「今すぐの深掘り(intel dig-now)が調査段のロックを放さなかったので、深掘りを
    行わなかった」が出たら、朝の dig 段が 120 秒待っても今すぐの深掘りの公開・送信が終わらなかった。
    `pgrep -fl 'app.cli dig-now'` で終わったことを確かめてから `intel dig` で朝の深掘りをやり直す。

## 12. ソースの見直し(GH#150・設計 02 §3)

毎週日曜の夜(夜アンケートの時刻)に poller が「🩺 ソースの健康診断」を送る。止める・URL を直すかは
人が決める(自動では変えない)。ソースの定義の正本は DB の `sources`(設計 01 §3)。

`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly -header -column "$db" \
  "SELECT id, type, name, enabled, consecutive_failures, moved_url, config FROM sources ORDER BY id;"
```

- **移転(↪️)**: 移転先がフィードを返すことを確かめてから、config の URL を記録済みの移転先に
  書き換える(URL を手で貼らない。`'` や `$` を含む URL で SQL やシェルが壊れないように、DB の
  `moved_url` をそのまま使い、SQL は引用符付きのヒアドキュメントで渡す)。
  記事は記事の URL で重複を見分けるので、フィードの URL を変えても同じ記事は二重に入らない。
  次に移転なしで取れた朝に、健康診断から消える(`moved_url` が空に戻る)。
  ```sh
  sqlite3 "$db" <<'SQL'
  UPDATE sources SET config = json_set(config, '$.url', moved_url)
  WHERE id = <id> AND moved_url IS NOT NULL;
  SQL
  ```
- **失敗が続く(⚠️)・新しい記事が入らない(💤)・👍・🔖 の率が低い(📊)**: 原因を見て、直せないなら止める。
  止めても行と記事は残る(戻すときは `enabled = 1`)。X のソースは止める前に設計 02 §2 の予算と検索スロットも見る。
  ```sh
  sqlite3 "$db" "UPDATE sources SET enabled = 0 WHERE id = <id>;"
  ```
- **「取り込み」「Hacker News 検索」の失敗が続く(⚠️。GH#781)**: `sources` の `enabled` では止まらない。
  X のブックマーク・いいね・リポストは、直近のエラーが権限や認証なら §9 の「再認可」を行う。使わないなら
  `config.toml` の `[x_signals].daily_read_cap` を 0 にする。検索を使わないなら `[focus].hn_items` を 0 にする。
  poller は設定を起動のときに読むので、変えたら §2 の手順で入れ直す。興味シグナルの前の失敗は、
  `x_signal_runs` の `outcomes`(種類ごとの成否)と `error` で見る。
- **watchdog が新着 0 件の連続を知らせたとき(GH#574)**: フィードを開いて新しい記事があるか調べる。
  `collect_runs` の該当ソースの `status` と `items_fetched` の件数、`items` の `fetched_at` を JST の日付で比べ、取得は成功しても保存が 0 件になった原因を調べる。
  直せない場合は上の `sources.enabled=0` で止める。X で `api_reads=0` の日は、`requested=1` なら読みに行って 0 件だった日なので数える。`requested=0` なら、枠が無くて要求しなかった読み取りがあるか、migration 065 より前の行なので、数えない。
- **段の上限で打ち切った(⏱️・📦。GH#340)**: 残りは次の実行へ回るので、毎日でなければ何もしなくてよい。
  ⏱️ が毎日続くなら、`morning.log` の WARN で遅いソースを探して止めるか、`config.toml` の
  `[collect].time_budget_s` / `[extract].time_budget_s`(秒。既定 600)を上げる。📦 が続くフィードは、
  1 回に取り込む新しい記事の上限 `[collect].rss_max_items`(既定 100)を上げるか、ソースを見直す。
- **「⚠️ 本文を読めていない」の記事が多い(GH#729)**: ページの取得を断るサイトや PDF の記事に付くので、
  1 日に数件なら何もしなくてよい。ほとんどの記事に付く朝は、取得そのものが壊れている。`morning.log` の
  「本文を読めなかった記事が N 件ある」の WARNING で件数を見て、直近 24 時間の理由を次で
  数える。
  ```sh
  sqlite3 "$db" "SELECT count(*), substr(extraction_error, 1, 60) FROM documents
    WHERE extracted_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')
      AND (extraction_status = 'failed' OR extraction_status = 'partial'
        AND extraction_error NOT LIKE '取得しない host%'
        AND extraction_error NOT LIKE 'FatalError: 取りに行かない URL%')
    GROUP BY 2 ORDER BY 1 DESC;"
  ```
  取りに行かない決まりの host の記事は、この表示も件数も付かないので除いてある(説明文も無い記事は数える)。
- **通算期限で打ち切った(⏱️。GH#522)**: 表示された段と秒数を確認する。残りの記事は次の実行で事前選別される。既定の `[run].pre_delivery_budget_s` は 1680 秒で、06:30 起動なら 7:00 までの digest・export・deliver に約 2 分を見込む。予備が有効なときは 1 束の最悪の待ちが 480 秒なので、新しい束を始められるのは期限の 480 秒前まで。毎日続くなら配信時刻を確認し、期限を上げるか、ソース数や `[analysis].daily_llm_limit` を減らす。期限を上げる場合は、7:00 までの digest・export・deliver の時間が残る値にする。
- 新しい RSS を足すときも同じ表に行を入れる。SQL は引用符付きのヒアドキュメントで渡す(シェルに
  展開させない)。名前や URL に `'` が含まれるときは `''` と重ねる。
  ```sh
  sqlite3 "$db" <<'SQL'
  INSERT INTO sources (type, name, config) VALUES ('rss', '<名前>', json_object('url', '<URL>'));
  SQL
  ```
- Reddit の subreddit は足せない。Reddit が 2026-11-13 に RSS を止め、公式の API も新しい申請の受付を
  2026-10-31 で終えた(設計 02 §3。GH#424)。止めてある `reddit-localllama` と `reddit-claudeai` の行は、
  `enabled = 1` に戻しても 404 になる。

## 13. 深掘りノートのレビュー(GH#153・設計 06 §4)

朝の深掘りの解説ノートを、書き手(Codex)とは別系統の AI(Claude API)が元記事と照らして
レビューし、指摘があれば書き手が 1 回だけ直す。既定は off。

§14 の予備も有効にしていて、Codex が失敗して解説を予備の Claude が書いた朝は、レビュー役と
同じ系統になるので、その件のレビューを省く(費用も掛からない。GH#180)。カードに
「⚠️ 別の AI のレビューなし(下書きが予備の Claude のため)」の行が付き、ノートの末尾にも同じ記録が残る。
Codex が戻れば次の朝から元どおりレビューする。

**有効にする**:

1. Anthropic のコンソールで API キーを発行し、月の利用上限(spend limit)も設定しておく。
2. `~/.config/intel/.env` に `INTEL_ANTHROPIC_API_KEY=<キー>` を足す。名前を `ANTHROPIC_API_KEY`
   にしない(環境に載ると claude -p が無自覚に API 課金へ回る。doctor #12 が WARN にする)。
3. `config.toml` に足す:
   ```toml
   [dig]
   review = true
   # review_monthly_cap_usd = 10.0   # 月(UTC の暦月)の上限。達したらその月はレビューを省く

   # [anthropic_api]                  # 既定は Opus 5.5・effort medium(モデルを替えたら単価も)
   # model = "claude-opus-5-5"
   ```
4. `uv run intel doctor` で #2 が PASS になること(キーが無いと FAIL)。
5. 次の朝のカードに「🧪 別 AI のレビュー: …」の行が付く。ノートの末尾(take 領域の上)に指摘が残る。

朝バッチは毎回 `.env` と config を読むので、入れ直しは要らない(poller も入れ直し不要)。

**結果を見る**(1〜2 週間回して、続けるかを決める材料):

`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly -header -column "$db" <<'SQL'
SELECT date(created_at, '+9 hours') AS day, item_id, review_status,
       json_array_length(review_findings) AS findings, round(review_cost_usd, 3) AS usd
FROM dig_results WHERE review_status IS NOT NULL ORDER BY id DESC LIMIT 20;
SQL
```

- 指摘の中身は `review_findings`(JSON)か、ノート末尾の記録で読む。
- `skipped` は、月の上限で省いた件と、予備の Claude が書いたので省いた件のどちらか。どちらかはカードの行
  (またはノート末尾の記録)の文言で分かる。後者が続くときは §14 で Codex の状態を見る。
- `failed` が続くときは `morning.log` の「レビュー失敗」の WARNING を見る。401/403 はキー、404 はモデル名、
  400 はクレジット残高の不足や利用上限のことがある。
- 当月の費用は `uv run intel doctor --cost` の LLM に入る。
- 送った後に応答が来なかったレビューの呼び出し(時間切れ・応答の切断)と、応答の usage を読めなかった呼び出しは、
  費用が分からないので、課金されうる最大の額(入力 = プロンプトの UTF-8 のバイト数、出力 = `max_tokens` を単価で
  掛けた額。§14 の 3. と同じ)で `usd` に積み、月の上限の判定と doctor #9 の額に入れる(GH#323)。実際の額はふつう
  これより少ない。実額と見積もりは同じ列に合算し、doctor の「うち予備の費用不明分の見積もり」にも入らない。
  接続を張れなかった呼び出し(送っていない)と、API がエラーの応答(200 以外)を返した呼び出しは 0 円。

**止める**: `[dig].review = false`(キーは残してよい)。

## 14. Codex が失敗したときの予備(GH#156・設計 00 §5)

Codex(主のエンジン)が上限・障害・ログイン切れで失敗した LLM の呼び出しだけを、Claude API
(既定 Sonnet 5.5)でやり直す。対象は記事の判定・トレンド・深掘り(解説・対訳・指摘を受けた直し)・
カードへの返事。残量は見ず、失敗そのものを合図にする。既定は off。

**有効にする**: §13 と同じキー(`.env` の `INTEL_ANTHROPIC_API_KEY`)を使う。`config.toml` に足す:

```toml
[llm_fallback]
engine = "anthropic-api"
# monthly_cap_usd = 10.0   # 予備の月(UTC の暦月)の上限。達したらその月は予備を使わない
# model = "claude-sonnet-5-5"   # 替えたら input_usd_per_mtok / output_usd_per_mtok も
```

`uv run intel doctor` の #2 が PASS になること(キーが無いと FAIL)。朝バッチ・`intel answer` は毎回
config を読むので、poller の入れ直しは要らない。

**「⚠️ Codex(主のエンジン)が失敗したため、Claude API で代行しました」が届いたら**:

1. 失敗の種類を見る。`morning.log` の「主のエンジンが失敗したため予備(…)で代行(主: …)」の WARNING に、
   Codex の失敗の種類(`codex 非0終了(1)`・`タイムアウト`・`codex 起動失敗` など)が出る(本文は書かない)。
2. Codex の状態を確かめる。`codex login status`(ログイン切れなら `codex login`)。続けて、ジョブ用の
   codex で doctor を動かし、#6 で、Codex が答えられるかを確かめる
   (`PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor`)。上限なら `codex` を対話で起動して残りを見る。回復を待つ間も予備が動く。
   - 「うち予備も失敗した呼び出し」は呼び出しの回数で、段の中のやり直し(1 回)で答えられたものも含む。最終的に
     劣化・失敗したかは、朝バッチの失敗通知・ダイジェストの劣化の表示・深掘りのカードの有無と、`morning.log` の
     「主のエンジンも予備も失敗」の WARNING で見る。
3. 費用は知らせの「今月の予備」と `uv run intel doctor --cost` の LLM で見る。上限は呼び出しの前に
   判定し、費用は呼び出しの後に記録するので、始めた呼び出しの分だけ上限を超えることがある(1 つだけ
   走っていれば 1 回分。朝バッチとカードへの返事は同時に走りうるので、そのときは同時に始めた分)。上限に達した月は予備を使わず、
   Codex が失敗した呼び出しは劣化・失敗に戻る(ログに「予備は今月の上限 … に達しているので使わない」)。
   - 送った後に応答が来なかった呼び出し(時間切れ・応答の切断)と、応答の usage を読めなかった呼び出しは、費用が
     分からないので、課金されうる最大の額(入力 = プロンプトの UTF-8 のバイト数、出力 = `max_tokens` を単価で掛けた額)
     で積み、上限の判定と知らせ・doctor #9 の額に入れる(GH#241)。実際の額はふつうこれより少ない。予備は止めない。
     doctor #9 と `--cost` は、その分を含む月に「LLM $…(うち予備の費用不明分の見積もり $…)」と出す。
   - 接続を張れなかった呼び出し(送っていない)と、API がエラーの応答(200 以外)を返した呼び出しは、課金されない扱いで 0 円。

予備の呼び出しの記録:

`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly -header -column "$db" <<'SQL'
SELECT created_at, run_id, stage, primary_error, ok, input_tokens, round(cost_usd, 3) AS usd
FROM llm_fallback_calls ORDER BY id DESC LIMIT 20;
SQL
```

- `primary_error` が `skipped` の行は、同じ実行で Codex が続けて失敗した後に、Codex を呼ばずに予備へ
  行った呼び出し(Codex に戻るのは次の実行から)。
- `input_tokens` が空で `usd` がある行は、費用が分からなかった呼び出しの見積もり(最大の額。上の 3.)。
- カードへの返事(朝バッチの外)で予備を使ったときは知らせない。`answer.log` の WARNING と、上の表の
  `run_id` が空の行で見る。

**止める**: `[llm_fallback].engine = ""`(または行ごと消す)。

## 15. 配信の記帳に失敗したとき(GH#225・設計 04 §2)

digest の配信で、Telegram には送れたのに台帳(`digest_messages`)に記帳できなかったときは、送り直さず
記帳だけを 3 回までやり直す。それでも駄目なら配信を止め、ERROR「送信済みの message を台帳に記帳できない」を
`morning.log` に残す(朝バッチも手動の `intel deliver` も同じファイル。日をまたいだら `morning.log.<日付>`)。
朝バッチなら失敗通知の段は `deliver` になる。

この 1 通は届いているが台帳に無い。このまま再走すると同じ記事をもう一度送り、先に届いた方への
リプライは感想として記録されない。再走の前に、次の手順で台帳に入れる。

1. ログから値を取る(`item_id` が null の行はヘッダ。朝バッチの段の失敗の行にも同じ文が入るので、
   `message_id` を持つ行だけに絞る):
   ```sh
   grep '台帳に記帳できない' ~/.local/state/intel/logs/morning.log \
     | jq -c 'select(.extra.message_id? != null)
              | {item_id, digest_id: .extra.digest_id, message_id: .extra.message_id, error: .extra.error}'
   ```
2. `error` の原因(`database or disk is full` ならディスクの空きなど)を直す。
3. 台帳に入れる(値は 1 の出力。記事の行は今までどおり):
   `[storage].db_path` を設定していれば、`db=` の値をその path に替える。
   ```sh
   db=~/.local/share/intel/intel.db
   sqlite3 "$db" "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (<digest_id>, <item_id>, <message_id>);"
   ```
   ヘッダ(`item_id` が `NULL`)は、送った後に `intel digest --force` で作り直していないと
   確認できる場合、次の SQL で記帳する。届いたヘッダに「🔎 N」があれば `<news_button>` を `1`、
   なければ `0` にする。「🎯 外す」か「↩️ 戻す」があれば `<focus_button>` を `1`、なければ
   `0` にする。ボタンを付けた列だけ、送信時と同じく digest の JSON 全文を写す。
   ```sh
   sqlite3 "$db" "INSERT INTO digest_messages (digest_id, item_id, message_id, news_json, focus_json)
     SELECT id, NULL, <message_id>,
            CASE WHEN <news_button> = 1 THEN trend_json END,
            CASE WHEN <focus_button> = 1 THEN focus_json END
       FROM digests WHERE id = <digest_id>;"
   ```
   送った後に `intel digest --force` で作り直した場合や、作り直していないと確認できない場合は、
   現在の `trend_json`・`focus_json` を写さない。ヘッダも上の 3 列の SQL で `item_id` を
   `NULL` にして記帳し、写しの 2 列は `NULL` のままにする。そのヘッダの「🔎 N」と
   「🎯 外す」「↩️ 戻す」は受け付けられない。
4. `uv run intel deliver` で残りを送る(台帳にある分は送らない)。`intel deliver` は既定では当日の digest
   だけを送るので、日をまたいだら `uv run intel deliver --date <その digest の日付>` で送る(§16。日付は
   `sqlite3 -readonly "$db" "SELECT digest_date FROM digests WHERE id = <digest_id>;"` で引く)。

- 配信は同じ DB に対して 1 つずつ走る(DB の隣の `intel.db.deliver.lock`。GH#192)。朝バッチの配信中に手で
  `intel deliver` を打つと、先の配信が終わるまで待ってから、未送信の分だけを送る。

## 16. 配信が日をまたいで届かなかったとき(GH#247・設計 04 §2)

朝の配信が失敗し(Telegram の障害、不在で再走できなかったなど)、その日のうちに `intel run` で再走しなかったときは、
翌日以降の `intel run` と日付を指定しない `intel deliver` はその日の digest を送らない(どちらも当日分だけを送る)。
載せた記事も翌日以降のダイジェストの候補には戻らない(記事は Obsidian の Daily ノートには書き出し済み)。
過去の分は自動では繰り越さない(日次の配信と通知の量を変えないため)ので、送りたい日を指定して送る。
watchdog の知らせが届かなかった日は、翌朝の知らせに前の日の未生成・未配信が載る。
前に確認できた日から直近 7 日を古い順に見て、それより前の未確認日は日数だけが載る。
poller が止まって watchdog が動かなかった日も同じ扱いになる。

1. 送れていない digest の日付を確かめる。朝バッチ失敗通知(配信の段が失敗した日)と watchdog の「未配信」の通知に
   `intel deliver --date <日付>` として出る。通知が届かなかったときは DB で引く:
   `[storage].db_path` を設定していれば、`db=` の値をその path に替える。
   ```sh
   db=~/.local/share/intel/intel.db
   sqlite3 -readonly "$db" "SELECT digest_date, delivery_status FROM digests WHERE delivery_status <> 'sent' ORDER BY digest_date;"
   ```
   watchdog の「作られていません」は digest の行が無いので、この SQL の結果には出ない。
   通知に載った日付を朝バッチのログと照らし、原因を確かめる。`intel deliver --date` は digest がある日に使う。
2. 配信が失敗した原因(Telegram の障害、token・`owner_chat_id` の設定など)が直っていることを確かめる。
3. `uv run intel deliver --date <日付>`(例: `--date 2026-10-23`)で送る。台帳(`digest_messages`)にある分は
   送らないので、途中まで届いた日は残りだけが届く。送り終えた日をもう一度指定しても何も送らない
   (「配信済み(skip)」)。ヘッダにはその digest の日付が出る。
   - 残っている日が複数あれば、古い日から 1 日ずつ指定する。
   - 送れなかったら、原因を直してから同じコマンドをもう一度打つ。
   - ERROR「送信済みの message を台帳に記帳できない」が出たときは、先に §15 の 1〜3 を済ませる。

- 遅れて届いた記事へのボタン(👍・🔖 など)の記録は、送った日ではなく digest の日付に帰属する(設計 01 §7)。

## 17. 分析の確かめ(GH#423・設計 03 §3.6)

Codex が書いた記事の分析(見出し・要約・点・分類など)を、別系統の AI(Claude API。既定 Sonnet 5.5)が
同じ材料と照らして確かめ、誤りを直す。ランキングと digest は直した値で作る。既定は off。

**有効にする**:

1. §13 と同じキー(`.env` の `INTEL_ANTHROPIC_API_KEY`)を使う。
2. `config.toml` に足す:
   ```toml
   [analysis_review]
   enabled = true
   # monthly_cap_usd = 30.0   # 月(UTC の暦月)の上限。達したらその月は確かめない
   # model = "claude-sonnet-5-5"   # 替えたら input_usd_per_mtok / output_usd_per_mtok も
   ```
3. 月の費用が増えるので、`[budget].monthly_cap_usd`(doctor #9 の上限)も見直す。1 日 200 件で月 $20 前後が増える。
4. `uv run intel doctor` で #2 が PASS になること(キーが無いと FAIL)。

朝バッチと `intel analyze` は毎回 config を読む。poller は、月の費用の知らせ(§24)に起動のときの上限を使うので、
上限のどちらかを変えたら §2 の手順で入れ直す。

**「⚠️ 今日の分析のうち N 件は、Claude が確かめていません(Codex の値のまま)」が届いたら**:

N 件は、その日の Codex の分析のうち確かめていないものの数で、digest に載った分も、選外の分も数える。
digest に載った数や、配信できたかは表さない。配信の成否は朝バッチの失敗通知と watchdog で見る。

1. 知らせの行で理由を見る。
   - 「確かめの呼び出しの失敗」: 種類を見る。`Anthropic API 401`・`403` はキー(期限切れを含む)、`404` は
     モデル名、`400` はクレジット残高の不足や利用上限のことがある。`400` は、構造化出力に送る schema を
     API が受けないときにも出る(schema を変えた直後なら、これを疑う。GH#430)。`529`・`タイムアウト` は
     Anthropic の側の混雑で、続かなければ何もしなくてよい。`応答がスキーマに合わない` は、文字数の上限などを
     超えた値(API が守るのは形だけで、長さと範囲は読むときに確かめる)。続かなければ何もしなくてよい。
   - 「今月の確かめの費用 … が上限 … に達した」: 上限を上げるか、その月は確かめないままにする。
   - 「.env に INTEL_ANTHROPIC_API_KEY が無い」: キーを足す。
   - 「確かめの応答に結果が無かった」: 全束の後、欠けた分析だけを 1 回頼み直しても残った件数。
     たまになら何もしなくてよい。続くなら 2. の WARNING で、欠けた束と件数を見る。
   - 理由の行が無いときは、今回の実行からは理由を分からない。前の実行で確かめずに
     digest に載った(キーを足して同じ日に再走したときなど)可能性がある。2. で今日の前の実行のログも見る。
2. `morning.log` の「分析の確かめ」の WARNING で、どの束が失敗したか、応答に何件欠けたかを見る(本文は書かない)。同じ日に
   何度か実行したときは、前の実行の WARNING も見る。
3. digest に載った分は確かめ直さない。載らなかった分は、同じ日の次の `intel run`・`intel analyze` で
   確かめ直す。

**結果を見る**:

日ごとの確かめた数と直した数を出す。続く 2 つも同じシェルで動かす。
`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly -header -column "$db" <<'SQL'
SELECT date(created_at, '+9 hours') AS day, count(*) AS reviewed, sum(verdict = 'fixed') AS fixed
FROM analysis_reviews GROUP BY day ORDER BY day DESC LIMIT 14;
SQL
```

直した中身(変わった項目・理由・点の前後):

```sh
sqlite3 -readonly -header -column "$db" <<'SQL'
SELECT r.item_id, r.changed_fields, r.note,
       a.relevance_score AS before, f.relevance_score AS after
FROM analysis_reviews AS r
JOIN analyses AS a ON a.id = r.analysis_id
JOIN analyses AS f ON f.id = r.fixed_analysis_id
WHERE r.verdict = 'fixed' ORDER BY r.id DESC LIMIT 20;
SQL
```

呼び出しごとの記録(失敗の種類と費用):

```sh
sqlite3 -readonly -header -column "$db" <<'SQL'
SELECT created_at, run_id, ok, error_kind, item_count, round(cost_usd, 3) AS usd
FROM analysis_review_calls ORDER BY id DESC LIMIT 20;
SQL
```

- 当月の費用は `uv run intel doctor --cost` の LLM に「うち分析の確かめ $… / 上限 $…」として出る。
- 送った後に応答が来なかった呼び出し(時間切れ・応答の切断)と、応答の usage を読めなかった呼び出しは、費用が
  分からないので、課金されうる最大の額で `usd` に積む(§14 の 3. と同じ)。実際の額はふつうこれより少ない。

**止める**: `[analysis_review].enabled = false`(キーは残してよい)。それまでに直した行は残り、その日の digest は
直した値のまま。

## 18. 誤った除外語で記事が blocklist になったとき

`[analysis].block_keywords` を直した後、誤設定の期間に取り込んだ記事を戻す。
`<開始UTC>` と `<終了UTC>` は、誤設定の期間を囲む UTC の `%Y-%m-%dT%H:%M:%SZ` 形式の時刻に置き換える。
`<開始UTC>` は誤設定した時刻ではなく、その前の最後の分析(朝バッチか `intel analyze`)の時刻まで戻す。
その分析後に取り込んだ記事は、手で入れた URL も含めて誤設定の下で選別される。
その分析時点で抽出を待つ記事が `new` のまま残っていたなら、さらに前に戻す。
範囲を広げても、正しい除外語に当たる記事は次の分析で再び `blocklist` になる。
終了時刻は含まない。まず読み取りだけで対象の件数を確かめる。

`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly "$db" <<'SQL'
SELECT count(*) FROM items
WHERE status = 'skipped' AND skip_reason = 'blocklist'
  AND fetched_at >= '<開始UTC>' AND fetched_at < '<終了UTC>';
SQL
```

件数と期間が正しければ、同じ条件の行を `new` に戻す。

```sh
sqlite3 "$db" <<'SQL'
UPDATE items SET status = 'new', skip_reason = NULL
WHERE status = 'skipped' AND skip_reason = 'blocklist'
  AND fetched_at >= '<開始UTC>' AND fetched_at < '<終了UTC>';
SQL
```

戻した記事は次の `intel analyze`(朝バッチ)で事前選別からやり直す。
正しい除外語に当たる記事は再び `blocklist` になる。鮮度規則の対象で 72 時間を過ぎた記事は `stale` になり、
残りは日次上限の中で分析される。

## 19. 処理できなかった操作の通知を受けたとき

通知には、失敗した操作の件数と種類、最初と最後の失敗時刻(JST)が載る。
ボタンはもう一度押し、URL やリプライはもう一度送る。
同じ日に追加で失敗した操作は、翌日にまとめて通知される。

原因を確かめるときは、DB の `failed_updates` で対象の `update_id` と UTC の `failed_at` を引く。
その ID と時刻を使い、`poller.log` の「update 処理失敗」または「隔離」の行を探す。
どちらの行も `update_id=<ID>` で検索できる。
`poller.log` は日ごとに切り替わり、前の日の分は `poller.log.<日付>` に移る(14 日分が残る)。
翌日に届いた通知の失敗も見つかるよう、下の command は日付の付いた file も探す。
記録には本文や URL が無いので、必要なら自分が行った操作と時刻を照合する。

`[storage].db_path` を設定していれば、`db=` の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
sqlite3 -readonly "$db" 'SELECT update_id, update_kind, error_class, failure_path, failed_at FROM failed_updates ORDER BY failed_at DESC LIMIT 20;'
grep -hF 'update_id=<確認した ID>' ~/.local/state/intel/logs/poller.log*
```

## 20. 受信デーモンの停止を知らされたとき(GH#528)

朝の Telegram 通知、または `intel doctor` の #8 が WARN のときに確かめる。
受信が止まっているときの通知には、最後の getUpdates 成功時刻(JST)が載る。配備直後などは「記録なし」となる。
受信が止まると、ボタン、URL、夜の一覧、watchdog も止まる。
受信が動いていても、定時の処理が想定外の例外で失敗すると、その名前と最後に失敗した日時が載る。
定時の処理は、内蔵タイマー(GH#731)と、返事・今すぐの深掘り・和訳を作る子の見回り(GH#743)を指す。
コードを更新した後に poller を入れ直していないと、「起動したときのコードのまま」と、その起動の日時が載る(GH#749)。

`poller-launchd.log` は 10 MiB を超えると `intel poll` の起動時に `.1` へ切り替わる。
1 世代だけ残る。朝バッチの `morning-launchd.log` も同じ上限で `intel run` が切り替える。
切り替え直後の出力は `.1` に続くため、調査時は両方を見る。

1. `launchctl print` で poller の状態と最後の終了コードを見る。ジョブのロードだけでは受信の成功は分からない。
2. `poller-launchd.log` と `poller.log` を見て、起動直後のクラッシュ、Telegram への接続失敗、DB エラーを調べる。
   内蔵タイマー(夜の一覧・watchdog など)の失敗では、恒久的な DB エラーを除いて受信は止まらない(GH#731)。
   子の見回りも、想定外の例外では受信を止めない(GH#743)。失敗している間は、残った依頼や送れていない返事を拾い直せず、
   届くのが遅れるか止まる。
   見回りが DB のロック競合で失敗したときは、内蔵タイマーと違い、その周期の受信を行わずに 30 秒待つ。競合が続く間は受信も止まる。
   `poller.log` には「DB ロック競合(30s 後に再開)」の ERROR が残る。
   失敗した処理の名前・例外の型・発生した file と行は、`poller.log` の「定時の処理 … 失敗」の ERROR で分かる。
   前の日の失敗は日付の付いた file にあるので、下の `grep` で両方から探す。
3. 原因を直し、`launchctl kickstart -k` で poller を起動し直す。1 が `Could not find service` で終わったとき(ジョブが外れている)は、
   `kickstart` では起動しないので、§2 の `launchctl bootstrap` を poller だけに行う。朝バッチのジョブは触らない。
4. getUpdates が成功した後に、下の最後の行で doctor を再実行し、#8 が PASS になることを確かめる(ジョブ用の codex で動かす。
   普段使いの codex は、版が違うだけで #8 が WARN になる)。
   定時の処理の失敗による WARN は、最後の失敗から 24 時間で消える。直した後に同じ処理が失敗していないことは、
   WARN に出る日時が進まないことで分かる。

「起動したときのコードのまま」だけが載っているときは、2 は要らない。`uv sync` で依存関係をそろえてから、1・3・4 を行う。
更新の途中で poller を止めたままでも、最後の受信から 60 分たつまでは、この知らせだけが届く。
`app/`・`migrations/`・`uv.lock` を手で書き換えたときも載る。

```sh
launchctl print "gui/$(id -u)/com.intel.poller"
tail -n 100 ~/.local/state/intel/logs/poller-launchd.log
tail -n 100 ~/.local/state/intel/logs/poller.log
grep -hF '定時の処理' ~/.local/state/intel/logs/poller.log*
launchctl kickstart -k "gui/$(id -u)/com.intel.poller"
PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor
```

## 21. 記事の和訳(GH#719・設計 06 §10)

ダイジェストで届いた日本語以外の Web の記事を訳して送る。ふだんは記事か、夜の追い掛け
(🔖 深掘りした?)の「🇯🇵 和訳」のボタンで頼み、押したメッセージへの返信で届く。手で実行したときは、
その記事を最後に送ったダイジェストのメッセージへの返信になる。ボタンの無いメッセージの記事と、うまく動かないときは、手で実行する。

依頼して、その場で訳して送る:

```sh
uv run intel translate --item <記事の番号>
```

残っている依頼と、送り終えていない和訳を進める:

```sh
uv run intel translate
```

- 記事の番号は `items.id`。ダイジェストで送った記事だけを受け付ける(返信先のメッセージが要るため)。
- 「和訳しない記事」と出るのは、X の投稿・日本語の記事・本文が無いか短い記事・言語が決まらない記事。
- 1 日の上限は `[dig].translation_daily_cap`(既定 20)。`0` にすると受け付けない。
  poller は設定を起動のときに読むので、変えたら §2 の手順で入れ直す(上の `intel translate` は毎回読む)。
- 詳細ログは `~/.local/state/intel/logs/translate.log`。
- 「和訳を作れませんでした。もう一度頼むと、作り直します」が届いたら、もう一度頼む。続くときは
  `translate.log` の ERROR を見る(codex の失敗なら §11 の PATH と §14 の予備を確かめる)。訳している途中で
  実行が止まったときは、ERROR ではなく「途中で止まった和訳の依頼」の WARNING が残る。
- 「和訳できる本文が無くなったため」は、頼んだ後に本文が消えたか、`[dig].min_body_chars` などの設定を変えて
  条件に合わなくなったとき。`translate.log` には WARNING が残る。そのままでは頼み直しても受け付けない。
- 「本文の保存の期間が過ぎたため、和訳を送れませんでした」は、送り終える前に `[retention].cache_ttl_days` を
  過ぎたとき。送信に失敗していたなら、その理由が `translate.log` の ERROR に残る。
- あとの 2 つは、今すぐの深掘り(⚡)が本文を取り直した後なら、もう一度頼める。
- 送信に失敗した和訳は台帳に残り、次の `intel translate` が、送り終えた通の続きから送る。受信デーモンが
  すぐに最大 1 回、その後は 10 分おきに起動し直すので、ふだんは待てばよい。

## 22. 朝バッチが起動で落ちたと知らされたとき(GH#751)

「朝バッチ失敗(段: 起動 / 例外: …)」は、`intel run` が DB への接続、migration の適用、ログの準備のどれかで
落ちたことを示す。収集・配信・バックアップのどれも始めていない。
受信デーモン(poller)も同じ DB を使う。DB か migration が原因なら、poller も次に起動し直したときに落ち続け、
ボタンや URL の受信と watchdog が止まる。

1. 例外の文と場所(traceback)を見る。`morning.log` には残らない。launchd の起動なら `morning-launchd.log` に、
   手で動かしたときは端末に出る。その起動でログが切り替わったときは、`morning-launchd.log.1` に続く。

   ```sh
   tail -n 60 ~/.local/state/intel/logs/morning-launchd.log
   tail -n 60 ~/.local/state/intel/logs/morning-launchd.log.1
   uv run intel doctor
   df -h ~/.local/share/intel ~/.local/state/intel/logs
   ```

2. 例外の型で分ける。
   - `DatabaseError`(`file is not a database`・`database disk image is malformed`): 下の
     「DB が壊れていると出たとき」で、本体が壊れているかを先に確かめる。
   - `MigrationError`: §7 の「migration が途中で失敗したとき」か「台帳がコードより先に進んだとき」に従う。
   - `OperationalError`: 文で分ける。`database is locked` は、ほかのプロセスが DB を長く使っている。
     `disk I/O error`・`database or disk is full`・`unable to open database file` は、空き容量と、
     DB の置き場の権限を直す。
   - `FileExistsError`・`NotADirectoryError`: traceback が指す DB かログの置き場に、directory ではなく
     ファイルがある。`ls -ld` で種類を、`head` で中身を見てから、別の名前に移す。
   - `PermissionError` などのほかの `OSError`: traceback が指す場所の権限と空き容量を直す。
3. 直したら `uv run intel run` で再走する。また起動で落ちれば、もう 1 通届く。
4. poller が止まっていたら、§20 の手順で起動し直す。

**DB が壊れていると出たとき**

migration を適用する前に取るコピー(`intel.db.bak`・`intel.db.bak.retry`)だけが壊れていても、同じ例外になる。
本体が正常なのに古いバックアップへ戻すと、その後のデータを失い、コピーは壊れたままなので、また同じ所で落ちる。
先に本体を確かめる。`[storage].db_path` を設定していれば、1 行目の値をその path に替える。

```sh
db=~/.local/share/intel/intel.db
[ -f "$db" ] && sqlite3 -init /dev/null "$db" 'PRAGMA integrity_check;'
```

- `ok` だけが出た: 本体は正常。下の「コピーだけが壊れているとき」へ進む。
- `ok` 以外の行か、`file is not a database`・`database disk image is malformed` の error が出た: 本体が
  壊れている。§7 の復旧手順で、バックアップから戻す。
- 何も出ない、または `unable to open database file` などのほかの error が出た: 壊れているかは分からない。
  `db` の場所と権限を直して、もう一度確かめる。

`-readonly` は使わない。poller が止まっていると、正常な DB も開けないことがある。`file:` で始まる URI の形にも
しない。path に `#` などがあると、別のファイルを検査して `ok` と出ることがある。

**コピーだけが壊れているとき**

同じシェルで、残っているコピーを 1 つずつ確かめる。

```sh
for f in "$db.bak" "$db.bak.retry"; do [ -f "$f" ] && echo "== $f" && sqlite3 -init /dev/null "$f" 'PRAGMA integrity_check;'; done
```

`ok` 以外の行か、上の 2 つの error が出たコピーだけを別の名前に移す。`ok` のコピーと、ほかの error が出た
コピーは移さない。`.bak` は、migration を元へ戻すときに使う。`.bak.retry` が壊れていたときは、1 行目の値だけを
`"$db.bak.retry"` に替える。

```sh
bad="$db.bak"
mv "$bad" "$bad.broken" && uv run intel doctor --cost && uv run intel doctor
```

doctor の #3 が PASS になったら、移したコピーを同じシェルで消す。本文が残っていることがあり、日次バックアップ後の
掃除の対象にもならないため。

```sh
rm "$bad.broken"
```

`config.toml` か `.env` を読めない朝と、依存関係が壊れて `intel` が始まらない朝は、この知らせを送れない。
動いている poller が、watchdog の「未生成」で知らせる。

## 23. これまでの深掘りの解説を DB に取り込む(GH#764)

外のアプリへ渡す解説の全文(設計 07 §10)は、GH#762 より前の深掘りでは vault にしか無い。1 回だけ取り込む。
ノートは読むだけで、書き換えない。

1. 件数を見る。DB には書かない。

   ```sh
   uv run intel import-explainers
   ```

2. 「飛ばした」の理由を見る。ノートを動かしたか消したもの、手書き欄の始まりを崩したもの、本文に区切り線 (`---`) が
   あるもの、X の投稿の解説で、投稿を写した所を見分けられないものは取り込まない。飛ばした解説は、今までどおり vault で読める。
3. 書き込む。

   ```sh
   uv run intel import-explainers --write
   ```

何度動かしても、解説の全文がもうある行は変わらない。途中で止まったときも、もう一度動かせば残りから続く。

手書き欄より上を自分で直したノートでは、直した後の文が入る。対訳は、期限で消すものなので取り込まない。

取り込む前に戻すときは、次を動かす。`[storage].db_path` を設定していれば、`db=` の値をその path に替える。戻した件数が
出る。今の生成が残した解説は frontmatter の `---` から始まるので、消えない。「database is locked」と出たら、もう一度動かす。

```sh
db=~/.local/share/intel/intel.db && [ -f "$db" ] && sqlite3 -init /dev/null "$db" "UPDATE dig_results SET kept_note_markdown = NULL WHERE kept_note_markdown NOT LIKE '---%'; SELECT changes();"
```

## 24. 月の費用が上限を超えそうだと知らされたとき(GH#780・設計 03 §7)

有料の呼び出しの合計が、`config.toml` の `[budget].monthly_cap_usd`(既定 $30)を超えそうか、超えた。
この上限では何も止まらない。内訳は知らせに載る。今の額は、次で見られる。

```sh
uv run intel doctor --cost
```

その額でよければ、`[budget].monthly_cap_usd` を上げる。減らすなら、多い経路から次のどれかを変える。

| 減らすもの | 変える設定 | 減ったときの変化 |
|---|---|---|
| 分析の確かめ | `[analysis_review].monthly_cap_usd` を下げるか、`enabled = false` | Codex の分析を、別の LLM で確かめずに載せる |
| X の収集 | `[x].daily_read_cap`・`[x_search].daily_read_cap` を下げる(検索は 1 スロットあたり 10 件まで) | X の投稿が減る。RSS は変わらない |
| X の興味シグナル | `[x_signals].daily_read_cap` を下げる(5 件まで。0 で止まる) | ブックマーク・いいね・リポストの取り込みが遅れるか止まる |
| 深掘りのレビュー | `[dig].review_monthly_cap_usd` を下げる | 達した後の解説は、レビューを通らない |
| 出来事の調査の X | `[investigate].x_monthly_cap_usd` を下げる | 達した後の調査は、報道だけで調べる |
| Codex の予備 | `[llm_fallback].monthly_cap_usd` を下げる | 達した後に Codex が失敗すると、その段は失敗か縮退になる |

変えたら `uv run intel doctor` を動かし、設定を読めることを確かめる。下げすぎると、朝バッチも poller も起動できない。
朝バッチは次の実行から新しい設定で動く。poller は設定を起動のときに読むので、§2 の手順で入れ直す。
