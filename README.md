# signal-forge

X・RSS・手動で投げた URL を、毎朝 10 件以内の日本語ダイジェストにまとめる個人用のインテリジェンス基盤。受け取りは Telegram、蓄積は Obsidian。フルスクラッチだが徹底的に最小の構成(A-lite)で、自宅の Mac の launchd で無人で動かす。

解く痛みは 2 つ。情報収集の巡回(約 1 時間/日、主に X)にかかる時間を縮めることと、「後で読む」の未読負債をなくすこと。見逃し防止は目的にしない。企画の詳細は [docs/PROPOSAL.md](docs/PROPOSAL.md)。

## 今の状態

MVP(A-lite)は稼働中。フェーズ 2 として、気になった記事を AI が調べてノートにする「深掘り」を実装している。

進捗の正本は GitHub Issues と repo の外のナレッジツールにあり、この README には書かない。

## しくみ

```text
 X API(任意) / RSS
        │
        ▼
 朝バッチ  intel run(launchd。既定 06:30 起動)
   collect → x_signals → focus → focus_collect → extract → analyze → digest → export → deliver → dig → weekly → purge → backup
                                                                        │         │        │
                                                                        ▼         ▼        ▼
                                                                  Obsidian    Telegram   DeepDive ノート(vault)
                                                                  vault      (ダイジェスト) + 概要カード(Telegram)
        ▲
        │ 読み書き(2 つのプロセスは SQLite を介してだけやり取りする)
        ▼
 SQLite(正本)
        ▲
        │ 読み書き
        ▼
 受信デーモン  intel poll(launchd KeepAlive で常駐。Telegram の long polling)
   受ける: ボタン / URL / ダイジェストへの感想 / 夜の回答と深掘りの指定 / 深掘りカードへの質問 / 仮説への補足
   内蔵タイマー: 夜の未消化一覧と追い掛け(既定 21:30)/ watchdog(既定 07:15)/ 処理できなかった操作の通知(毎周期、1 日 1 通)/ ソースの健康診断・読んだのまとめ確認・週の仮説の問い(日曜の夜)
   質問 → intel answer(別プロセス)→ Telegram のリプライで返事
   今すぐの深掘り → intel dig-now(別プロセス)→ 解説ノートと概要カード
   記事の和訳 → intel translate(別プロセス)→ Telegram のリプライで和訳
```

