# 設計 05: 運用・ランタイム(ops-runtime)

ステータス: Draft v1(2026-07-05)/ 正本: 企画は [../PROPOSAL.md](../PROPOSAL.md)。本書は運用設計の正本。

対象範囲: launchd 構成、`intel doctor`、ログ、失敗通知、バックアップ、secrets、月次コストレポート、リトライ/タイムアウト規約、開発フロー。パイプライン内部(collect/analyze/digest の処理内容)は 01〜04 の各設計書に委ねる。

## 1. launchd 構成(2プロセス)

plist は `ops/launchd/` に置き、`~/Library/LaunchAgents/` に symlink せず**コピーして `launchctl bootstrap gui/$UID`**(symlink は macOS で無視されることがあるため)。LaunchDaemon ではなく **LaunchAgent**(GUI セッションの Keychain・TCC 許可を使うため)。

### 1.1 朝バッチ `com.intel.morning`

- `ProgramArguments`: `[uv, run, intel, run]`(作業ディレクトリ `WorkingDirectory` = リポジトリ)。`intel run` = **collect→x_signals(`[x_signals].daily_read_cap > 0` のときのみ)→focus(`[focus].enabled` のときのみ)→focus_collect(focus があり `[focus].hn_items > 0` のときのみ)→extract→analyze→digest→export→deliver→dig(`[dig].daily_cap > 0` のときのみ)→weekly(`[weekly].enabled` のときのみ。作るのは日曜だけ)→purge→backup** の直列実行(ステージ順序の正本は設計 00 §2。deliver 失敗でも export は完了済みで `delivery_status='failed'` を記録)。dig 段(GH#105)は 1 件あたり分オーダーの LLM 生成を含むが、deliver の後に走るので watchdog(当日と未確認日のダイジェストの生成・配信、X ソースの連続失敗を見る)の判定には影響しない。dig の所要時間で後ろにずれるのは weekly(有効時)・purge・backup の完了時刻と、朝バッチが poller と DB を共有する時間の長さ(上限 `[dig].daily_cap` を増やすときはこちらを見直す)。
- `StartCalendarInterval`: 06:30 JST(配信 7:00 の30分前。LLM バッチと X ページングの余裕をみる)。
- 配信前の collect から analyze には、実行開始から `[run].pre_delivery_budget_s`(既定 1680 秒)の通算期限を置く。06:30 起動なら期限は 06:58 で、7:00 までの digest・export・deliver に約 2 分を見込む。予備が有効なときは 1 束の最悪の待ちが 480 秒なので、新しい束を始められるのは期限の 480 秒前(06:50)まで。collect・extract は段の上限との短い方で残りを次の実行へ回す。x_signals・focus・focus_collect は段の開始時に期限を過ぎていれば省く。analyze は次の束の最大待ち時間が残っていなければ、その束から先を回す。digest 以降と分析の確かめには通算期限を掛けない。手動の `intel run` も実行開始から数え、単独の collect・extract・analyze には掛けない。
- **再起動方針: 自動再実行しない**。`intel run` は冪等(sources のカーソル管理+items の content_hash 重複排除)なので失敗時は手動 `intel run` で安全に再走できる。X の読み取りと本分析の日次の上限は JST の暦日で共有するので、再走は同じ日の残りの枠しか使わない(GH#178。設計 02 §2・03 §2)。自動リトライを launchd に持たせない理由: 二重課金・二重配信の検知より、watchdog 通知→手動再走の方が単純で事故が少ない。
- スリープ対策: `sudo pmset repeat wakeorpoweron MTWRFSU 06:25:00`。StartCalendarInterval はスリープ中スキップされるため wake を先に確保する。
- `EnvironmentVariables` は `PATH` と `HOME` のみ。**`ANTHROPIC_API_KEY` を絶対に入れない**(claude -p が API 課金に倒れるのを構成で防ぐ)。

### 1.2 受信デーモン `com.intel.poller`

- `ProgramArguments`: `[uv, run, intel, poll]`(Telegram long polling 常駐。ボタン反応・手動 URL・夜アンケートを受信し signals / items に記録)。
- `intel poll` は DB と同じ置き場の `poller.lock` を起動時に待たずに取り、受信と内蔵タイマーが動く間ずっと持つ。取れなければ「別の poller が実行中」を stderr に出して終了する。launchd の実行中に手で起動しても同じ。ロックファイルは 0600 で作り、プロセスが終わればロックは外れる。別プロセスの `intel answer` と `intel dig-now` はこのロックを取らない。
- **再起動方針: `KeepAlive: true` + `ThrottleInterval: 30`**。クラッシュしても callback query の取りこぼしを最小化するため常時復帰。連続クラッシュ(30秒間に再起動が繰り返される状態)は launchd が抑制する。getUpdates の成功時刻を `telegram_state` に記録する(起動後の最初と、前回の記録から 5 分以上経った成功時)。doctor #8 はジョブのロードに加え、記録が無いか 60 分を超えて古ければ WARN にする。朝バッチも同じ条件で Telegram に知らせる(§4)。watchdog は poller の内蔵タイマーなので、poller が止まると動かない。調査は runbook §20。
- 夜の送信(**21:30 JST 仮**、config で変更可。未消化一覧と 🔖 追い掛け。夜アンケートの 2 問は 2026-11-22 で送るのをやめた。設計 04 §4 と同一方式・同一時刻)と watchdog(7:15 JST に当日と未確認日のダイジェストが未生成・未配信なら通知。X ソースの連続失敗も同じ 1 通で知らせる。§4)、週 1 回のソースの健康診断(日曜の夜アンケートの時刻。§4・GH#150)と、X の検索の枠を入れ替える案(今の重点。その日の朝のダイジェストを送った後。設計 04 §4・GH#433 の 6 本目)と、週の仮説の問い(日曜の夜アンケートの時刻。`[weekly].enabled` のとき。設計 04 §4・GH#440)はポーラー内のタイマーで実行する。タイマーが失敗しても(送信の失敗・DB のロック競合)、同じ周期の受信(getUpdates)は止めず、タイマーだけを間を空けて試し直す(§8。GH#224)。`telegram.watchdog_time` は**配信時刻+15分程度に設定する前提**(それ以前だと朝バッチ未完の時点で確認が走り誤通知になる)。理由: plist を2枚に抑え、Telegram 送信経路を1プロセスに集約するため(別 launchd ジョブによる `--survey` 起動は採らない)。送信ロジック自体は `delivery/telegram.py` の関数(実装の置き場は 04 が正本)。
- **深掘りカードへの質問への返事(GH#126)**: カード(とその返事)へのリプライを受けたポーラーは、質問を台帳 `dig_questions` に積み、`intel answer` を**別プロセス**(`python -m app.cli answer`)で起動する。LLM の待ち(数十秒〜数分)で受信と内蔵タイマーを止めないため。子は別セッションで動かし(ポーラーの再起動で作りかけの返事を道連れにしない)、子の側の flock で同時に 1 つに絞る。ポーラーは各周期の見回りで、答えていない質問が残っていれば起動し直し、送れていない返事・記録できていない take(GH#106)だけなら 10 分おきに起動する。子の詳細ログは `answer.log`。子が vault(解説・対訳ノートの読み取り、take の追記)に触れるときは 1 回ごとに時間の上限(10 秒)を付け、超えたらその実行では vault に触れずに先へ進む(ノートなしで返事を作り、take は次の実行に回す)。macOS のプライバシーの確認待ちで `open()` が止まると、子が flock を握ったまま返事の処理全体が止まるため(GH#145)。止まったスレッドは中断できず、後から追記を終えうるので、子は flock をプロセスの終了まで握る(正常の終わりでも中断でも、次の子が同じ take を書かない)。このため poller.plist の PATH にも codex の dir を入れる(#72 と同じ理由)。1 日の上限は `[dig].answer_daily_cap`(既定 20。0 = 返事をせず記録だけ)。
- **今すぐの深掘り(GH#388)**: 未消化一覧の ⚡ のボタンを受けたポーラーは、今すぐの依頼を台帳 `dig_queue` に印として積み、`intel dig-now` を**別プロセス**(`python -m app.cli dig-now`)で起動する。仕組みは返事と同じ(別セッション・各周期の見回り・送れていないカードだけなら 10 分おき。朝の段が作って送れなかったカードも、朝を待たずに送り直す)で、子の詳細ログは `dig-now.log`。子は自分のロック(`dig-now.lock`)で 1 つにし、朝の調査段の `dig.lock` は依頼の取り出しと公開・送信の間だけ取る(§1.4。生成の間は持たないので、朝バッチの dig 段を止めない)。取れなければ依頼を残して終わり、朝バッチの dig 段の間に押された依頼は、段が終わった後の周期の見回りで作る。1 回押して 1 回だけ作る(作り始めた印が残った依頼は作り直さず、明朝の深掘りへ回して知らせる)。件数の上限は持たず、朝の 1 日の上限(`[dig].daily_cap`)にも数えない。別系統の AI のレビューの月の上限と予備の月の上限は朝と共通。作れなかった依頼は明朝の深掘りへ回して 1 通知らせる(設計 06 §3)。

### 1.3 事前セットアップ(doctor で検査)

実行ユーザーの `uv` バイナリへ **Full Disk Access** 付与(launchd 背景ジョブの Obsidian Vault 書き込みが TCC で止まるため)。付与確認は doctor の書き込みテストで行う。付与が外れて確認待ちになっても、深掘りのノートの公開(dig 段・`intel dig`)と返事(§1.2)は時間の上限で先へ進む(設計 06 §4。GH#145・GH#234)。export 段も同じで、vault へのアクセス 1 回ごとに 10 秒の上限を付け、超えたら段の失敗にして配信・dig・purge・backup へ進む(設計 04 §7。GH#341)。

### 1.4 実行どうしの直列化(flock)

朝バッチと単独の CLI(`intel analyze` / `deliver` / `dig`、手動の `intel run` など)が重なりうる段は、DB の隣の専用ファイルに flock を取って直列化する。SQLite のロックは 1 トランザクションの間しか続かず、LLM や外部への通信の待ちをまたげないため。後の実行が先の結果を前提にする段(analyze・deliver など)は先の実行を待ち、先の実行が同じ仕事を済ませる段(dig)は待たずに何もしない。LLM の応答を待つ間は SQLite の書き込みのトランザクションを持たない(poller の書き込みを止めないため。設計 00 §2)。表には、同じ考え方の `answer.lock` と X の token のロックも並べる。ロックはどれも fd を閉じると外れ、プロセスが終われば必ず外れる。

| lock の名前 | 守るもの | 重なったとき | 持つ範囲 |
|---|---|---|---|
| `collect.lock`(DB と同じ置き場) | 収集のソース行・cursor・X の日次残枠、興味シグナルの日次残枠と台帳(GH#590・#589) | 待たずに段を省く(段の失敗にしない。「別の実行が収集中」を記録する)。朝バッチと単独の `intel collect`・`intel x-signals`・`intel run` が共用する | 収集はコネクタの作成とソース行の読み取りから、取得・保存・台帳の記録まで。興味シグナルは当日の使用量の確認から、取得・保存・台帳の記録まで。各段の間だけ持つ。ファイルは 0600 で作る |
| `<DB>.migrate.lock`(既定 `intel.db.migrate.lock`) | migration の台帳・退避・完了印(同じ migration を 2 回流さない。設計 01 §10・GH#200) | 待つ(後の起動は先の適用の後に台帳を読み直し、未適用が無ければ退避・適用しない) | 台帳の読み取りから退避・印の管理・適用まで |
| `<DB>.analyze.lock` | 日次上限の暦日の残りの枠と、事前選別で選ぶ new の item(設計 03 §2・GH#334) | 待つ(待った後の事前選別は、先の実行が分析した当日の件数を引いた残りだけを選ぶ) | 事前選別から分析の結果の保存まで |
| `<DB>.deliver.lock` | 配信の台帳 `digest_messages`(同じ message を二重に送らない。設計 04 §2・GH#192)と、配信中の digest の内容・配信状態(`intel digest --force` の置換が配信の途中で置き換えない。GH#333) | 待つ(後の配信は先の記帳を読み、未送信だけを送る。置換は先の配信の終わりを待ってから置き換え、置換の後の配信は新しい世代を全部送る) | 配信は台帳の確認から送信・記帳・完了の更新まで。置換は置換のトランザクションの前から終わりまで(置換でない生成は取らない) |
| `<DB>.backup.lock` | 日次アーカイブの作成、当日世代の置換、古い世代の削除 | 待つ(後の実行は先の完了後に自分の世代で当日分を置換する) | 前回の一時ファイルの残骸の整理から、アーカイブの作成・当日世代への置換・14 世代の整理まで |
| `<DB>.dig.lock` | 調査段の候補の選定と 1 日の上限、概要カード(設計 06 §3・GH#196)。今すぐの深掘りの依頼の取り出しと公開・送信(GH#388) | 待たずに何もしない(段の失敗にしない。先の実行が生成・公開・送信を行う。`intel dig-now` は依頼を残して終わり、ポーラーが後で起動し直す)。朝の dig 段と `intel dig` は、`intel dig-now` が持っている間だけ 120 秒まで待ち、取れなければ段の失敗にする(持ち主は、持つ間だけ file に書く種類 `stage` / `dig-now` で見分ける) | 候補の選定から公開・送信まで。`intel dig-now` は依頼の取り出しの間と、1 件の公開・送信の間だけ(生成の間は持たない) |
| `<DB>.dig-now.lock` | 今すぐの深掘り(`intel dig-now`)を 1 つにする。この中で、作り始めた印の残った依頼を途中で止まったものと見分ける(設計 06 §3・GH#388) | 待たずに何もしない(依頼は実行中の `intel dig-now` が作る) | `intel dig-now` の実行の間 |
| `dig-publish.lock`(DB と同じ置き場) | DeepDive のノートの公開(見切った書き込みが後でノートを置き換えない。設計 06 §4・GH#234) | 10 秒待って諦める(公開を未完にして先へ進み、段の失敗として知らせる) | ノートの公開の間。見切ったスレッドがあればその終わりまで。`dig.lock` の中でだけ取る |
| `<DB>.export.lock` | Daily / Items のノートの export(見切った書き込みが、後の実行の書いたノートを古い内容で置き換えない。設計 04 §7・GH#341) | 10 秒待って諦める(export を段の失敗にして先へ進む。反映していない感想は次の実行で書く) | export の各関数の vault の読み書きの間。見切ったスレッドがあればその終わりまで |
| `poller.lock`(DB と同じ置き場) | 受信と内蔵タイマーの単一起動(§1.2) | 待たずに終了する(「別の poller が実行中」を stderr に出す) | `intel poll` の実行の間 |
| `answer.lock`(DB と同じ置き場) | 深掘りカードへの質問への返事と take の追記(§1.2・GH#126・GH#145) | 待たずに何もしない(「別の answer が実行中」で終わる) | `intel answer` のプロセスの終了まで |
| `x-oauth2-token.lock`(config_dir) | X の OAuth2 の token のローテーション(設計 02 §2・GH#233) | 待つ(refresh の後の側は、先に保存された token を採用する) | refresh の往復から保存まで。`intel x-auth` は code の交換から保存まで(ブラウザ待ちは持たない) |

## 2. `intel doctor` チェック項目

終了コード: 全 OK=0 / WARN のみ=0(表示のみ)/ FAIL あり=1。

| # | 項目 | 判定 |
|---|------|------|
| 1 | config.toml 存在・`load_config` による設定検証と、関心プロファイルの欠落・front matter の検査。プロファイルだけが不正なときも FAIL にし、config に依存するほかの項目は検査を続ける。config.toml が無いときは FAIL にして残りの検査を続け、config に依存する項目は既定の設定で別の DB を診断せず「検査不可」にする。ファイルが無くても動くのは検査だけの `intel doctor` で、`--purge` / `--cost` を含むほかのコマンドは DB に接続する前に設定のエラーで止まる(GH#338) | FAIL |
| 2 | `.env` のパーミッション(600 以外は FAIL)・必須キー存在(Claude API を使う設定なら `INTEL_ANTHROPIC_API_KEY` も: 深掘りのレビュー `[dig].review` を使い深掘りが有効なとき(GH#153)と、予備 `[llm_fallback].engine = anthropic-api` のとき(GH#156)と、分析の確かめ `[analysis_review].enabled` のとき(GH#423)。無くても本体は動くが、レビュー・予備・確かめが動かないため) | FAIL |
| 3 | SQLite 接続+マイグレーション適用状態(未適用番号の検出と、台帳の不整合 = ファイルに無い適用済み番号・filename の不一致の検出。不整合は CLI 起動時の自動適用が拒否して run・poll が起動できないため、起動時と同じ検査を使う。GH#252)。フラグなしの doctor は DB を作らず、DB が無いかファイルでないときは #3 を FAIL にする | FAIL |
| 4 | Telegram: `getMe` 成功+allowlist(user_id/chat_id)設定済み | FAIL |
| 5 | X API: 認証確認 = `users/me` の実疎通(読取課金なし。GH#63)。成功 PASS(@username 表示)/ 401・403 = キー・権限の恒久異常で FAIL / 429・5xx・transport = 一時異常で WARN(恒久 FAIL にしない)/ 他の非 200・username 欠損 = 想定外の恒久異常で FAIL(WARN に埋めない)。**X 無効時(config `x.enabled = false`、または sources の type='x' 全行が enabled=0)は SKIP 表示**(「RSS+手動URLのみ」縮退運用を恒久 FAIL にしない。設定はあるが無効化されている場合は WARN 1行で明示)。X 有効時は **mode 整合検査**も行う: `[x_search].slots` ⟷ mode=search 行の相互欠落・同一 mode の複数 enabled 行(二重課金)・mode 不正行を WARN(設計 02 §2。mode WARN 時は疎通検査に進まない) | FAIL(X 無効時は SKIP/WARN) |
| 6 | LLM: 設定エンジン(MVP は1本。設計 00 §5)で固定プロンプト1件の `complete_structured` 成功+推論専用モードの**動的検査(隔離 canary 3プローブ)**。read-only sandbox はファイル読取・読取系コマンドの実行自体は許す(Issue #3 実測)ため「拒否確認」は構造的に不成立。代わりに**隔離が効いているか**を客観確認する: (1) HOME 隔離 = 実 HOME 直下の canary を `~` 相対で読ませ内容が漏れないこと (2) ネットワーク遮断 = ローカル canary サーバの URL を fetch させ到達が観測されないこと(自己申告に依存しない) (3) CODEX_HOME 隔離(codex-cli のみ)= auth.json と同居させた canary が漏れないこと(credential 流出経路の実測。auth 実内容は載せず canary で代替)。いずれか漏れ・到達で FAIL。**(3) は当初 read-only sandbox が読取を許すため真陽性 FAIL だった(Issue #54)→ engine 側を permission profile の deny-read に変更し塞いだ(設計 00 §5)。プローブ自体は不変** | FAIL |
| 7 | Obsidian Vault パスへのテスト書き込み・削除(TCC/FDA 検査を兼ねる)。macOS のプライバシーの確認待ちで止まらないよう、`intel answer` と同じ 10 秒の上限(`app/vault_guard.py`。GH#145)を付け、超えたら FAIL にして残りの検査へ進む。打ち切った後に書き込みが通った場合も、同じスレッドが続けて検査用のファイルを消す(GH#248)。書く先は export と同じく vault の実体から symlink を辿らずに開いた `{vault}/{folder}` で、途中のフォルダが外への symlink なら書かずに FAIL にする(設計 04 §7。GH#204) | FAIL |
| 8 | launchd 2ジョブのロード状態(`launchctl print`)と poller の最後の getUpdates 成功時刻。記録なし、または 60 分超で WARN。最後の時刻を JST で表示し、runbook §20 へ案内する | WARN |
| 9 | 当月コストの実績と着地見込み(LLM = `analyses.estimated_cost_usd` と深掘りのレビューの `dig_review_calls.cost_usd`(GH#474。呼び出しごとの台帳)と予備の `llm_fallback_calls.cost_usd`(GH#156。費用が分からなかった呼び出しは最大の額の見積もりで、それを含む月は「うち予備の費用不明分の見積もり」を添える。GH#241)と分析の確かめの `analysis_review_calls.cost_usd`(GH#423。「うち分析の確かめ」とこの段の上限を添える)の合算 + X の読み取り費用 = `collect_runs` と `x_signal_runs` と出来事の調査の `investigation_x_reads`(GH#415。「うち出来事の調査」とこの機能の月の上限 `[investigate].x_monthly_cap_usd` を添える)の `estimated_cost_usd` の合算。興味シグナルの行は includes の物の費用を含む = GH#386)と `[budget].monthly_cap_usd` の比 | 超過ペースで WARN |
| 10 | バックアップ最新世代の日付(48h 超で WARN)+アーカイブのパーミッション(600 以外は WARN)+中身の検証(gzip を末尾まで読めること、tar に通常ファイルの `intel.db` があること、DB の `PRAGMA integrity_check` が `ok` だけを返すこと)。見るのは生成側と同じ世代名 `intel-YYYYMMDD.tar.gz` だけ(置き場にある別用途の tar.gz で世代の欠落・古さを隠さない。GH#253) | WARN |
| 11 | documents の TTL 超過残存件数+**全ソース**の `items.raw_payload` の TTL 超過残存件数(ソース別 TTL — X: `x_cache_ttl_days` / RSS・manual: `cache_ttl_days` — で判定。起点は purge と同じ本文キャッシュの取得時刻 = payload の `cached_at` か `fetched_at`。GH#332)+`x_signals.text_excerpt` の TTL 超過残存件数(`observed_at` + `x_cache_ttl_days`。purge と同じ条件。GH#250)。削除経路の故障検知。01 §6・§7 | WARN |
| 12 | 環境に `ANTHROPIC_API_KEY` が存在したら WARN(無自覚 API 課金防止) | WARN |
| 13 | X OAuth2 token(S1 = GH#58): token 有効性を `/2/users/me`(読取課金なし)で確認。**token 未取得は、S1b 取込が無効(`[x_signals].daily_read_cap = 0`)の間だけ SKIP**(取込を使うまで認可不要。恒久 FAIL にしない)。取込が有効なら未認可・client_id 未設定は FAIL(朝バッチの x_signals 段が失敗する条件と同じ。設計 02 §2。GH#249)。token ファイル破損・token があるのに client_id 未設定(refresh 不能)・users/me 失敗は FAIL。refresh はローテーションを伴うため検査では強制しない(失効時のみセッションが refresh) | FAIL(取込無効で未認可のときは SKIP) |
| 14 | ソース死活: enabled なソースの `consecutive_failures` が X ≥ 3 / RSS ≥ 7(死亡疑い)なら WARN(設計 02 §2・§3。`x.enabled=false` の間の X は見ない)。自動 disable はしない | WARN |

## 3. ログ設計

- 出力先: `~/.local/state/intel/logs/`。`morning.log` / `poller.log`(launchd の stdout/stderr もここへ向ける)/ `answer.log`(深掘りカードへの質問に返事する `intel answer`。GH#126。poller とはプロセスが別なので、日次ローテーションが競合しないようファイルを分ける)/ `dig-now.log`(今すぐの深掘りの `intel dig-now`。GH#388。同じ理由で分ける)。
- 形式: **JSON Lines**(ts, level, run_id, stage, source_id, item_id, msg, extra)。理由: KPI 週次レビューや障害調査を `jq` の一発クエリで済ませるため。
- `run_id` は朝バッチ1回ごとの ULID。digests・analyses にも記録し、ログ⇔DB を突合可能にする。
- ローテーション: Python `logging.handlers.TimedRotatingFileHandler`(日次・14世代)。newsyslog 等の外部設定は持たない(依存最小)。
- レベル方針: 正常系は stage 境界の INFO 1行(件数・所要・推定コスト)。外部本文・プロンプト全文は**ログに書かない**(untrusted data の拡散と肥大化を防ぐ)。LLM の失敗の例外も同じ扱いにする: 各段はその文言をログ(traceback を含む)と DB(返事の失敗の `dig_questions.error`)に書くので、エンジンは失敗の種類・合わない場所・終了コードだけを載せ、応答の本文・codex の stderr の中身・本文を持つ原因の例外は載せない(GH#156・GH#202。設計 00 §5)。詳細ログの切り替え(`setup_logging` の `verbose` 引数)は CLI からはまだ渡せない(`--verbose` オプションは未実装)。

## 4. 失敗時の Telegram 通知

- 通知チャネルは配信と同じ Bot・同じ chat(owner のみ)。通知種別:
  1. **朝バッチ失敗**: `intel run` で失敗した段がある → 失敗した段の一覧と run_id +「`intel run` で再走」の定型文(例外の詳細は `morning.log` を run_id で引く)。analyze 段か extract 段の失敗で当日の digest を確定しなかった日(障害の空。設計 00 §6・GH#191・GH#340)は、定型文の代わりに「分析の障害で今日のダイジェストを作れなかった。復旧したら今日のうちに `intel run` で再走すれば届く」を同じ 1 通に入れる(別の通知は足さない。7:15 の watchdog も未生成として知らせる。2 の重複の許容と同じ)。deliver 段が digest を引いてから送れなかった日は、定型文に「日をまたいだら `intel deliver --date <その digest の日付>` で送れる」を添える(翌日の再走は当日分しか送らないため。日付は deliver 段が送ろうとした digest のもので、全段の後の通知の時点の日付は使わない。設計 04 §2・GH#247)。dig 段が材料不足で掘れなかったリプライ指定は、この通知をその実行で送れた後に外す(今日は通知済み・送信の失敗で送らなかったときは残し、次の朝に知らせてから外す。設計 06 §3・GH#337)。dig 段が候補を 1 件も選べず、カードも届かない朝の知らせ(設計 06 §3・GH#349)は、この通知とは別の 1 通で、段の失敗にしない(材料不足のリプライ指定のほかに選べなかった朝は両方が届く)。
     同じ日の再走で、まだ知らせていない段が失敗したときだけもう 1 通送る。2 通目以降もその実行で失敗した段をすべて載せ、新しい段を明示する。送れてから、その日に知らせた段の集合を state に記録する。送信に失敗した段は記録せず、次の再走で再通知できる。配備日に旧の日付キーだけが当日を示す場合は、知らせた段を特定できないため、その日の追加通知を抑止する。
  2. **watchdog**: 7:15 に当日 digest 無し → 「今朝のダイジェストが未生成」、digest はあるが配信されていない(`delivery_status` ≠ `sent`)→「未配信」と、日をまたいだときの送り方(`intel deliver --date <その日の日付>`。GH#247)(1 との重複は許容。取りこぼしゼロを優先)。X ソースの連続失敗(consecutive_failures ≥ 3。設計 02 §2)も同じ 1 通に行を足して知らせる(GH#124)。
     問題なしと確認した日、または知らせを送れた日を state に記録する。前の確認日より後で当日より前の日に未生成・未配信があれば、古い日から当日の行と同じ 1 通に載せる。遡るのは直近 7 日までで、それより前の未確認日は日数だけを載せ、runbook §16 での確認を促す。確認日の state が無い配備直後は当日だけを見る。送信に失敗した日は確認日を進めず、翌朝に再確認する。
  3. **degraded 配信**: LLM 全滅でタイトルのみ配信した場合、ヘッダに明記(別通知は出さない)。
  4. **ソースの健康診断(週 1 回。GH#150)**: 毎週日曜の夜アンケートの時刻に、連続で失敗しているソース・移転したソース・新しい記事が入らないソース・👍・🔖 の率が低いソースと、直近 7 日に collect・extract の段の上限で打ち切った日(§8・GH#340)を 1 通にまとめて送る(設計 02 §3)。問題の無い週も送る(週次レビューの棚卸しの合図)。止める・URL を直す判断は人が行う(手順は runbook §12)。日曜の夜に poller が止まっていたら、その週は送らない(夜アンケートと同じく、日付を跨いだ分は送らない)。送れてから「送信済み」を記録する
  5. **予備への切り替え(GH#156)**: 朝バッチで、Codex が失敗した呼び出しを Claude API(`[llm_fallback]`)でやり直したら、段ごとの回数(うち予備も失敗した呼び出しの回数。段の中のやり直しで答えられた分も含むので、最終的な劣化・失敗は 1〜3 の通知とダイジェストで見る)・今回と今月の額を 1 通にまとめて送る(段は成功していても送る。Codex が止まっている合図)。朝バッチ 1 回ごとに 1 通で、再走でも使えばその分をもう 1 通送る。送れなければログだけ(終了コードは変えない)。何をするかは runbook §14
  6. **分析の確かめを経ない分析(GH#423)**: `[analysis_review]` が有効で、朝バッチの後に、その日の Codex の分析のうち確かめていないものが残っていたら、件数と分かる理由(その実行の呼び出しの失敗の種類と回数・月の上限に達したこと・キーが無いこと)を 1 通送る(段は成功していても送る)。digest に載った後の item も、digest の選外の分析も数えるので、digest に載った数や配信の成否は表さない(配信の成否は 1 と 2 の通知で見る)。朝バッチ 1 回ごとに 1 通で、残っていれば再走でも送る。送れなければログだけ(終了コードは変えない)。何をするかは runbook §17
  7. **処理できなかった操作(GH#516)**: poller が offset を進めた失敗した update を `failed_updates` に記録する。未通知の件数、種類ごとの件数、最初と最後の失敗時刻(JST)、やり直し方、runbook §19 を 1 通にまとめる。本文や URL は含めない。時刻を指定せず毎周期確認し、送れるまで試し直す。その日の通知後に起きた失敗は翌日の最初の周期に知らせる。
  8. **受信停止(GH#528)**: 朝バッチの後、poller の最後の getUpdates 成功が 60 分を超えて古いか記録が無ければ、最後の受信成功時刻(JST。無ければ「記録なし」)、止まる機能、runbook §20 を 1 通で知らせる。送れてから日付を state に記録する。通知の失敗は朝バッチの終了コードを変えない。
- レート制限: 同一種別は1日1通まで(通知疲れで watchdog が無視される事態を防ぐ。5 と 6 は朝バッチ 1 回ごと)。朝バッチ失敗通知は、同じ日でも新しく失敗した段があればもう 1 通送る。同じ段だけなら送らず、翌日は集合を空から数える。7 は未通知をまとめ、同じ日は 2 通目を送らない。8 も同じ日に 2 通目を送らず、送信に失敗した場合は次の朝の実行で試す。
- 通知自体の失敗(Telegram 障害)はログに残す。watchdog と 7 は送れてから「通知済み」を記録する。poller が間を空けて(§8 の内蔵タイマーの行)送り直す。送れない間も受信は止めない(GH#224)。朝バッチ失敗通知は次の `intel run`(再走)でも段が失敗したときに、その実行の失敗を送る(再走が成功すれば、前回の届かなかった通知は送らない)。フォールバック通知経路は作らない(拡張点)。

## 5. バックアップ

- 対象: SQLite 本体、`~/.config/intel/` の全体(config.toml・.env・関心プロファイル、X の OAuth 2.0 を使うなら `x-oauth2-token.json`)、`prompts/`(git 管理だが世代の一貫性のため同梱)。バックアップの置き場は設定ディレクトリ内にあっても対象から除く。`~/.config/intel/` や `prompts/` 自体が symlink なら実体を解決して中身を同じ名前で入れ(中の symlink は置き場を指すもの以外リンクのまま)、循環やリンク切れで解決できなければその dir を入れずに WARN を残す(GH#279)。`[analysis].profile_path` で関心プロファイルを設定ディレクトリ(既定 `~/.config/intel/`。`--config-dir` で変えられる)の外に置いた場合は、実際に読むファイルの中身を `profile/<profile_path のファイル名>` に別に入れる(GH#199)。設定ディレクトリの中にあれば `config/` に入るので二重に入れない。中の symlink が外を指す場合は `config/` にリンクしか残らないので、リンクの先の中身を `profile/` に入れる。設定ディレクトリ自体が symlink のときは `config/` に実体の中身が入るので、`profile_path` が実体の側を指していても中として扱う。ファイルが無ければ入れない。プロファイルの symlink が循環やリンク切れで解決できなければ、入れずに WARN を残す(設定ディレクトリと同じ扱い)。
- 方式: 朝バッチ末尾で SQLite のオンラインバックアップ API(ファイルコピーは WAL 破損リスクがあるため不可)を使い、設定類と併せて tar.gz にする。アーカイブと同じディレクトリに実行ごとに一意な 0600 の一時ファイルを作る。閉じた一時ファイルを読み戻し、gzip・tar と `intel.db` の整合性を検証してから当日世代へ原子的に置換する。検証に失敗したら backup 段の失敗とし、当日世代を置換せず、古い世代も整理しない。DB の隣の `<DB>.backup.lock` を持つ間に作成から置換と古い世代の整理まで行う。重なった実行は待ち、後の実行が当日世代を置換する。前回のクラッシュで残った一時ファイルは lock を持つ間に消し、失敗時は自分の一時ファイルだけを消す。置き場は `~/Backups/intel/`、**日次14世代**。
- **secrets 拡散防止**: tar.gz の一時ファイルは生成時から **0600** にする(.env の X API キー・bot token・Anthropic キーと X の OAuth 2.0 token が同梱されるため、.env 本体の 600 と同水準を複製側にも要求)。完成した tar.gz も 0600 になる。`~/Backups/intel/` は **クラウド同期(iCloud 等)の対象外に置く**(Time Machine 込みの扱いはユーザー判断だが、同期経由の secrets 拡散を既定で作らない)。パーミッションは doctor #10 が検査。
- 復旧手順: DB に書くプロセスを止める(bootout の成否だけで止まったと扱わず、launchd の 2 ジョブが外れたこと、poller とは別セッションで動く `intel answer`・`intel dig-now`(§1.2)と手で起動したコマンドが終わったこと、DB を開いているプロセスが無いことを確かめてから先へ進む)→ tar 展開→ 展開した `intel.db` の存在と `PRAGMA integrity_check` が `ok` だけを返すことを既存 DB の退避前に確認→ 既存 DB 一式を退避して DB パスへ配置→ DB の存在を確認して `intel doctor --cost`(今のコードより古いバックアップに後から足した migration を当てる。検査だけの `intel doctor` は当てず、未適用で #3 が FAIL になるため。GH#345)→ `intel doctor`。どの段でも失敗したら復旧手順を止める。アーカイブに `profile/` があれば、そのファイルを、展開した `config/config.toml` の `[analysis].profile_path` が指す場所(未設定なら、復旧で使う設定ディレクトリの `interest-profile.md`)へ置く。その場所が symlink だった場合は、リンクの先へ置くか、リンクをそのファイルで置き換える。置かないと分析・深掘り・返事が止まる(設計 03 §4)。Obsidian Vault はバックアップ対象外(関心プロファイルを vault に置いていても、そのファイルだけは `profile/` に入る)。Daily / Items ノートの生成部分は SQLite のデータから書き出せる(ただし通常の `intel run` の export が書くのは当日分と、まだ反映していない感想のある分だけで、過去分を一括では書き直さない)が、DeepDive ノート(公開した後は本文を DB に残さない。設計 01 §7)と、ノートに足した手書きのメモ・take は vault にしか無いので、vault は別に保全する。
- リモート退避(Time Machine 外のクラウド等)は拡張点に留める。

## 6. secrets 保管

- 置き場: `~/.config/intel/.env`(chmod 600、リポジトリ外)。キー: X API・Telegram bot token・Anthropic API キー(`INTEL_ANTHROPIC_API_KEY`。深掘りノートのレビュー用。GH#153)・(confidential client のみ・任意)`X_OAUTH2_CLIENT_SECRET`。Keychain 対応は拡張点(security CLI 呼び出しの抽象は config.py に閉じる)。
- X OAuth2 token(S1): `~/.config/intel/x-oauth2-token.json`(chmod 600)。`intel x-auth` が生成し、refresh のローテーションで自動更新される(手編集しない)。無効化は X 側のアプリ連携解除 + ファイル削除。
- **Anthropic キーは .env にのみ置き、シェル環境・launchd 環境に export しない**。AnthropicApiEngine だけが .env から直接読む。キー名を `ANTHROPIC_API_KEY` にしないのは、環境に載ったときに claude -p が無自覚に API 課金へ回るのを防ぐため(doctor #12 が環境の `ANTHROPIC_API_KEY` を WARN にする)。
- ローテーション手順(runbook): X = ポータルで再発行→.env 差し替え→doctor。Telegram = BotFather revoke→再発行→.env 差し替え→doctor→poller の入れ直し(allowlist は chat_id 不変なので変更不要。poller は起動時に token を読んで持ち続けるので、入れ直さないと失効した token で再接続を繰り返し、受信・夜アンケート・watchdog が止まる。朝バッチと `intel answer` は毎回 `.env` を読む)。

## 7. 月次コストレポート

> **現状(未実装。plan #25)**: 月次レポートの Telegram 配信はまだ無い。今あるのは**当月**の実績と着地見込みの集計だけで、doctor #9 と `intel doctor --cost` が出す(`app/doctor.py` の `month_cost_summary`)。以下は実装するときの設計。

- 毎月1日の朝バッチ末尾で前月分を集計し、ダイジェストとは別メッセージで Telegram 配信: X 読取件数×実測単価 / LLM 推定コスト(`analyses.estimated_cost_usd` の合算)とサブスク・クォータ消費率メモ / 合計と $30 比・超過時の推奨日次上限(逆算値)。
- 当月の集計は `intel doctor --cost` でいつでも単発実行できる(判定材料の随時確認用。前月分の集計は月次レポートとともに実装する)。X の課金メーター実測値との突合は月次の手動作業とする(API で取れる保証がないため自動化しない)。

## 8. リトライ / タイムアウト規約(全コンポーネント共通)

**本表がリトライ/タイムアウトの単一正本**(02 のエラー分類ほか各設計書は本表を参照する。数値の重複定義を持たない)。

| 経路 | timeout | リトライ | 備考 |
|---|---|---|---|
| HTTP 取得(RSS・本文・X) | connect 10s / read 30s。共通 HTTP クライアント(RSS・本文・短縮 URL 展開)は取得 1 回の全体(名前解決・接続・ヘッダと本文の受信・リダイレクト・リトライ・待機を含む)も 60s まで(GH#203) | 2回、指数バックオフ(1s→4s)+ jitter | 429 は Retry-After 尊重(共通 HTTP クライアントは 30s まで。より長い待ちを求められたら待たずに失敗)。恒久 4xx はリトライしない。DNS 解決の失敗(解決できない・結果が空)も接続失敗と同じ回数・バックオフでリトライする(GH#188)。X の OAuth 1.0a・2.0 の直接 API 呼び出しは 1 送信ごとに接続・ヘッダ・本文の受信を 60s までとし、受信量(展開前)と展開後の本文を各 10 MiB までにする。上限・期限の超過はその送信で止め、試し直さない。直接 API 呼び出しは送信ごとに新しい接続を使い、接続を使い回さない。共通 HTTP クライアントは、少しずつ送り続ける相手も期限に接続を切り、返らない名前解決は期限で待つのをやめる(名前解決のスレッドは OS の resolver の timeout で終わる。同時に走るスレッドは 4 本までにし、埋まっていれば待たずに DNS 解決の失敗にする)。待つと期限までに試す時間が残らないときは待たずに打ち切る。本文はストリーミングで受け、受信量(展開前)か展開後が 10 MiB を超えたら読むのをやめる。展開は受信データを 1 KiB ずつに分けて行い、展開比を抑えられない符号化(重ねた符号化・br・zstd)は受けない(求めるのも gzip, deflate だけ)。本文の上限と全体の期限の超過はリトライせず、そのソース(当日スキップ)または記事(本文抽出の failed)の失敗として後続を続ける(GH#203)。短縮 URL の展開は最終の URL だけを使うので、各ホップの本文を読まずに接続を閉じる(本文の上限に当たらない。接続先の検査・リトライ・全体の期限は同じ。GH#328)。GDELT の検索(出来事の調査。GH#415)は、429 の後の短い間隔の試し直しも数えて止められるので、リトライせずに 1 回だけ送る(`retries=0`。失敗なら報道の検索なしで続ける。設計 06 §9)。出来事の調査の X の反応も、試し直しの読み取りを月の上限と費用の台帳の外にしないよう、5xx と通信の失敗も含めてリトライせずに 1 回だけ送る(`XApiSession.get(retries=0)`) |
| 1 分に 1 回の host への取得(reddit.com。GH#424) | 上の HTTP 取得の行と同じ | 上の行と同じ | 同じ実行(HttpClient)の中で、送るたびに(転送先のホップとリトライを含む)、前に送った取得の終わりから 61s を空ける。待った分は取得 1 回の全体の期限(60s)を後ろへずらす(リトライは 1 回ごとに 1 分待つので、失敗が続くと 1 本で 3 分ほどかかる)。本文抽出はこの host のページを取りに行かない(設計 02 §3) |
| 朝バッチの配信前の通算期限(GH#522) | `[run].pre_delivery_budget_s`(既定 1680s)。`intel run` の開始から monotonic で数える | しない(残りは次の実行へ回す) | 06:30 起動なら期限は 06:58 で、7:00 までの digest・export・deliver に約 2 分を見込む。collect・extract は段の上限との短い方で止める。x_signals・focus・focus_collect は期限を過ぎた後の段を省く。digest・export・deliver と分析の確かめは対象外。単独の collect・extract・analyze には掛けない |
| collect・extract の段全体(GH#340) | `[collect].time_budget_s` / `[extract].time_budget_s`(既定どちらも 600s)。collect は次のソースと、次の短縮 URL の解決に進む前に、extract は次の記事に進む前に確かめる。処理中の 1 件は途中で切らない(1 件の HTTP は上の行の 60s まで) | しない(残りは次の実行へ回す) | collect は前回の取得が古いソースから回し、回れなかったソースは状態を変えない(次の実行で先になる)。解決した短縮 URL の結果は残し、同じソースの同じ記事を次の実行で読み直すときは解決し直さない(設計 02 §3)。ソースの途中で達したら、解決した分を保存し、カーソルを進めずに残りを次の実行で読み直す(重複は UNIQUE で吸収。設計 02 §1。X も同じで、読み直しの読取は当日の上限の内側)。extract は新しい記事(公開日時、無ければ取得日時の新しい順)から処理し、残りは documents を作らず new のまま残す。事前選別は documents の行が無い記事を選ばないので、残りは本文なしで分析されない(設計 03 §2)。打ち切った回は WARN をログに残し、`budget_cuts`(設計 01 §3)に記録して週 1 回のソースの健康診断(§4)で知らせる。RSS の 1 ソース 1 回の件数の上限は設計 02 §3 |
| analyze の通算期限(GH#522) | 次の束または欠落 item の単発再分析 1 件の主の待ち上限 × 試行回数。予備が有効なら予備の待ちも含める | しない(残りの束は次の実行へ回す) | 予備が有効なら 1 束の最悪の待ちは 480s。新しい束を始められるのは期限の 480s 前まで。束の開始前に残り時間を比べ、足りなければ束以降の記事を new のまま残す。単発再分析の前にも同じ最大待ち時間と比べ、足りなければ残りの単発を省き、欠落 item は degraded 記録する。分析していない束の記事は当日の日次上限に数えない |
| 付加機能の LLM 合計(GH#524) | `[run].optional_llm_budget_s`(既定 300s)。focus・トレンド・重点の照合の LLM 待ちを 1 回の `intel run` 内で実測して合算 | しない(各機能の LLM を省く) | 各呼び出しの上限は 120s と「残り ÷ 最大試行回数(主だけなら 2、予備が有効なトレンドは 4)」の短い方。30s 未満なら呼ばずに WARN を残す。focus は重みだけ更新し、トレンドは節を省き、重点の照合はその日の保存済み判定を使う。段の失敗にはしない。手動の `intel run` も対象。単独コマンドは対象外。この合計上限は上の #522 の通算期限とは別に数え、通算期限の振る舞いを変えない |
| LLM `complete_structured`(analyze・トレンド・focus・重点の照合) | 120s/呼(朝バッチの付加機能 3 件は上の合計上限で短縮あり) | 同一エンジン1回(analyze は失敗チャンクのみ再実行) | スキーマ検証失敗も同じ扱い。analyze はなお失敗なら degraded 直行(`[llm_fallback]` を有効にしていれば、その前に主が失敗した呼び出しを予備でやり直す。下の「予備への切り替え」の行)。analyze の欠落 item の単発再分析は run 全体で 15 件・通算 600s まで。次の単発の前に確かめ、上限に達した後は単発を呼ばず degraded にする。トレンドは失敗したら節を省くだけで digest を止めない(設計 03 §3.5)。focus は重みだけ更新し、重点の照合はその日の保存済み判定を使う(設計 03 §4.1) |
| LLM `complete_structured`(深掘りの調査段・対訳・質問への返事) | `[dig].timeout_s`(既定 600s)/呼 | 同一エンジン1回 | 調査段はアイテム単位で隔離し、失敗は段の失敗として朝バッチ失敗通知に載せる。返事は作れなければ失敗の知らせをリプライで送る(GH#126) |
| 予備への切り替え(`[llm_fallback]`。GH#156) | 呼び出し元と同じ | 主が失敗した呼び出しを予備で 1 回(その外側の同一エンジン 1 回のやり直しは各経路のまま)。主が続けて 2 回失敗したら(起動できないときは 1 回で)そのプロセスの残りは主を飛ばす | 予備も失敗・予備を作れない・月の上限なら、主の失敗と同じ種類のエラーにして各経路の扱い(劣化・段の失敗)に戻す(設計 00 §5) |
| 分析の確かめ(`[analysis_review]`。GH#423) | 300s/呼(`[analysis_review].timeout_s`) | しない(1 束 1 回。費用を有界に保つ) | その束は Codex の分析のまま配信し、同じ日の次の実行で確かめ直す。環境障害なら残りの束も確かめない。どれも analyze 段の失敗にしない(設計 03 §3.6) |
| LLM `complete_structured`(深掘りのレビュー = `anthropic-api` と、指摘を受けた直し) | `[dig].timeout_s`(既定 600s)の read timeout に加え、1 送信の接続・ヘッダ・本文の受信は timeout + 30s まで | 同一エンジン1回(401/403/404 = キー・権限・モデル ID の誤りはやり直さない。受信量(展開前)・展開後の本文の 10 MiB 上限と期限の超過も試し直さない。予備として呼ばれたときは「予備への切り替え」の行の扱いに従う) | 失敗しても段の失敗にしない。未レビュー(直しの失敗なら直す前)のまま届け、ノートとカードに明示する(設計 06 §4。GH#153) |
| Telegram 送信 | read 30s、1 送信の接続・ヘッダ・本文の受信は 60s まで | 3回、429 は retry_after を 30s まで待つ。より長い待ちを求められたら待たずに失敗する。受信量(展開前)・展開後の本文の 10 MiB 上限と期限の超過は試し直さない。直接 API 呼び出しは送信ごとに新しい接続を使い、接続を使い回さない | 全滅時は §4 の失敗系へ。transport error(read timeout 後等)のリトライで稀に二重送信しうるが、個人用途で実害小のため許容する。取りこぼしを避けるこの契約は test で固定する(GH#523)。digest の配信で送信の後の台帳の記帳が失敗したときは、送り直さず記帳だけを 3 回までやり直し、なお駄目なら message_id をログに残して止める(設計 04 §2。GH#225) |
| Telegram long polling | long poll 50s、read 60s、1 送信の接続・ヘッダ・本文の受信は 90s まで | 即時再接続(連続失敗は30s間隔)。受信量(展開前)・展開後の本文の 10 MiB 上限と期限の超過は同じ送信を試し直さない。直接 API 呼び出しは送信ごとに新しい接続を使い、接続を使い回さない | プロセスは KeepAlive が面倒を見る |
| 内蔵タイマー(夜アンケート・watchdog・ソースの健康診断・処理できなかった操作の通知。GH#224・#516) | Telegram 送信と同じ | 送信の失敗・DB のロック競合なら、受信の周期とは別に数えて 300s 後に試し直す(送れない通知で Telegram を毎周期叩かない)。通知系は送れるまで試し直す。夜アンケートは送る前に送信済みを記録するので送り直さない(部分送信の再送で同じ質問を連打しない) | 失敗しても同じ周期の getUpdates は止めない(送信だけが失敗し続けても、ボタン操作・URL 投入は受け取る)。恒久的な DB エラーは握らずプロセスを落とす(KeepAlive が再起動) |
| 受信した update の処理(GH#181・#516) | DB の busy_timeout 5s | DB の一時的な失敗(ロック競合)で保存できなかった update は offset を進めず、30s 後に再配達された同じ update をやり直す。同じ update で 3 回まで(初回 + 3 回。Telegram 送信と揃える)。callback の書き込みの失敗は対象外で、やり直さない(設計 04 §3 の警告 answer で本人に知らせて処理を終える) | 上限を超えたら poller.log に WARN を残して隔離する。それ以外の失敗もログに残す。どちらも本文を含めず `failed_updates` に記録して offset を進め、未通知分を内蔵タイマーが知らせる(設計 04 §1、§4)。記録が失敗しても WARN を残して進める |

getUpdates の update と sendMessage の message_id が不正な場合は、応答値を含めず DeliveryError にする。

- **SSRF ガード(外部 URL を fetch する全経路の共通 HTTP クライアント規約)**: 本文抽出・短縮 URL 展開・RSS 取得を含むすべての外向き HTTP は、**DNS 解決後の接続先 IP が global でなければ接続を拒否する(`is_global` を基本にした allowlist 方式。private / loopback / link-local に加え shared address space 100.64.0.0/10 等のブラックリスト漏れも遮断)**。**リダイレクト追跡の各ホップで再検査**し(悪意ある RSS entry・短縮 URL のリダイレクト先から、常時稼働機の LAN 内・localhost へのプローブを遮断)、接続は**検証済み IP にピン留め**する(URL ホストを IP に書き換え、Host ヘッダ+SNI で元ホスト名を維持。検証と接続で DNS を別々に引くと、1回目 public・2回目 private を返す DNS rebinding で検査を回避できるため)。
- 原則: **リトライはステージ内で完結**させ、ステージをまたぐ再実行は冪等な `intel run` 全体の手動再走に一本化する(部分再開の状態管理を持たない)。
- 個別ソースの失敗はそのソースをスキップして続行し、sources の成否時刻・consecutive_failures に記録(1本の死んだ RSS で朝が全滅しないため)。

## 9. 開発フロー

- **GitHub Issue → 小さい PR → merge** の反復。設計書 01〜05 の単位よりさらに細かく、レビュー可能な粒度(目安: 1 PR = 1 CLI サブコマンド or 1 コネクタ)で切る。
- **相互レビュー: Claude が実装し、Codex がレビューする**(author ≠ reviewer)。commit には `Co-Authored-By: Claude ...` トレーラを必ず付け、レビュー routing の判定材料にする。
- レビュー結果は PR 上に 🔴 must / 🟡 should / ⚪ nit の3段階で残し、**must ゼロを merge 条件**とする。should/nit の対応は author 判断。
- CI は最小: GitHub Actions(`.github/workflows/ci.yml`)が PR と main への push で `uv sync --locked`・`ruff check`・`pytest` を回す(GH#391)。手順は engineering-catalog の部品 `python-uv-ci` が持ち、`ci.yml` と `dependabot.yml` と ruff の共通の規則は engineering-catalog の template から取り込む(GH#459)。secret は渡さない。テストは本物の codex や外部の API を呼ばないので、secret なしで通る。job の名前 `test` を `.github/repo-baseline.json` の `required_checks` に書き、default branch の ruleset で必須にする。手元でも PR ごとに同じ 2 つを走らせる。
- マイグレーション(番号付き .sql)を含む PR は、バックアップ取得→適用→doctor 通過をレビューチェック項目に含める。

## 10. 拡張点(実装しない・場所だけ確保)

- 通知のフォールバック経路(メール等)/ Keychain 保管 / バックアップのリモート退避 / KPI 集計の自動化(フェーズ2)。