- **朝バッチ `intel run`**: 上の段を順に実行して終わる。段の順序の正本は [設計 00 §2](docs/design/00-architecture.md)。
  - x_signals は `[x_signals].daily_read_cap > 0`、focus は `[focus].enabled`、dig は `[dig].daily_cap > 0`、weekly は `[weekly].enabled` のときだけ動く(weekly が仮説を作るのは日曜だけ)。deliver は Telegram が完全に未設定(`owner_chat_id` も bot token も無い)なら WARN を出して飛ばす。片方だけの設定は設定ミスとして deliver 段が失敗する。
  - 段の失敗はその段で止め、後の段は続ける。失敗した段があれば(Telegram が完全に未設定でなければ)Telegram に知らせ、exit 1 で終わる。
  - 段に入る前の起動(DB への接続・migration の適用・ログの準備)で落ちたときも、例外の型の名前を Telegram に知らせて終わる([runbook §22](ops/runbook.md#22-朝バッチが起動で落ちたと知らされたときgh751))。
  - 朝の実行後、poller が 60 分以上受信できていなければ、最後の受信成功時刻(JST)を Telegram に知らせる。更新の後に poller を入れ直し忘れたときも知らせる。同じ日は 1 通だけ。doctor #8 でも確認できる。[復旧手順](ops/runbook.md#20-受信デーモンの停止を知らされたときgh528)。
  - export を deliver より前に置くので、Telegram が失敗しても Obsidian への蓄積は済む。
  - 冪等なので再実行してよい。配信済みのダイジェストは送り直さない(`--force` を付けたときを除く)。
  - analyze 段が失敗して載せる記事が無い日は、空のダイジェストを作らず送らない。失敗の知らせにそう出るので、直してから同じ日のうちに再実行すれば届く。
- **受信デーモン `intel poll`**: Telegram から次のものを受けて DB に記録する。
  - 反応ボタン(👍 価値あり / 🔖 深掘り / ✅ 既知 / 👎 不要)と、本文のある記事の ⚡ 今すぐ深掘りと、日本語以外の Web の記事の 🇯🇵 和訳(X の投稿には付かない。1 日 20 件まで。[設計 06 §10](docs/design/06-deepdive-experience.md))。
  - 気に入った記事の ⭐ 保存版。朝の記事・深掘りカード・夜の追い掛けと、和訳・📖 詳しく・感想や質問への返事のどれからでも付けられ、もう一度押すと外れる([設計 06 §11](docs/design/06-deepdive-experience.md))。後から似た記事や情報を AI に探してもらうときは、先に `intel kept` の一覧を読ませる。
  - ヘッダの「📰 今日の IT ニュース」の出来事の「🔎 N」(出来事の調査)。poller が `intel dig-now` を別プロセスで起動し、報じた記事・検索した報道・X の反応をまとめた調査のカードとノートが数分で届く([設計 06 §9](docs/design/06-deepdive-experience.md))。
  - URL のメッセージ。手動投入として items に入り、翌朝のダイジェストで分析される。
  - ダイジェストの記事・ヘッダへのリプライ(感想)。翌朝の export で Obsidian の Items / Daily ノートに反映する。
  - 夜アンケートの回答(2026-11-22 までに送った質問)と、未消化一覧へのリプライ(深掘りの指定)と、一覧のボタン(⚡ 今すぐ・✅ 読んだ・👎 不要。前に送った一覧の ⏭️ 外すも受け付ける)。
  - X の検索の枠を入れ替える案のボタン。話題が今の重点に入ると、朝のダイジェストの後に案が届き、「N と入れ替える」を押したときだけ、次の朝から検索の枠の N 本目がその話題の検索になる。重点から外れたら元に戻る([設計 03 §4.1](docs/design/03-analysis-ranking.md)・ADR 0001)。
  - 週の仮説の問いのボタン(⭕ そう / ❌ ちがう / 🤷 どちらとも)と、問いへのリプライ(補足)。今の重点の問いの ❌ ちがう は 🎯 外すと同じ。関心が移った・飽きたの問いに ⭕ そう と答えると、関心プロファイルに足す 1 行の案が届き、「✅ 足す」を押したときだけ足す([設計 03 §4.2](docs/design/03-analysis-ranking.md))。
  - 深掘りカードとその返事へのリプライ。感想として記録し、1 日の上限(`[dig].answer_daily_cap`)の内なら質問として返事を作る。
  - 内蔵タイマーで夜の未消化一覧・追い掛けと watchdog を送る(夜アンケートの 2 問は 2026-11-22 で送るのをやめた。巡回は日曜の夜の週の仮説の問いで確かめる。`[weekly].enabled` のとき)。時刻は config の `[telegram].survey_time` / `watchdog_time` で変えられる(上の時刻は既定値)。watchdog は、当日のダイジェストが未生成・未配信のときと、X ソースが続けて失敗しているとき(X を有効にしている場合。[設計 02 §2](docs/design/02-connectors.md))、バックアップが 48 時間を超えて成功していないとき([runbook §7](ops/runbook.md#7-バックアップと復旧設計-05-5--plan-23))に知らせる。毎週日曜の夜アンケートの時刻に、ソースの健康診断(失敗・移転・新着なし・👍・🔖 の率の低いソース)を 1 通送る([設計 02 §3](docs/design/02-connectors.md))。続けて、感想をリプライした未消化の記事を並べ、まとめて「✅ 読んだ」にするかを確かめる 1 通を送る(対象が無い週は送らない。[設計 04 §4](docs/design/04-delivery-telegram-obsidian.md))。
    watchdog の知らせが届かなかった日や poller が止まった日は、翌朝の watchdog が未確認日の未生成・未配信を同じ 1 通に載せる(直近 7 日まで。それより前は日数を表示)。[復旧手順](ops/runbook.md#16-配信が日をまたいで届かなかったときgh247設計-04-2)を参照。
  - `[telegram].owner_user_id` 以外からの update は、ログに WARN を 1 行残すだけで破棄する(本文は保存せず、応答も返さない)。
- **深掘りの流れ**([設計 06](docs/design/06-deepdive-experience.md))
  1. 夜: 未消化一覧(Telegram の 🔖 と X のブックマーク)に自由文でリプライし、「番号 + 観点」か「パス」を指定する(一覧にリプライの案内は出さないが、受け付ける)。X で新しくブックマークした投稿(x_signals 段が取り込んだもの)は、指定しなくてもキューに入る。Telegram の 🔖 ボタンは未消化一覧に載るだけで、キューには入らない。一覧の見出しは「🔖 まだ読んでいない記事」で、各行には深掘りの状態の印が付き、明朝に掘る予定(🗓 明朝)は先頭に出る。上の行(明朝の予定と、新しい 5 件)の「👎 不要」で一覧から外せ、カードが届いた記事は「✅ 読んだ」でも外せる。
     新しい側の 15 行の後に「🗂 古い記事」を置き、明朝の予定とその 15 行に入らない未読を古い順に載せる。
     対象は 🔖 から `[dig].backlog_old_min_days`(既定 30)日を過ぎた記事。5 件につき 1 件(切り上げ)を `[dig].backlog_old_max_rows`(既定 5)件まで出す。
     押さなかった記事も一覧から外れず、翌夜は次の分を載せる。一巡すると再び載る。
     古い記事の行には「⚡ 今すぐ」(掘れる記事)・「✅ 読んだ」(カードが届いた記事)・「👎 不要」が付く。
     「👎 古い記事 N 件をまとめて不要」は、ボタンを載せた 1 通の古い記事だけに効く([設計 06 §2](docs/design/06-deepdive-experience.md))。
     その場で深掘りしたくなったら、一覧の行の「⚡ {id} を今すぐ」か、朝のダイジェストの記事や夜の追い掛け(🔖 深掘りした?)の「⚡ 今すぐ深掘り」を押す。poller が `intel dig-now` を別プロセスで起動し、朝を待たずに数分で 2. と 3. の解説ノートとカードが届く(件数の上限は無く、朝の上限にも数えない)。夜の追い掛けの「📖 詳しく」を押すと、朝のダイジェストと同じ要約が返信で届き、掘るかをその場で決められる。
  2. 朝: dig 段が 1 日の上限(既定 2 件)まで調べ、vault の `SignalForge/DeepDive/` に解説ノートと、原文ノート(日本語のソース)か対訳ノート(それ以外)を書く(ツイート本文だけのものは解説ノートのみ)。
  3. 概要カードを Telegram に送る。原文の中に気になりそうな文があれば、カードとノートに最大 3 個を引用し、なぜ気になるかを一言添える(英語の記事は和訳だけを載せる。本文に無い文は載せない)。カードのボタンで、元記事を開く・もう少し詳しい説明を頼める。英語などの記事のカードでは、「🇯🇵 和訳」で記事の日本語訳がカードへの返信で届く(深掘りのときに作った対訳を送る。本文の保存の期間を過ぎると送れない)。読み終えたらカードか夜の一覧の「✅ 読んだ」、要らなければ夜の一覧の「👎 不要」を押すと、未消化一覧から外れる(読んだは take のリプライでも付く。カードが届いただけでは外れない)。前に届いたカードに残る「💬 話す」と「👎 不要」は、今までどおり押せる。「💬 話す」はその記事について議論するボタンで、リプライで打ち返し、「まとめて」で終えると、議論の中の自分の発言が take としてノートに残る([設計 06 §5.3](docs/design/06-deepdive-experience.md))。
  4. カードへのリプライ: poller が台帳に積み、`intel answer` を別プロセスで起動して返事をリプライで送る(1 日の上限は既定 20 件)。LLM が結論・感想(take)と分けたリプライは、原文を解説ノートの末尾に足す(ノートは書き直さず追記だけ)。
- **データ**: SQLite が正本で、Obsidian は書き出し先。Daily / Items ノートの生成部分は SQLite のデータから export が書く(ノートに足した手書きメモは vault にしか無い)。DeepDive ノートは vault 側が恒久の置き場で([ADR 0004](docs/adr/0004-deepdive-in-agent-obsidian-substrate.md))、作ったときの本文は DB にも残す。外のアプリへ渡すためである([ADR 0008](docs/adr/0008-outside-reader-json.md))。原文を含む対訳と「🇯🇵 和訳」で送る文は、期限(`cache_ttl_days`)を過ぎたら purge が DB から消す。X の投稿の解説は、投稿の文を写した引用を除いて残す。日本語の記事の原文を写したノートは残さない([設計 01 §7](docs/design/01-data-model.md))。vault は intel のバックアップの対象外(runbook §7)なので、守るなら別に手当てする。
- **LLM**: 主のエンジンは `codex-cli` で、使い捨ての `codex exec` を、ツールなし・ネットワーク遮断などで隔離して呼ぶ。`[llm].engine` に書けるほかの値(`claude-cli` / `anthropic-api`)は主のエンジンとしては未実装で、エンジンを作る時点で失敗する。Claude API(`anthropic-api`。tools を付けない素の Messages API)は、深掘りノートのレビュー(`[dig].review`)と、Codex が失敗した呼び出しの予備(`[llm_fallback]`)と、Codex の分析を確かめる段(`[analysis_review]`。[設計 03 §3.6](docs/design/03-analysis-ranking.md))に使う(どれも既定 off)([設計 00 §5](docs/design/00-architecture.md))。

## 必要なもの

- macOS と launchd。システムのタイムゾーンが JST であること。
- Python 3.12 と uv。uv は repo の `.python-version` を読み、.venv をその版で作る。`.python-version` は patch の版まで決めていて(今は 3.12.13)、CI も同じ版でテストする。版を上げるときは PR で `.python-version` を変える。
- Telegram の bot(BotFather で作る)。
- codex CLI。`codex login` を済ませておく。呼び出しごとの追加の支払いは無い(codex のサブスク枠を使う)が、LLM の呼び出しはその枠(クレジット)を消費する。動作と隔離(doctor #6)を確かめた版は `codex-cli 0.177.4`(npm の `@openai/codex`。npm 版は Node.js も要る)。launchd のジョブが使う codex は、普段使いのものとは別に、この版を専用の場所へ入れる。入れ方と更新の手順は [ops/runbook.md](ops/runbook.md) の §1 にある。
- Obsidian の vault(書き出し先のローカルフォルダ)。
- X API は任意で、既定は無効(`[x].enabled = false`)。無効でも RSS と手動 URL だけで全段が動く。使うなら公式 API の従量課金がかかる。
- 実行環境(とくに launchd)に `ANTHROPIC_API_KEY` を置かない。`intel doctor` の #12 は、doctor を実行した環境にこのキーがあると WARN を出す(launchd 側は plist の雛形が PATH と HOME だけを渡す)。

## はじめかた(初回)

以下の手順はすべて clone したリポジトリのルートで実行する。

1. 依存を入れる。

   ```sh
   uv sync
   ```

2. `~/.config/intel/config.toml` を作る。未設定のキーは既定値になり、不明なセクションやキーを書くと読み込みが止まる。ファイルが無いと、検査だけの `intel doctor` 以外のコマンドは DB に触れる前に止まる。最低限、次を設定する([app/config.py](app/config.py) に全キーと既定値がある)。

   ```toml
   [telegram]
   owner_user_id = <自分の Telegram user_id>
   owner_chat_id = <bot との DM の chat_id>

   [obsidian]
   vault_path = "~/<vault へのパス>"   # 出力は <vault>/SignalForge/ の下
   ```

   - `owner_user_id` は受け付ける相手で、1 以上の整数を指定する。これ以外からの update は破棄する。
     `owner_chat_id` は配信・通知の送り先(bot との DM)で、ゼロ以外の整数を指定する。グループの chat_id は負数も有効。URL の投入や感想のリプライも、この chat の発言だけを受け付ける。未設定だと doctor #4 が FAIL になる。
   - 朝バッチの配信前の通算期限は `[run].pre_delivery_budget_s`(既定 1680 秒)。予備が有効なときは 1 束の最悪の待ちが 480 秒なので、新しい束を始められるのは期限の 480 秒前まで。06:30 起動なら 06:50 まで始められ、7:00 までの digest・export・deliver に約 2 分を見込む。手動の `intel run` でも開始から数える。足りない記事は次の実行へ回し、単独の collect・extract・analyze には適用しない。
   - focus・今日の IT ニュース・重点に当たる記事の選択には、別に `[run].optional_llm_budget_s`(既定 300 秒)を設ける。1 回の `intel run` で 3 件の LLM 呼び出しに実際にかかった時間を合算する。残りが足りなければ 1 回の上限を短くし、30 秒未満ならその機能を省く。手動の `intel run` にも適用し、単独の `intel focus --update` と `intel digest` には適用しない。
   - ID を調べるには、BotFather で発行した bot token(手順 3 で `.env` に置くもの)を使う。poller を起動する前に bot へ DM を 1 通送り、ブラウザか curl で `https://api.telegram.org/bot<token>/getUpdates` を開いて、応答の `message.from.id`(user_id)と `message.chat.id`(chat_id)を見る。token を含む URL はブラウザやシェルの履歴に残るので、確かめ終えたら履歴から消す(気になる場合は runbook §8 の手順で token を再発行する)。

3. `~/.config/intel/.env` を作り、`chmod 600` にする(group/other に開いていると読み込みを拒否してエラー(ConfigError)で止まり、`.env` を読むコマンド(run・poll・deliver など)が動かない。doctor では #2 が FAIL)。`KEY=VALUE` 形式で、置くキーは次のとおり。

   - `TELEGRAM_BOT_TOKEN`(必須)
   - X を使うときだけ: `X_API_KEY` / `X_API_SECRET` / `X_ACCESS_TOKEN` / `X_ACCESS_TOKEN_SECRET`。ブックマーク等の取り込み(OAuth 2.0)を Web App 型で使うなら `X_OAUTH2_CLIENT_SECRET`。
   - Claude API を使うときだけ: `INTEL_ANTHROPIC_API_KEY`。深掘りノートのレビュー(`[dig].review = true`。[ops/runbook.md](ops/runbook.md) の §13)と、Codex が失敗したときの予備(`[llm_fallback].engine = "anthropic-api"`。同 §14)と、Codex の分析を確かめる段(`[analysis_review].enabled = true`。[設計 03 §3.6](docs/design/03-analysis-ranking.md))で使う。名前を `ANTHROPIC_API_KEY` にしない。

4. 関心プロファイルを置く。分析・深掘り・質問への返事はこれを基準にし、無いと analyze・dig・answer が失敗する。`intel doctor` の #1 は欠落と front matter の不正を検査する。

   ```sh
   cp docs/templates/interest-profile.md ~/.config/intel/interest-profile.md
   ```

   中身を自分の関心に書き換える(形式は [設計 03 §4](docs/design/03-analysis-ranking.md))。

5. DB を作る。migration は collect・run・poll などのコマンドが起動時に当てる。`doctor`(フラグなし)・`x-auth`・`x-insights`・`kept`・`withdraw`・`focus`(`--update` なし)は当てない。フラグなしの doctor は DB も作らず、無ければ #3 が FAIL になる。副作用の少ない次のコマンドを 1 回走らせると、DB(既定 `~/.local/share/intel/intel.db`)と表ができる。migration を当て、当月コストを表示するだけのコマンド。

   ```sh
   uv run intel doctor --cost
   ```

6. ソースを登録する。ソースの正本は DB の `sources` 表で、追加と無効化は SQL で行う。RSS は `config` の JSON に `url` を入れる。

   ```sh
   sqlite3 ~/.local/share/intel/intel.db \
     "INSERT INTO sources (type, name, config) VALUES ('rss', '<名前>', '{\"url\": \"<フィードの URL>\"}');"
   ```

   `[storage].db_path` を設定した場合は、そのパスに置き換える。

   - 止めるときは `enabled = 0` にする。手動 URL 用の行は migration が作るので登録しなくてよい。
   - X を使う場合は `[x].enabled = true` と `.env` の 4 キーに加え、sources の行が要る。ホーム TL は `INSERT INTO sources (type, name) VALUES ('x', 'x:home');`(config は NULL のまま)。検索も使うなら `[x_search].slots` を設定し、[設計 02 §2](docs/design/02-connectors.md) の SQL で `{"mode": "search"}` の行を足す。ブックマーク等の取り込みは [ops/runbook.md](ops/runbook.md) の §9・§10。

7. 確かめる。

   ```sh
   uv run intel doctor
   ```

   - FAIL があれば exit 1。#1〜#4・#6・#7 を PASS にする(X を有効にしたときは #5 も、`intel x-auth` を済ませたときは #13 も)。#6 は codex を実際に呼んで隔離を検査する。
   - #6 が `LLMUnavailableError` で FAIL するときは、codex が PATH に無い、`codex login` が済んでいない(`~/.codex/auth.json` が無い)、または codex の版が隔離に使う起動引数を受け付けない(古い版や、起動引数の名前を変えた新しい版)、のどれか。`command -v codex`、`codex login`、`codex --version` の順に確かめ、版が合わないときは runbook §1 の末尾に記録した確かめた版を入れる。
   - launchd(#8)は runbook の §2 でロードし、poller が初めて getUpdates に成功するまで WARN のままになる。バックアップ(#10)は `intel run` の backup 段が 1 回走るまで WARN のままになる。

8. 手動で `uv run intel run` を 1 回流し、ダイジェストが Telegram に届くことを確かめる。続けて `uv run intel poll` を起動し、ボタンを押すと `✓` が付くことを確かめたら Ctrl-C で止める(poll は止めるまで常駐する。launchd の poller と同時に動かすと getUpdates を取り合う)。ダイジェストが「該当なし」(0 件)のときは記事のボタンが無いので、`✓` の確認は記事が載った日に行う(`[telegram].survey_time`(既定 21:30)を過ぎてから poll を起動すると、🔖 の記事があれば夜の未消化一覧が届くので、その行のボタンでも確かめられる)。そのうえで無人運用に移る。手順は [ops/runbook.md](ops/runbook.md) の §1〜§5(plist の生成、bootstrap、pmset wake、Full Disk Access、確認)。

## コマンド

起動は `uv run intel <command>`(リポジトリのルートで)。どのコマンドも `--config-dir`(既定 `~/.config/intel`)で設定の置き場を差し替えられる。定義は [app/cli.py](app/cli.py)。

| コマンド | 役割 | 主なオプション・注意 |
|---|---|---|
| `collect` | 全ソース(X・RSS)から items を取り込む | |
| `extract` | items から本文を抜き出し documents を作る | |
| `analyze` | 事前選別と LLM の本分析で analyses を作る | 関心プロファイルが必要 |
| `digest` | ランキングして日本語ダイジェストを作る | `--force` 生成済みでも当日分を作り直す。配信状態も未配信に戻るので、次の deliver で送り直す |
| `deliver` | 当日のダイジェストを Telegram に配信する | 当日分が無ければ exit 1 / `--date YYYY-MM-DD` 日をまたいで届かなかった日の分を送る(届いた分は送らない。runbook §16) |
| `dig` | 深掘りキューの本日分を調べ、DeepDive ノートと概要カードを出す | `[dig].daily_cap = 0` なら何もしない。関心プロファイルが必要 |
| `answer` | 深掘りカードへの質問に答え、Telegram で返す | 通常は poller が起動する。同時に 1 つだけ動く。関心プロファイルが必要 |
| `x-auth` | X OAuth 2.0(PKCE)の認可を行い token を保存する | `[x_oauth2].client_id` が必要(runbook §9) |
| `x-signals` | X の興味シグナル(ブックマーク・いいね・自分の RT)を取り込む | `--backfill` 初回の種まき(`--limit N` で kind ごとの件数。既定 100)/ `--kind bookmark\|like\|self_rt` |
| `x-insights` | X の興味シグナルの週次インサイトを表示する | 読み取り専用(migration も当てない) |
| `focus` | 今の重点(興味シグナルから見つけた話題と重み)を表示する。`--update` で朝バッチの focus 段を走らせてから表示する([設計 03 §4.1](docs/design/03-analysis-ranking.md)) | 既定は読み取り専用(migration も当てない)。`--update` は LLM を呼び、台帳に書く |
| `kept` | 「⭐ 保存版」にした記事の一覧を表示する([設計 06 §11](docs/design/06-deepdive-experience.md)) | 読み取り専用(migration も当てない) |
| `reader list` | 朝の記事・ニュース・深掘り・調査の一覧を、外のアプリへ渡す JSON で出す([設計 07](docs/design/07-outside-reader.md)) | `--known FILE` 前に受け取った id と rev を渡すと、変わった項目だけを出す(`-` なら標準入力)。読み取り専用(migration も当てない) |
| `reader get ID...` | 一覧の id を指定して、解説・対訳・和訳・調査の全文と、感想・質問・返事を JSON で出す([設計 07 §10](docs/design/07-outside-reader.md)) | 読み取り専用(migration も当てない) |
| `reader apply FILE` | 外のアプリの操作(気になる・見送る・保存版・読んだ・和訳・深掘り・調査・ひとこと)をまとめて受け取り、1 件ずつの結果を JSON で出す([設計 07 §11](docs/design/07-outside-reader.md)) | `-` なら標準入力。DB に書く。同じ id の操作は 1 回だけ効くので、途中で止まったら同じ入力でやり直せる |
| `withdraw [URL\|投稿のID]...` | X や投稿者から削除を求められたときに、消す記事・投稿・調査と、残っている文と、人が決める候補を表示する([設計 01 §6](docs/design/01-data-model.md)) | `--item N`・`--investigation N`・`--week 日付` で対象を足す。既定は読み取り専用で、`--write` で、確認した後に取り下げを記録し、文を DB から消す(元に戻せない。どちらも migration は当てない) |
| `import-explainers` | GH#762 より前の深掘りの解説を、vault から DB へ取り込む([runbook §23](ops/runbook.md)) | 1 回だけ手で動かす。既定は件数を出すだけで、`--write` で書き込む |
| `poll` | 受信デーモン(long polling で常駐、内蔵タイマー付き) | 通常は launchd が起動する |
| `run` | 朝バッチの全段を順に実行する | `--force` 当日のダイジェストを作り直し、Telegram にも送り直す |
| `doctor` | 14 項目を検査する。フラグなしでは DB を作らず、無ければ #3 が FAIL。FAIL があれば exit 1 | `--purge` 期限切れの削除だけを行う / `--cost` 当月コストだけを表示する |

doctor の各項目は [設計 05 §2](docs/design/05-ops-runtime.md)。

## データと設定の置き場(既定値)

| もの | 既定の場所 | 変え方・補足 |
|---|---|---|
| 設定 | `~/.config/intel/`(`config.toml`・`.env`・`interest-profile.md`、X の OAuth 2.0 を使うなら `x-oauth2-token.json`) | `--config-dir`。プロファイルだけは `[analysis].profile_path` |
| DB | `~/.local/share/intel/intel.db` | `[storage].db_path` |
| ログ | `~/.local/state/intel/logs/`(`morning.log`・`poller.log`・`answer.log`。JSON Lines、日次で 14 世代) | launchd 側の出力は `morning-launchd.log`・`poller-launchd.log` |
| バックアップ | `~/Backups/intel/intel-YYYYMMDD.tar.gz`(chmod 600、日次で 14 世代。中身は DB・設定ディレクトリ・`prompts/`、設定ディレクトリの外に置いた関心プロファイル) | `[storage].backup_dir`。DB ごとに別の置き場にする。secrets を含むのでクラウド同期の外に置く |
| Obsidian の出力 | `<vault>/SignalForge/` の下の `Daily/`・`Items/`・`DeepDive/` | `[obsidian].vault_path` / `folder` |

## 運用

無人運用の手順は [ops/runbook.md](ops/runbook.md)。構成の理由は [設計 05](docs/design/05-ops-runtime.md) にある。

| 節 | 内容 |
|---|---|
| §1 | plist の生成(placeholder を置換し、lint してから `~/Library/LaunchAgents/` にコピー) |
| §2 | bootstrap(ロード)とアンロード |
| §3 | スリープ対策(pmset wake) |
| §4 | uv の実体バイナリへの Full Disk Access の付与 |
| §5 | セットアップ後の確認 |
| §6 | 配信時刻の変更 |
| §7 | バックアップと復旧 |
| §8 | secrets のローテーション |
| §9 | X OAuth 2.0 のセットアップ |
| §10 | X 興味シグナルの取り込みの有効化 |
| §11 | 深掘りカードへの質問への返事(既存のインストールの更新を含む) |
| §12 | ソースの見直し(週 1 回の健康診断を受けて止める・URL を直す) |
| §13 | 深掘りノートのレビュー(別系統の AI が見る。既定は off) |
| §14 | Codex が失敗したときの予備(Claude API でやり直す。既定は off) |
| §22 | 朝バッチが起動で落ちたと知らされたとき |

**コードを更新したとき**

朝バッチ(06:30 から終わるまで)の間は行わない。動いている途中でコードが入れ替わるため。poller は先に止める。止めずに pull すると、新しいコードで起動した子プロセスが migration を適用し、古いコードのままの poller が新しい表を使う時間ができる。

```sh
launchctl bootout "gui/$(id -u)/com.intel.poller"
launchctl print "gui/$(id -u)/com.intel.poller" | head -1
pgrep -fl 'app\.cli|(^|[ /])intel( |$)'
```

`launchctl print` が `Could not find service` で終わり(ジョブが外れている)、`pgrep` が何も出さなくなってから次へ進む。それまでは、bootout をやり直すか、残っているプロセスが終わるのを待つ。

更新前のコードを `before` に控える。これは最初の 1 回だけ行う。やり直すときに控え直すと、戻る先が分からなくなる。

```sh
before="$(git rev-parse HEAD)" && echo "${before}"
```

```sh
git pull --ff-only \
  && git diff --stat "${before}" HEAD -- ops/launchd/ migrations/ \
  && uv sync
```

途中で失敗したら、poller を起動せずに原因を直し、この block だけをやり直す。更新をやめるときは、次で前のコードと依存関係に戻す。

```sh
git reset --keep "${before}" && uv sync && PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor
```

doctor の #3 が PASS なら、poller を起動する。「台帳の不整合」なら、更新の途中で朝バッチなどが新しいコードで動き、migration を適用している。poller を起動せず、[runbook §7 の手順](ops/runbook.md#台帳がコードより先に進んだとき)で DB を戻す。

更新が終わったら、`git diff` の出力と、配置した plist がジョブ用の codex を指しているかで分かれる。

```sh
for name in com.intel.morning com.intel.poller; do
  plutil -extract EnvironmentVariables.PATH raw -o - "${HOME}/Library/LaunchAgents/${name}.plist" | grep -c '/\.local/share/intel-codex/bin'
done
```

- `ops/launchd/` に差分があるか、上の出力のどちらかが 0 なら、plist を作り直す。0 は、ジョブ用の codex を分ける前の plist である。runbook §2 で morning も bootout し、§1 で plist を作り直してから、§2 で 2 つとも bootstrap する。コピーして配置しているので、雛形の変更は自動では反映されない。そのあと、下の block の 2 行目の doctor で確かめる。
- どちらでもなければ、poller を起動する。

```sh
launchctl bootstrap "gui/$(id -u)" "${HOME}/Library/LaunchAgents/com.intel.poller.plist"
PATH="${HOME}/.local/share/intel-codex/bin:${PATH}" uv run intel doctor
```

更新の後の doctor は、ジョブ用の codex で動かす。普段使いの codex で動かすと、ジョブの codex が新しいコードの起動引数を受け付けるかが分からない。

- `migrations/` に差分があれば、未適用の migration は poller の起動時(または次の朝バッチ)に当たり、最初の適用前に DB の `.bak`(DB と同じディレクトリの `intel.db.bak`)が自動で取られる。doctor の #3 が PASS であることを確かめる。途中で失敗したときは [runbook §7 の手順](ops/runbook.md#migration-が途中で失敗したとき)を参照する。
- doctor の #6 が `LLMUnavailableError` で FAIL したら、ジョブ用の codex を [runbook §1](ops/runbook.md) の手順で更新する。新しいコードが無効化する codex の機能名を増やすことがあり、古い codex はその起動引数を受け付けない(原因の見分け方は「はじめかた」の手順 7)。
- 朝バッチは次の起動で新しいコードを使う。
- poller の起動を忘れていると、doctor の #8 が WARN になり、翌朝に Telegram でも知らせる([runbook §20](ops/runbook.md#20-受信デーモンの停止を知らされたときgh528))。

## 開発

```sh
uv sync
uv run pytest
uv run ruff check .
uv run ruff format .
```

`uv sync` で dev 依存(pytest・ruff)も入る。最後の行は整形をそろえる(CI は `--check` でずれを見つける)。

- CI は GitHub Actions で、PR と main への push ごとに pytest と ruff(lint と整形の検査)を走らせる(secret は使わない)。job の `test` は merge に必須の check。手元でも PR ごとに同じ検査を走らせる。型の検査(mypy)は見送っていて、理由と見直す時期は `.github/engineering-catalog.yaml` にある。
- CI の手順と ruff の共通の規則は [engineering-catalog](https://github.com/kosako/engineering-catalog) の組み合わせ `python-uv` から取り込む(`.copier-answers.yml` に取り込んだ版がある)。部品 `python-uv-ci` の pin は Dependabot が上げる。template で置いた `dependabot.yml` と `ruff-base.toml` は `copier update` で上げる。`ci.yml` はこの repo が持つ file で、`copier update` では変わらないので直接直す。lint のこの repo の事情は、`pyproject.toml` に `extend-` で始まる設定で足す。整形の対象から外す file は、`[tool.ruff.format]` の `exclude` に書く(今は Markdown だけ)。
- 整形の commit は `.git-blame-ignore-revs` に書く(整形のほかの変更も入った commit は、その中身も comment に書く)。GitHub の blame の画面は自動で飛ばす。手元の `git blame` でも飛ばすときは、一度だけ `git config blame.ignoreRevsFile .git-blame-ignore-revs` を実行する。
- 流れは GitHub Issue → 小さな PR → 相互レビュー → merge。コードを書いた AI とは別の AI がレビューし、must がゼロになったら merge する。migration を含む PR は「本番の DB のコピーに適用 → doctor の #3 が PASS」をレビュー項目に入れる([設計 05 §9](docs/design/05-ops-runtime.md))。
- 開発用の worktree や clone から、既定の設定のまま `intel` を動かさない。本番の DB を開き、本番の Telegram に送る。本番の DB には本番の checkout からだけ migration を適用するので、未適用の migration があるときは `MigrationError` で止まる。launchd の plist が無い machine では、本番の場所が分からないので、止まるのは linked worktree だけになる([設計 01 §10](docs/design/01-data-model.md))。

**migration を本番の DB のコピーで試す**

開発用の checkout で実行する。`[storage].db_path` を設定した場合は、`src` をそのパスに置き換える。相対パスなら、本番の checkout を起点にした絶対パスに直す。

```sh
(
  set -e
  src="${HOME}/.local/share/intel/intel.db"
  ls "${src}"
  work="$(mktemp -d)"
  trap 'rm -rf "${work}"' EXIT
  mkdir "${work}/conf"
  sqlite3 -init /dev/null "${src}" ".backup '${work}/intel.db'"
  printf '[storage]\ndb_path = "%s"\nbackup_dir = "%s"\n' "${work}/intel.db" "${work}/backups" > "${work}/conf/config.toml"
  uv run intel doctor --cost --config-dir "${work}/conf"
  uv run intel doctor --config-dir "${work}/conf"
)
```

コピーに migration を適用して当月コストを表示した後、doctor の結果を出す。#3 が PASS になることを確かめる。Telegram や vault は設定が無いので FAIL のままでよい。コピーには本番のデータが入っているので、終わるときに自動で消す。

repo 固有の決まり:

- **migration は forward-only**。適用済みのファイルは編集も改名もせず、新しい番号のファイルを足す([設計 01 §10](docs/design/01-data-model.md)、[app/db.py](app/db.py))。
- **prompt は既存のファイルを書き換えない**。新しい版のファイルを足し、それを指すモジュールの版の定数(`PROMPT_VERSION`。深掘りの対訳は `app/body_translation.py` の `TRANSLATE_PROMPT_VERSION`、レビューと直しは `app/deepdive.py` の `REVIEW_PROMPT_VERSION`・`REVISE_PROMPT_VERSION`、カードへのリプライの意図の判定は `app/dig_answer.py` の `INTENT_PROMPT_VERSION`、深掘りの文章の書き方の手引きは `app/prompting.py` の `WRITING_GUIDE_VERSION`)を更新する([設計 03 §5](docs/design/03-analysis-ranking.md))。
- **runbook の §番号を変えない**。コードのメッセージが §番号で参照している([app/cli.py](app/cli.py)、[app/insights.py](app/insights.py))。
- **LLM は隔離して呼ぶ**(`codex exec` は隔離した使い捨ての起動で、Claude API は tools を付けない素の Messages API で)。ツールや書き込み・送信の権限を LLM に与えず、vault への書き込みと Telegram への送信は Python 側が行う。外部の本文はプロンプトの中で実行ごとの nonce の囲みに入れ、データとして扱う([設計 00 §5](docs/design/00-architecture.md)、[設計 03 §3.2](docs/design/03-analysis-ranking.md))。

## ディレクトリ構成

| パス | 役割 |
|---|---|
| `app/` | 本体。朝バッチの段の実体(`collect.py`・`purge.py`・`backup.py`)と直列実行(`run.py`)、検査(`doctor.py`)、ソースの健康(`source_health.py`)、CLI(`cli.py`)、設定(`config.py`)、DB と migration のランナー(`db.py`)、共通部品(`http.py`・`jst.py`・`logs.py`・`models.py`・`normalize.py`・`production.py`・`prompting.py`・`vault_guard.py`)、X シグナルのインサイト(`insights.py`) |
| `app/connectors/` | ソースのコネクタ。RSS と X(ホーム TL・検索・OAuth 2.0・興味シグナル)。出来事の調査の検索(GDELT・Google ニュースの見出し・X の反応) |
| `app/extraction/` | 記事の本文抽出 |
| `app/analysis/` | LLM の抽象層、事前選別(Stage 1)、本分析(Stage 2)、トレンドまとめ、関心プロファイルの読み込み |
| `app/ranking/` | ランキング式 |
| `app/digest/` | ダイジェストの生成 |
| `app/delivery/` | Telegram の配信、受信デーモン、夜アンケートと watchdog と失敗通知、`intel answer`・`intel dig-now`・`intel translate` の起動 |
| `app/export/` | Obsidian への書き出し |
| `app/dig.py`・`app/deepdive.py`・`app/body_translation.py`・`app/dig_answer.py`・`app/dig_take.py`・`app/investigate.py`・`app/investigate_ledger.py`・`app/item_translation.py`・`app/item_translation_ledger.py`・`app/item_keep.py`・`app/keep_list.py` | 深掘りのキュー(夜の入口と今すぐの依頼)、朝の調査段と今すぐの深掘り、カードへの質問への返事、take の記録、今日の IT ニュースの出来事の調査(ヘッダの「🔎 N」のボタンか `intel investigate --event N`)、記事の和訳(`intel translate --item N`)、⭐ 保存版の台帳と一覧(`intel kept`) |
| `migrations/` | 番号付きの SQL。`app/db.py` が順に当てる |
| `prompts/` | 版付きのプロンプト(analyze・trend・dig・dig-translate・dig-answer・dig-intent・dig-review・dig-revise)と、深掘りの文章の書き方の手引き(writing-guide-ja。dig-answer と dig が入れる)。使う版は各モジュールの版の定数で決まる(上の「開発」の決まり) |
| `ops/` | launchd の plist の雛形 2 本と runbook |
| `scripts/` | `kpi/` は KPI 集計の SQL(使い方は [docs/project/kpi-queries.md](docs/project/kpi-queries.md))。`day0_x_probe.py` は Day 0 の使い捨てスクリプト |
| `tests/` | pytest のテスト |
| `docs/` | 企画・設計・ADR・計画などの文書。一覧は [docs/README.md](docs/README.md) |
| `CONTEXT.md` | フェーズ 2 の用語集 |

## 文書

初めて読むときの順番:

1. この README
2. [docs/PROPOSAL.md](docs/PROPOSAL.md) — 企画(何を、なぜ作るか)。設計と食い違えば PROPOSAL が優先する
3. [docs/design/00-architecture.md](docs/design/00-architecture.md) — 全体の構成
4. 関心に応じて [docs/design/](docs/design/) の 01〜06 と [docs/adr/](docs/adr/)(覆しにくい設計判断)。フェーズ 2 の用語は [CONTEXT.md](CONTEXT.md)
5. 運用するなら [ops/runbook.md](ops/runbook.md)

全文書の一覧、正本の優先順位、repo に置くもの・置かないもの、ADR の一覧は [docs/README.md](docs/README.md) にまとめている。

## ライセンス

ライセンスは付けていない。個人で使うための道具を、読んでもらうために公開している。GitHub の利用規約や法令で認められる範囲を除き、コードと文書の複製・改変・再配布は許諾していない。
