# 設計 02: コネクタ(X / RSS / 手動URL / 今の重点の HN の検索)

ステータス: Draft v1(2026-07-05)/ 正本の上位文書: `docs/PROPOSAL.md`

対象: `app/connectors/` と `intel collect`。データモデルの正本は 01(DB設計)、本文抽出は extraction/ の管轄(コネクタは本文抽出をしない)。

## 1. 共通 Connector インターフェース

```python
# app/connectors/base.py
@dataclass(frozen=True)
class RawItem:
    external_id: str | None   # ソース内の自然キー(tweet id / RSS guid)。無ければ None
                              #   (guid の無い RSS は collect が正規化 URL の hash で補う。§3)
    url: str                  # 正規化前URL。正規化は collect 側で一元化
    title: str | None
    author: str | None
    published_at: datetime | None   # UTC
    raw_content: str | None   # ソースが本文を同梱する場合のみ(RSS content 等)。抽出層へのヒント。
                              #   collect が items.raw_payload(01 §6 の JSON 形・サイズ上限あり)に
                              #   保存し、extraction は DB 経由で参照する(直接受け渡ししない)
    meta: dict = field(default_factory=dict)  # ソース固有情報(RT 種別など)。JSON保存

@dataclass(frozen=True)
class FetchResult:
    items: list[RawItem]
    next_cursor: dict         # sources.cursor に JSON 保存する不透明な辞書
    stats: FetchStats         # items_fetched, api_reads, estimated_cost_usd(collect_runs へ記録)
                              #   + http_status, duration_ms(ログのみ)
    partial_error: Exception | None = None   # 部分取得のあとの失敗(GH#183・GH#182)。collect は items と
                              #   next_cursor を保存しつつ、ソースの失敗として記録する(下の「記録」)
    budget_exhausted: bool = False   # X の当日の読取の枠が残っておらず、読取を要求しなかった(GH#178)。
                              #   collect はソースの成否の状態を変えない(下の「記録」・§2)
    skipped_slots: bool = False   # X 検索で、要求しなかったスロットを残したまま正常に終わった(GH#331)。
                              #   collect は items とカーソルを保存し、ソースの成否の状態を変えない(§2)

class Connector(Protocol):
    source_type: str          # "x" | "rss"
    def fetch(self, source_row: Source, cursor: dict) -> FetchResult: ...   # Source は app.models
```

- **fetch は DB に触らない**。items への書き込み・URL正規化・重複排除・カーソル保存はすべて `intel collect` が行う。X コネクタは同じ実行の次のソースへ渡す残り枠だけを内部で減らす。理由: 冪等性の担保箇所を1箇所に集約し、コネクタ追加時にバグ面を増やさない。
- **冪等性契約**: 同じ cursor と残り枠で fetch を何度呼んでも、collect 後の items テーブルは同一状態になること。担保は items の UNIQUE 制約(`source_id + external_id` と `canonical_url`)+ `INSERT OR IGNORE`(内容ベースの 24h dedup は 01 §6。正規化テキストが空/極端に短いアイテムは対象外)。コネクタ側は重複を返してよい。
- **カーソル更新のタイミング**: そのソースの全 RawItem の INSERT が成功した後、同一トランザクションで `sources.cursor` を更新。途中クラッシュ時はカーソル未更新→次回重複取得→UNIQUE で吸収。理由: 「カーソルだけ進んで items が欠ける」取りこぼしを構造的に排除(欠落方向より重複方向に倒す)。
- **エラー分類(全コネクタ共通)**:
  - `RetryableError`(接続失敗・timeout・5xx・429・X のページ本文の JSON 解析失敗): 通信と HTTP のリトライは**設計 05 §8 の共通規約に従う**(2回・指数バックオフ 1s→4s + jitter。429 は Retry-After 優先)。リトライ尽きでそのソースを当日スキップ。ただし X で部分取得のあとに通信・HTTP のリトライが尽きたときや、ページ本文の JSON 解析に失敗したときは、取得ぶんを保存しつつ失敗として記録する。JSON 解析の失敗では 200 応答を再要求しない(下の「記録」・§2。GH#182)。
  - `FatalError`(401/403・設定不備): リトライせずスキップ、doctor 警告対象。X で部分取得のあとに 401/403 が来たときも致命のまま扱うが、それまでの読取数と費用は台帳に残す(下の「記録」・§2。GH#178)。
  - いずれもソース単位で握りつぶし、**他ソースの collect は必ず継続**(縮退の基本形。X が死んでも RSS+手動URLでダイジェストは出る)。
- **記録**: fetch 1回ごとに `collect_runs`(source_id, started_at, finished_at, status, items_fetched, api_reads, estimated_cost_usd, error)へ1行。テーブル定義の正本は 01(語彙も 01 に従う)。http_status・duration_ms はログ(JSON Lines)のみで DB には持たない(1人運用のデバッグはログで足りる)。`sources` には last_success_at / last_error_at / consecutive_failures を反映する(成功で 0 リセット・失敗で +1。01 §3)。部分取得のあとの失敗(`partial_error`。X 検索の後ろのスロットや同じスロットの 2 ページ目以降の失敗と、ホームTL の 2 ページ目以降の失敗。HTTP の失敗・通信のリトライ尽き・ページ本文の JSON 解析失敗を含む。§2)は、items とカーソルを保存しつつ失敗として記録する(collect_runs は件数・費用つきの `status='error'`。sources は失敗で +1 し、last_success_at は変えない。GH#183・GH#182)。部分取得のあとの 401/403(X)は `FatalError` のまま失敗として記録し、items とカーソルは保存しないが、例外に添えた読取数と費用(`FatalError.api_reads` / `estimated_cost_usd`)は collect_runs に残す。fetch は返したが保存で失敗したときも、取得の統計の読取数と費用を残す(どちらも日次の読取上限の当日の使用量と月次の費用を過少にしないため。GH#178)。X の当日の読取の枠が残っておらず読取を要求しなかった実行(`budget_exhausted`)は、collect_runs は 0 件の `ok` で残し、sources はカーソルだけを保存して成功の時刻・直近のエラー・連続失敗数を変えない(復旧を確かめていないので、失敗の続きを成功で消さない。GH#178)。X 検索で要求しなかったスロットを残したまま正常に終わった実行(`skipped_slots`。§2)も、collect_runs は件数・費用つきの `ok` で残し、items とカーソルは保存するが、sources の成否の状態は同じく変えない(要求しなかったスロットの失敗の続きを、ほかのスロットの成功で消さない。GH#331)。
- **SSRF ガード**: 短縮 URL 展開・本文抽出を含む外部 URL fetch の全経路は、設計 05 §8 の共通 HTTP クライアント規約(global でないアドレスへの接続拒否 = is_global allowlist 方式、リダイレクト各ホップで再検査、検証済み IP へのピン留め)に従う。
- 拡張点: 新ソースは Connector 実装+sources 1行の追加のみ。スケジューリング分岐(ソース別頻度)は現時点で作らない(朝バッチ1回で十分)。

## 2. X コネクタ(`connectors/x.py`)

> **ADR 0001(2026-07-10)で拡張・訂正**: Day 0 実測(実効単価 ≈ $0.004/件・rate limit home 180/15min)を受け、X ソースは「ホームTLのみ」から **ホームTL + AI 検索(`/2/tweets/search/recent`・3スロット固定)** に拡張(検索の詳細は ADR 0001 / Issue #57)。旧記載の rate limit「5 req/15min」「単価 $0.005 想定」は下記のとおり実測値に更新。読取コストは**ホームTL + 検索の合算日次上限**で月 $20 以内に管理する(3スロット固定はクエリ本数の上限でありコスト上限ではない。ADR 0001「予算配分」)。

- **エンドポイント**: `GET /2/users/:id/timelines/reverse_chronological`(逆時系列ホームTL)。パラメータ: `max_results`(上限100。残枠が100未満なら `daily_read_cap - reads` = cap を1件も超えないため), `since_id`, `pagination_token`, `tweet.fields=created_at,author_id,referenced_tweets,in_reply_to_user_id,note_tweet`(note_tweet = 長文ポストの全文。text の280字切り詰めで記事系の中身が analyze に渡らない問題の解消 = GH#94。同一読取のフィールド追加で課金不変)。`expansions` は送らない(下の「expansions を送らない」)。実効単価 **≈ $0.004/件**(Day 0 実測。PROPOSAL §Day 0 ゲート)。AI 検索エンドポイントは下記「AI 検索」(Issue #57 で追加)。
- **カーソル**: `cursor = {"since_id": str}`。ページングは `pagination_token` で新→旧に辿り、(a) since_id に到達、(b) **日次取得上限**(config `x.daily_read_cap`、コスト逆算値。実測 $0.004 なら 130。JST の暦日の上限で、同じ日の実行で共有する = 下の「日次上限の共有」)到達、(c) rate limit 残なし、のいずれかで打ち切る。打ち切りで捨てるのは古い側であり、見逃し防止は非目標なので許容。次回 since_id は**今回取得した最大 tweet id**(打ち切り時も同じ。古い側の穴を追わない)。**2 ページ目以降の失敗(429・5xx などの HTTP の失敗、通信のリトライ尽き、ページ本文の JSON 解析失敗)は打ち切りと分け、取得ぶんを保存しつつソースの失敗として記録し、since_id は据え置く**(GH#182。`FetchResult.partial_error`。検索と同じ形 = GH#183)。理由: 例外で取得ぶんを捨てると、その読み取りの費用も collect_runs に残らず月次の費用が過少になる。失敗で取れなかった古い側は方針で捨てたものではないので、翌日に旧 since_id から取り直す(取得済みぶんは UNIQUE で吸収。再読課金は daily_read_cap の上限までで許容)。1 ページ目の失敗は従来どおり例外(0 件成功で障害を隠さない)。2 ページ目以降の 401/403 は致命の失敗(`FatalError`)のまま送出し、取得ぶんは保存せず since_id も据え置くが、それまでの読取数と費用を例外に添えて collect_runs に残す(GH#178。下の「日次上限の共有」の台帳から読取を漏らさない)。
- **rate limit**: **実測 home 180/15min**(Day 0。旧記載 5/15min は誤り)。`x-rate-limit-remaining` を見て残0なら打ち切り(15分待ちはしない。朝バッチ1回で取り切れる量に cap を設計する前提)。実測上は cap 130 が rate limit の制約を受けない。
- **expansions を送らない(GH#386)**: X の従量課金は 2026-11-22 から、expansions で返る `includes` の物を、その種類の通常の単価で数える(ユーザー $0.010、ポスト $0.005、メディア・投票・場所 $0.005)。ホームTL と検索の `expansions=author_id` は、著者の username を `items.author` に入れるためだけだった。URL は status id で作るので username は要らない。そこで両方とも外し、X の新しいアイテムの `items.author` は NULL にする(著者の無い RSS の記事と同じ扱い。analyze のプロンプトの author は空、深掘りは「(不明)」)。`author_id` は `tweet.fields` のまま受け取る。ポストの一部で追加の課金はなく、自分の RT の判定(`self_retweet`)は username でなく `author_id` と me_id の比較で行う。外さなかった場合の見込みは、ホームTL の著者が 1 日あたり約 23 人、検索が約 33 人で、月に約 $17 の増えになる。
- **コスト記録**: 取得件数 × config `x.unit_price_usd`(Day 0 実測値を設定)を collect_runs.estimated_cost_usd に記録。doctor が月次見込みを集計し、超過ペースで警告。ホームTL と検索は expansions を送らないので includes の費用は無い(興味シグナルの includes の費用は §2 の「興味シグナル」の「記録」)。
- **日次上限の共有(GH#178)**: `daily_read_cap` は 1 回の実行の上限でなく、**JST の暦日の上限**(ADR 0001 の合算日次ハード上限)。失敗のあとの手動の `intel run`(設計 05 §1 の再走)や単独の `intel collect` で同じ日に再実行しても、上限を超えて読まない。合成点(`app/cli.py` の `_build_connectors`)が台帳 `collect_runs.api_reads` の当日の合計を mode(home / search)ごとに出し(`x_reads_today`)、コネクタは上限からそれを引いた残りだけを読む(fetch は DB に触らない契約のまま = §1)。当日は `started_at`(UTC)を JST の暦日に直して決める(dig の日次上限と同じ暦日)。部分取得のあとの失敗(`status='error'`。途中の 401/403 で終わった行も、それまでの読取を記録する)の行の読取も数える(費用は掛かっている)。残りが 0 の日はタイムラインを読まず、since_id を据え置く(翌日、新しい側から取る。古い側は追わない方針のまま)。読まなかった実行は復旧を確かめていないので、ソースの成否の状態(成功の時刻・直近のエラー・連続失敗数)を変えない(`FetchResult.budget_exhausted`。失敗の続きを成功で消さず、「縮退」の警告から外さない)。0 時をまたぐ 1 回の取得の読取はすべて開始日の使用量に数え、翌日の上限からは引かない。
  この場合に上限を超えうるのは、その 1 回ぶんに限る。朝 6 時台の定時実行では通常起きず、0 時直前の手動実行に限られるため、日をまたぐ処理は持たない。収集と興味シグナルは DB と同じ置き場の `collect.lock` で直列にする(設計 05 §1.4)。ロック取得後に台帳とソース行・cursor を読み、取得・保存・台帳の記録まで持つ。競合した段は待たずに省く。同じ実行で同じ mode の X ソースが複数あるときは、前のソースで読んだ件数(部分取得や途中の認証失敗で記帳した分も含む)を残り枠から引いて次を取る。ページ本文の JSON 解析失敗は部分取得として記帳する。ただし fetch の途中でそれ以外の想定外の例外(`data` の中身の形の誤りなど)で止まったときの、それまでの読取は台帳に残らない。
- **リツイート/リプライ**: RT は referenced tweet の URL に正規化して重複排除に乗せる。自分宛以外のリプライは既定で除外。meta に `retweet` / `reply` / `self_retweet`(自分の RT)を記録し、自分宛のリプライと自分の RT は事前選別の規則 3 が除外する(03 §2)。1 回の取得で同じ元ツイートが複数回出たら(他人の RT と自分の RT など)1 行にまとめ、どれかが自分の RT なら `self_retweet` を立てる(collect の重複排除は先着の meta だけを残すため、並び順で除外が変わらないように)。前日までの取得や検索ソースで先に入った行は書き換えない。理由: ノイズ率対策の最安の一手。
- **本文保持ポリシー(RSS と分離)**: tweet 本文は分析に必要なので documents に入れるが **TTL 付きキャッシュのみ・恒久保存しない**(恒久保存は自作要約+メタ+URL)。**確定済み(2026-07-06、Issue #2)**: `x_cache_ttl_days=7`、X 由来の抜粋は Obsidian に置かない(例外は深掘りの引用だけ。詳細は 01 §6 / 04 §7)。
- **本文抽出は X のページを取りに行かない(GH#717)**: X の投稿の本文は、API の `text`(長文は `note_tweet`)を `raw_content` に入れたものだけを使い、HTML として読まない。`text` は `&` `<` `>` を `&amp;` `&lt;` `&gt;` で返すので、収集のときに(`tweet_full_text`)この 3 つだけを戻す。`note_tweet` は置き換えずに返すので、そのまま使う(投稿者が書いた `&lt;` を `<` に変えない)。HTML として読むと、`<repo>` のような文字列が消え、改行もつぶれる。本文抽出は、本文が足りない記事のページを取りに行くが(200 字未満。RSS は §3 の raw_content のとおり 2,000 字未満)、X のページ(x.com・twitter.com と、その subdomain)は取りに行かない。RSS の記事の URL が X の投稿のときと、転送先が X のページのときも同じで、取りに行かなかったことを `extraction_error` に残す。x.com は 2026-12-19 から、名乗らない取得に投稿の中身を返さず、JavaScript の案内のページを 200 で返している。その文が API の本文より長く、本文がそれで上書きされていた。取りに行かないので、本文が `[dig].min_body_chars`(既定 200 字)に届かない投稿は、深掘りの材料が足りない扱いになる。12-18 までは、ページの文に、x.com の画面を作る script の断片が混じり、200 字を超えることがあった。
- **縮退**: consecutive_failures ≥ 3 で doctor #14 が WARN、watchdog が Telegram に通知(自動 disable はしない。理由: 勝手に情報源が消えるより通知して人が `sources.enabled=0` を切る方が安全)。watchdog は直すか止めるまで毎朝 1 通(同一種別 1 日 1 通。設計 05 §4)。collect はソースの失敗を run の失敗にしないため、朝バッチ失敗通知には載らない(GH#124)。`x.enabled=false` の間は回数が進まないので知らせない。X 停止中もパイプラインはソース非依存で RSS+手動URLで継続。

### AI 検索(`connectors/x_search.py`・Issue #57)

- **エンドポイント**: `GET /2/tweets/search/recent`。パラメータ: `query`(括弧で囲んだスロット + 自動付加演算子), `max_results`(10〜100。**下限 10 は API 仕様**), `start_time`(watermark の時刻。`since_id` は送らない。下の「カーソル」), `end_time`(全スロット共通の取得の上限。下の「カーソル」), `next_token`(検索は `pagination_token` でなく `next_token`), `tweet.fields=created_at,author_id,note_tweet`(note_tweet はホームTL と同じ理由 = GH#94。RT/リプライはクエリ演算子で除外済みのため referenced_tweets は要らない)。`expansions` はホームTL と同じ理由で送らない(GH#386)。認証はホームTL と同じ OAuth 1.0a(既存4キー。Bearer は使わず認証経路を1本に保つ)。署名・リトライは共有トランスポート(`XApiSession`)。
- **スロット**: config `[x_search].slots`(**最大3・入れ替え式**。ADR 0001)。4本以上・重複・空文字・括弧と自動付加分込み512字超(Basic tier のクエリ長上限)・括弧(引用符の外)や引用符が対応していないもの(囲んだ括弧が途中で閉じて除外句が全体に掛からない。GH#230)は ConfigError で fail fast。**slots 空 = 検索無効**(コネクタを配線しない)。スロット自動更新は作らない(更新提案は S2 = #59 の人間承認ゲート)。
- **今の重点での入れ替え(GH#433 の 6 本目・ADR 0001 の追記)**: 人が承認した 1 本があれば、収集の合成点(`cli._build_connectors`)が `app/focus_x.py` の `effective_slots` で、config の N 本目をその話題の検索に差し替えてコネクタに渡す。差し替えるのは、話題が今も重点(状態が active で、承認した重点の入りのまま)で、config の N 本目の文が承認したときと同じで、検索の文が下の検査を通るときだけ。枠の数は変わらないので、予算の分け方も変わらない。カーソルは全枠で 1 つなので、入れ替えた枠も前回の実行以降ぶんから取れる。案と承認は設計 03 §4.1・04 §3
- **クエリの自動付加**: 各スロットを括弧で囲んで `-is:retweet -is:reply` を付加し(`(スロット) -is:retweet -is:reply`)、RT・リプライを**課金前にサーバ側で除外**する。ホームTL の「RT は元ツイへ正規化・他人宛リプライ除外」と方針整合で、取ってから捨てると読取課金が無駄になるため。括弧で囲むのは、X の検索が AND を OR より先に結び付けるため: 括弧なしの `a OR b -is:retweet -is:reply` では除外が `b` の枝にしか掛からない(GH#230)。`lang:` 等の演算子や OR はスロット側に書いてよい(スロット内の結合はスロットに書いたとおりで、除外だけが全体に掛かる)。スレッド(著者の自己リプライ)も落ちるが MVP はノイズ削減を優先(RawItem.meta に `{"query": スロット}` を記録し、週次の再配分材料にする)。
- **予算**: `[x_search].daily_read_cap`(既定35)をスロット数で均等割(端数は先頭から。35 → 12/12/11)。スロット間の再配分はしない(多産クエリが他スロットを飢えさせない)。残枠が 10(max_results 下限)を切ったらそのスロットは打ち切り(**cap はハード上限**。超過方向に丸めない)。cap はホームTL と同じく JST の暦日の上限で、同じ日の実行が読んだぶん(collect_runs の当日の合計。上の「日次上限の共有」)を引いた残りを均等割する(GH#178。残り 25 なら 9/8/8 がどれも下限 10 を切るので、その日はもう読まない。どのスロットも要求しなかった実行は、ホームTL と同じくソースの成否の状態を変えない)。残りの割り当てが下限 10 に届かず 1 回も要求しなかったスロットがある実行は、ほかのスロットが取れても完走でないので watermark を据え置く(下の「カーソル」。残り 29 なら 10/10/9 で、3 本目を要求しない)。その実行は 3 本目の成否を確かめていないので、ソースの失敗の状態(直近のエラー・連続失敗数)を解除しない。成功の時刻も変えない(`FetchResult.skipped_slots`。GH#331。先の実行で 3 本目が 400 になった日に、同じ日の再実行がその失敗を消し、doctor・watchdog・週次の健康診断から外さないため)。失敗の状態を解除するのは、全スロットを要求して成功した実行だけ。**ホームTL との合算は `[x].combined_daily_read_cap`(既定165)が単一ノブ**で、内訳合計が超えると起動時 ConfigError(ADR 0001 予算配分)。
- **カーソル**: `cursor = {"since_id": 全スロット横断の最大 tweet id}`。tweet id(snowflake)は時刻単調なので単一 watermark で足り、スロット入れ替え後もそのまま有効(新スロットは前回実行以降ぶんから取れる)。ただしスロットは順に取るので、取得の上限の時刻がスロットごとに違うと、先のスロットを取ったあと・後のスロットを取る前に先のスロットに入った新着が、後のスロットの最大 id(= 次回の since_id)の背後に隠れて恒久欠落する。そこで**全スロットの取得の上限を共通にする**(GH#184): 実行の開始の 30 秒前を `end_time` にして全スロット・全ページに送り、その境界までだけを取って watermark を進める(境界より後の新着は次回、どのスロットからも取れる)。search/recent は `end_time` を要求の時刻より 10 秒以上前に限り、指定しなければ要求の 30 秒前を上限にする。既定と同じ 30 秒にして、索引の遅れへの余裕を今までと変えない(手元の時計が X より 20 秒以上進むと 400 になり、失敗として記録される)。**search/recent は `since_id`・`until_id` を `start_time`・`end_time` と同じ要求で受け付けない**(400。GH#319): `end_time` を全要求に送るので、watermark は `since_id` として送らず、その snowflake の時刻を秒に切り捨てた `start_time`(その時刻を含む)にして送る。watermark と同じ秒の投稿は読み直しになり、collect の UNIQUE で吸収される(読み直しは同じ秒の数件で、その課金は許容)。**watermark は全スロット完走時のみ進める**: 途中打ち切り(失敗・rate limit 残0。当日の残り枠の割り当てが下限に届かず要求しなかったスロットがあるときも含む。GH#178)で進めると未実行スロットのその日ぶんが watermark の背後に隠れて恒久欠落するため、打ち切り時は据え置く(翌日、旧 watermark から再取得して UNIQUE で吸収。取得済みぶんの再読課金は検索 cap 上限までで許容)。スロット内の予算打ち切りで捨てる古い側はホームTL 同様に追わない。**search/recent は直近 7 日より古い since_id を 400 で拒否する**(ホームTL には無い制約。`start_time` も同じ 7 日窓に限られる): 停止明けで watermark が窓の外に出ると毎日 400 で永久に進まないため、**6 日(7 日に 1 日の余裕)より古い watermark は外して `start_time` なしで取得し WARNING を出す**(GH#121。窓の外の欠落は API 上取り戻せない)。外すのは送信だけで、打ち切り・0 件のときは上の規約どおり元の値を据え置く(次回も同じ判定で外れる)。失敗の扱いもホームTL と同方針: 累計0件での失敗は例外(0件成功で障害を隠さない)/ 部分取得後の失敗・rate limit 残0は打ち切り返却(残りスロットも当日分は諦める)。**部分取得後の失敗(400・402・429・5xx・通信のリトライ尽き・ページ本文の JSON 解析失敗)は、取得ぶんを保存しつつソースの失敗として記録する**(GH#183。通信のリトライ尽きは GH#182。`FetchResult.partial_error`。consecutive_failures が上がり、上の「縮退」の連続失敗の警告に載る)。後ろのスロットのクエリの誤りによる 400 が毎日続いても、先のスロットが取れているからと正常扱いで隠さないため。予算・rate limit 残0による打ち切りは失敗にしない(応答は正常)。ただし rate limit 残0で後ろのスロットを要求せずに打ち切った実行も、上の「予算」の要求しなかったスロットと同じく、ソースの失敗の状態を解除しない(`skipped_slots`。GH#331)。部分取得後の 401/403 はホームTL と同じく致命の失敗(`FatalError`)のまま送出し、取得ぶんは保存せず watermark も据え置くが、それまでの読取数と費用は collect_runs に残す(GH#178)。
- **sources 行と識別**: **type='x' のまま2行運用**(purge の `x_cache_ttl_days`・Obsidian 抜粋なし・KPI 集計が無変更で検索アイテムにも効く)。識別は sources.config の JSON `{"mode": "search"}`。**config NULL = home**(既存ホームTL 行の互換)。mode 不正・不明キーは FatalError(タイポで home に化けてホームTL を二重取得・二重課金する事故を防ぐ)。collect の「type → Connector 1:1」契約(§1)は `XRouter`(connectors/x.py)が吸収する。検索ソースの登録 SQL:
  ```sql
  INSERT INTO sources (type, name, config) VALUES ('x', 'x:search', '{"mode": "search"}');
  ```
- **doctor #5 の整合検査**: `[x_search].slots` ⟷ mode=search 行の相互欠落(検索が黙って収集されない / collect で失敗し続ける)、同一 mode の複数 enabled 行(二重取得・二重課金)、mode 不正行を WARN で可視化。
- **月次上限**: 課金は credits 従量(Day 0 実測)のため検索専用の別枠上限は持たず、合算日次 cap × 30(165 × 30 × $0.004 ≈ $19.8/月)と doctor #9 の当月集計(collect_runs の estimated_cost_usd 合算。検索も自動で載る)で管理する。
- **出来事の調査の X の反応(`search_posts`。GH#415 の 3 本目・ADR 0006)**: 同じ search/recent を、出来事の調査が別の口で読む。items には入れず、調査の材料にだけ使う。1 回の調査で 1 ページ(`[investigate].x_posts` 件。既定 20)、関連の順(`sort_order=relevancy`)。語は調査の側が検査し(演算子の形の語・OR・括弧・引用符を外し、`#`・`@` は外して語にする。3 語・60 字まで)、送るときに上と同じ除外句を付ける(`(語) -is:retweet -is:reply`)。expansions は送らない(GH#386)。範囲は digest の日の 2 日前の 0 時(UTC)から翌日の終わりまでを、直近 7 日と「要求の 30 秒前まで」に狭める(残らなければ読まない)。試し直さずに 1 回だけ送る(429・5xx・通信の失敗も。試し直しの読み取りを月の上限と台帳の外にしない)。送った後の通信の失敗(応答の受信中の時間切れなど)は課金されたかが分からないので `x_posts` 件として数え、接続できなかった失敗は 0 件とする。上の日次の読取上限と `[x].combined_daily_read_cap` には数えず、この機能の月の上限(`[investigate].x_monthly_cap_usd`。既定 $5)で止める。費用は台帳 `investigation_x_reads`(設計 01 §7)に残し、doctor #9 の当月の集計にも載る。

X のソースも、取得成功のまま新着 0 件が続く watchdog の対象になる。成功した日のうち、投稿を 1 件でも読んだ日 (`collect_runs.api_reads > 0`) と、予定した読み取りをすべて要求した日 (`collect_runs.requested = 1`) を、読んだ日とする。読みに行って 0 件だった日は `api_reads` も 0 になるので、`requested` で数える(GH#778)。読取枠が無い日と、要求しなかったスロットを残して 1 件も読めなかった日は数えない(GH#574)。

### OAuth 2.0(PKCE)認証基盤(`connectors/x_oauth2.py`・S1 = GH#58)

ブックマーク取得(`/2/users/:id/bookmarks`)は OAuth 2.0 user context が API 上の必須のため、S1 の取込(ブックマーク・いいね)は **OAuth2 に統一**する(ADR 0001「X ソースと認証」。認証経路を1本に保つ実装選択)。ホームTL・検索の OAuth 1.0a(`XApiSession`)とは独立の並走。

- **前提事実(API 実確認 2026-07-13)**: access token は **offline.access を付けても 2h で失効**する。無人朝バッチには refresh token(**offline.access scope 必須** — Issue #58 記載の 4 scope に追加)が要る。refresh token は**ローテーションされる**(使用のたびに新 refresh token が発行される)前提で設計する。
- **scope**: `tweet.read users.read bookmark.read like.read offline.access`(S1b の取込に必要な最小集合)。
- **認可フロー(`intel x-auth`)**: PKCE(S256)+ loopback redirect(`http://127.0.0.1:<port>/callback`。port は config `[x_oauth2].callback_port`、既定 8791。**portal 登録の redirect URI と完全一致必須**)。state 照合(不一致は中断)。public client(Native App 型)は body の client_id、confidential client(Web App 型)は .env `X_OAUTH2_CLIENT_SECRET` の Basic 認証。callback を受けたあとの code の交換から token の保存までは、refresh と同じプロセス間のファイルロック(config_dir の `x-oauth2-token.lock`)の中で行う。朝バッチ・doctor の refresh の往復中に再認可しても、後から保存される refresh の結果で再認可の token を上書きさせないため。ブラウザ待ちの間はロックを持たない(GH#233)。
- **token 保存**: `~/.config/intel/x-oauth2-token.json`(chmod 600・.env と同じ扱い = 設計 05 §6)。**0600 一時ファイル → rename の原子的更新**(ローテーションされた refresh token の取りこぼし = 認可チェーン切断を防ぐ)。壊れたファイルは fail fast(黙って再認可に倒さない)。
- **セッション(`XOAuth2Session`)**: Bearer つき GET。共通リトライ規約(設計 05 §8)は `XApiSession` と同形(429 は待たず即返す)。失効 5 分前の先回り refresh + 401 時の1回 refresh。**新 token は使用前に永続化**(保存失敗時に旧 token で続行しない)。refresh 失敗は再認可(`intel x-auth`)の案内つきエラー。token エンドポイントへの通信の失敗も、同じ分類済みのエラーにする(取込の kind 単位の隔離を抜けさせない。要求は資格情報を持つので、元の例外はつながず型の名前だけを残す。GH#330)。
- **検証**: `/2/users/me`(読取課金なし)。x-auth の完了確認と doctor #13 が使う。

### 興味シグナル取込(`connectors/x_signals.py`・S1b = GH#58)

自分の X 行動(🔖ブックマーク・❤️いいね・🔁自RT)を**探索シグナル**として `x_signals` に記録する(ADR 0001 の興味フィードバックループ入力)。like / self_rt は items に書かない(§1 の collect 契約から独立。朝バッチの専用段 `x_signals` として実行)。**🔖ブックマークだけは保存アイテムとして items にも登録する**(GH#99):

この段は収集と同じ `collect.lock` を取る。通常取込と backfill のどちらも、当日の使用量の確認から取得・保存・台帳の記録まで直列にする。競合した段は待たずに省く(設計 05 §1.4)。

- **item 化(bookmark のみ)**: tweet.fields に `note_tweet`(全文。GH#94 と同じ理由)と `entities`(外部リンク)を追加(同一読取 = 課金不変)。外部リンク付き(X のホストの別名(設計 01 §4 の手順 3 と同じ集合)と t.co 等の内部リンクは除外。GH#232。分解できないリンクも候補から外す。GH#329)は**先頭リンクを canonical_url に**(記事本体を恒久保存対象へ。本文は extract 段が取得するため raw_content は持たない。リンク先を読めなかったときは、分析のときに投稿の文を渡す。設計 03 §2・GH#729)。リンクなしは**ツイート URL を canonical_url に**、全文を raw_content に(type='x' の TTL 規約に従う)。canonical / (source, external_id) の既存行・dedup 親があれば新規 item を作らずそこへ紐付ける(`x_signals.item_id`)
- **帰属と境界**: 帰属先は enabled=0 の sources 行 **`x:bookmark`**(config `{"mode": "bookmark"}`。コードが自動作成し、同名の既存行の type・mode・enabled が想定と違えば item 化を止める)。collect の走査対象外で、XRouter に来たら fail fast。doctor #5 は enabled 化を WARN。**digest ランキング・全滅判定・トレンドには参加しない**(must-include の別枠。除外は ranker / builder / trend 側)。事前選別は blocklist のみ適用(stale / x_noise / daily_cap は本人意思を優先して適用外 = manual と同じ理屈。件数は日次 cap / --backfill --limit で有界)。**ブックマーク属性の判定は `x_signals.item_id` の紐付けで行う**(items の帰属ソースでは判定しない。RSS 等の既存 item へ合流したケースでも属性が失われないため)。合流先が前日以前に stale / x_noise / daily_cap で `skipped` になっていた item なら、紐付けと同時に `status='new'`(`skip_reason` は NULL)へ戻して事前選別をやり直させる(戻さないと分析にも 🔖 保存節にも載らない。GH#176)。blocklist による `skipped` は戻さない。取り下げた記事に合流するときは紐付けだけを行い、`status` も深掘りのキューも変えない(設計 07 §7)。戻した item が X 由来(`sources.type='x'`)で、本文キャッシュ(`raw_payload` と documents)が TTL で消えていれば、今回取得した全文の payload(リンクなしのときだけ。リンク付きは記事が本体で持たない)を `raw_payload` へ書き戻し、payload に `cached_at`(今)を付けて TTL を今から数え直す(`fetched_at` は初回の取込の時刻のまま。元のソースの新着の判定(週次の健康診断)と 24h dedup が使うため。`canonical_url` と `content_hash` も変えない)。書き戻さないと抽出段が投稿の URL の HTTP 取得に頼り、失敗すると本文なしで分析される。X 由来でない合流先には書き戻さない(X の本文を他のソースの TTL で残さない。設計 01 §6。GH#332)

- **エンドポイントと認証**: `/2/users/:id/bookmarks`・`/2/users/:id/liked_tweets`・自RT の `/2/users/:id/tweets`(`exclude=replies` + referenced_tweets の `type='retweeted'` で判定)。**3 種とも OAuth 2.0(`XOAuth2Session`)に統一**(ADR 0001「認証経路を1本に保つ」。自RT は OAuth1 でも取れるが S1a の OAuth2 に相乗り)。me_id は users/me(読取課金なし)で 1 回だけ取得し全 kind で共用
- **差分検出**: bookmarks / liked_tweets は since_id 非対応のため、新→旧に読み**既知 tweet_id 到達で打ち切り**(`UNIQUE (kind, tweet_id)` + INSERT OR IGNORE の rowcount で判定)。行の無い取り下げた投稿は、新しい行にせず、打ち切りの判定にも使わない。同じ kind の行が残っていれば、今までどおり、そこで打ち切る(設計 07 §7)。解除→再登録で古い側に隠れた新規は追わない(見逃し防止は非目標。ホームTL と同方針)。**自RT は since_id カーソル**(`x_signal_cursors`): 通常投稿は保存されず既知到達方式が効かない(毎回同じ先頭ページを再課金する)ため。カーソル規約はホームTL と同じ「**打ち切り時も今回の最大 id へ進める**」(古い側は追わない)。ページの挿入は明示トランザクション(BEGIN IMMEDIATE)で原子化(接続は autocommit。半端なページが残ると次回の既知到達が未保存の残りを飛ばす)
- **自RT の正規化**: 記録する id・著者・本文・時刻は **RT 元ツイートのもの**(興味の対象は元ツイ。ホームTL の RT 正規化と同方針)。通常ポスト・引用はシグナル対象外
- **予算**: `[x_signals].daily_read_cap`(**既定 0 = 取込無効**。1〜4 は全 kind が黙って skip になるため ConfigError)。読取 = 取得ツイート数(collect と同じ意味論)。上限は **JST の暦日の上限で、同じ日の実行で共有する**: 台帳 `x_signal_runs.api_reads` の、同じ日の通常の取込の行(`backfill = 0`)の合計(当日は `started_at` を JST の暦日に直して決める。失敗の行も数える)を引いた残りから、下の順で消費する(GH#178。朝バッチの再走・単独の `intel x-signals` で上限を超えない)。合算 `[x.combined_daily_read_cap]` の検証に含まれ、有効化は内訳の再配分 = 人間の config 変更(ADR 0001。例: home 115 / search 35 / signals 15)。予算は bookmark → like → self_rt の順(強シグナル優先)に消費し、残 < 5(liked_tweets / user tweets の max_results 下限)で打ち切り。差分取得(backfill でない取込)では**各 kind の 1 ページ目を最小ページ(5 件)で要求**し、既知到達(自RT は since_id の境界)で止まれば残りを次の kind に回す(読取は既知の判定より先にページ全件ぶん計上されるため、残予算の全量を要求すると、既知のブックマークが上限以上ある日に読み直しだけで予算を使い切り、like / self_rt が毎日 skip される。GH#174)。打ち切り条件(既知到達など)に当たらず次のページがあるときは、2 ページ目から残予算と 100 件の小さい方まで広げる(新着が続く日は強シグナル優先のまま前の kind が予算を使う)。backfill は従来どおり 1 ページ目から残予算(≤ 100)を要求する。**途中ページ失敗でも取得済みぶんは必ず予算・台帳に計上**(過少計上で後続 kind に予算が再配分され cap を実質超過しない)。429 は待たず打ち切り(取得 0 のままの 429 はその kind の失敗として記録)。0 時をまたぐ 1 回の取得の読取はすべて開始日の使用量に数え、翌日の上限からは引かない。
  この場合に上限を超えうるのは、その 1 回ぶんに限る。朝 6 時台の定時実行では通常起きず、0 時直前の手動実行に限られるため、日をまたぐ処理は持たない
- **cold start**: 日次 run でなく **`intel x-signals --backfill --limit N` の手動実行**(課金操作は人間ゲート = ADR 0001 の原則)。`--kind` で対象を限定できる(過去ブックマークの item 化 backfill 等、読取を 1 kind に絞る。GH#99)。「kind ごと直近 N 件(既定 100、指定範囲 5〜200)を種に」の上限つきで、費用は有界(全ページ辿りは過去のいいねが多いとコスト事故になるため。GH#84)。`--backfill` なしの `--limit` は取込前にエラーで止める。最悪コスト = 3 × N × 1 件の上限。1 件の上限は `x.unit_price_usd` + 3 × `x.expansion_user_price_usd` + 2 × `x.expansion_post_price_usd`(GH#386)。要求する expansions の範囲で、1 件のポストに付きうる includes は著者 1 人、参照先 2 件(返信先と引用元。参照は種類ごとに 1 件で、RT は元ツイの 1 件だけ)、その著者 2 人まで。media・polls・places は要求しないので付かない。既定の単価で 1 件 $0.044、N = 100 で $13.2、上限の N = 200 で $26.4 になる。includes のユーザーは応答の中で重複が除かれるので、実際の費用はふつうこれよりずっと低い。自RT も since_id カーソルを送らずに直近 N 件を読む(カーソルがあっても、それより古い過去分を補える)。取得後のカーソルは、今回の最大 id が保存時の値より大きいときだけ進め、後ろへは戻さない(保存済みの値を戻さない。GH#231)。backfill 分の observed_at は一括時刻になるため直近性の代理としては使えない(制約として許容)。backfill は日次の上限の外の別枠(GH#178): 台帳を見ずに `--limit` まで読み(同じ日に通常の取込が上限を使い切っていても読む)、その行は `x_signal_runs.backfill = 1`(migration 023)で記録して、通常の取込の当日の使用量に数えない(`--kind bookmark` の backfill で、同じ日の like / self_rt の取込が止まらない)。費用の集計(doctor #9)には入るので、backfill をした日の読取は日次の上限に backfill のぶんが足される(人が決めた追加の支出)
- **障害隔離**: kind 単位で隔離(bookmark の 403 = scope 不備でも like / self_rt は取る)。kind ごとの成否を判定し(0 件は正常な成功・**取得 0 のままの rate limit は失敗**)、**試行した全 kind が失敗したときは段の失敗として loud に落とす**(GH#74 と同方針)。cap > 0 なのに未認可・client_id 欠落も段の失敗(黙って skip しない)。一部の種類だけの失敗は段の失敗にならないので、試した種類と成否を `x_signal_runs.outcomes` に残し、続く失敗を週 1 回の健康診断で知らせる(§3。GH#781)
- **記録**: 取込 1 回ごとに `x_signal_runs` へ 1 行(api_reads・estimated_cost_usd・new_signals・backfill。設計 01 §7・§9)。doctor #9 の当月コストに合算。取込が月をまたいだ場合も、費用は開始時刻の UTC の月に数える。**費用 = 読取数 × `x.unit_price_usd` + 応答の `includes` の物の数 × 種類ごとの単価**(GH#386)。この段は RT 元の本文と著者の username に includes が要るので、`expansions=author_id,referenced_tweets.id,referenced_tweets.id.author_id` を保つ。includes の `users` は `x.expansion_user_price_usd`(既定 $0.010)、`tweets` は `x.expansion_post_price_usd`(既定 $0.005)、それ以外(media・polls・places と知らない種類)は `x.expansion_other_price_usd`(既定 $0.005)で数える。課金の開始日(2026-11-22)で切り替えず、常に足す(開始の前の 2 週間ほどは少し多めの見積もりになる。費用の見積もりは上振れが安全側で、日付の分岐と時計への依存を持たない)。includes の数は列に持たず費用に含める(doctor #9 は `estimated_cost_usd` の合計で足り、migration は要らない)。日次の上限に使う `api_reads` はポストの件数のままで、includes は数えない。kind の隔離の外の例外(保存の DB エラー・想定外のバグなど)で段が落ちるときも、送出の前にそれまでの読取数と費用を `failed` の行で残す(日次の上限の当日の使用量から漏らさない。台帳を書けなくても元の例外を送出する。ページの ROLLBACK は、SQLite が自動で戻し済み(容量不足・I/O エラーなど)なら送らず、ROLLBACK 自体の失敗でも元の例外を残す。GH#330)

### Day 0 テストスクリプト仕様(`scripts/day0_x_probe.py`)

本体外の使い捨てスクリプト(vibe 品質でよい)。X コネクタと同じ認証・エンドポイントを使い、以下を実測して合否を出す。

| 測定 | 方法 | 合格基準 |
|---|---|---|
| 取得範囲・時系列性 | max_results=100 × 最大5ページ取得し、created_at の範囲と単調性を表示。author 別件数と全件 CSV を出力し、直近24hのTLと目視突合 | 直近24hのフォロー投稿が時系列で取れ、体感欠落1割未満 |
| 実効単価 | 実行前後の課金メーター/クレジット残を手動記録(スクリプトは総読取件数を表示) | 実効単価 × daily_read_cap × 30日 ≦ $20(この `daily_read_cap` はホームTL単独の Day 0 測定基準。運用の予算はホームTL + 検索の**合算日次上限 ≦ 165件/日**で管理する。ADR 0001「予算配分」) |
| rate limit | 各レスポンスの x-rate-limit-remaining / reset を表示 | 1回のバッチで daily_read_cap 分を取得完了できる |
| ノイズ率 | author 別集計 CSV を目視で娯楽/追跡に分類 | 娯楽混入が過半なら追跡専用アカウント新設に切替 |
| リスト方式の再検討材料 | 厳選リスト(既存 or 仮作成)で `GET /2/lists/{id}/tweets` を1ページ取得し、取得可否と課金カウント(実効単価)を小確認 | ホームTLと単価が同等なら「リストは5倍高い」前提は消滅。ホームTL継続 / 厳選リスト / 追跡専用アカウントのいずれかを決定して記録(plan #1 の完了条件) |

CSV に出す API 由来の文字列(本文・ユーザー名・id・時刻)は、先頭が `=` `+` `-` `@`・タブ・CR なら先頭に `'` を付けて出す。表計算ソフトで開いたときに数式として解釈させないため(GH#246)。数値の列(is_rt・is_reply・count)はそのまま出す。

不合格時は PROPOSAL のゲート不通過フロー(RSS+手動URLに縮小 or リスト方式再検討)へ。

## 3. RSS コネクタ(`connectors/rss.py`)

- **取得**: httpx で GET し、レスポンスボディを feedparser に渡す(feedparser 内蔵HTTPは使わない。理由: timeout・UA・エラー分類・条件付きGETを全コネクタで httpx に統一)。本文はストリーム(`BytesIO`)で渡し、必ずフィードの中身として読ませる(feedparser は文字列やバイト列を URL・ファイル名としても解釈するため)。timeout とリトライは設計 05 §8 の共通規約(connect 10s / read 30s)。
- **壊れた記事(GH#852)**: 1 件の記事の壊れた文字参照や日時で、同じフィードのほかの記事を失わない。feedparser が例外を出すのは、数値文字参照を文字に直す関数と、日時の書式を試す関数なので、`connectors/feed.py` がその 2 か所で例外を受ける。feedparser が文字に直せずに例外を出す参照(サロゲート・範囲の外・長すぎる桁)は置換文字(U+FFFD)に、サロゲートの組で書いた絵文字は 1 文字に直し、読めない日時は無いものとして扱って、記事は残す。例外にならない参照の読み方は feedparser のままにする。datetime で表せない日時(年が 10000 など)も同じ。feedparser の内部の関数を包むので、更新で名前や動作が変わったことは、import の失敗か、壊れた記事のフィードを読む test の失敗で気づく。Google ニュースの検索も同じ関数で読む。
- **相対リンク(GH#185)**: 相対の記事リンクは、取得した URL(リダイレクト後の最終 URL)を基準に絶対 URL へ解決する。`xml:base` があればそちらを優先する。解決は feedparser に任せ、基準は content-location として渡す(文字コードの推定は変えない)。同じ基準で、本文(content / summary)の中の相対リンクと、URI として扱う id(`isPermaLink="false"` でない guid など)も絶対化される。基準と合わせて分解できない記事リンクは feedparser が空にするので、その entry は取り込まない(link の無い entry と同じ扱い。error 行も残らない)。
- **条件付き GET**: `cursor = {"etag": str|None, "last_modified": str|None}` を保存し、`If-None-Match` / `If-Modified-Since` を送る。304 は正常 no-op(collect_runs に `status='ok'`・`items_fetched=0` で記録。error 列には書かない正常系。01 の status CHECK に値を増やさない)。
- **重複排除キー**: entry の `id`(guid)を external_id に。無ければ正規化 URL の hash にフォールバック。
- **件数の上限(GH#340)**: 1 ソース 1 回に取り込む新しい記事は `[collect].rss_max_items`(既定 100)まで。数えるのは collect で、保存しても無視される entry(取り込み済み・ほかのソースと同じ URL)は除き、上限にも数えない(数えると、上限を超えるフィードで同じ entry が毎回の枠を埋め、残りがいつまでも入らない)。既知かは短縮 URL の解決の前に安く確かめる。guid は `UNIQUE(source_id, external_id)`、短縮 URL でない entry は正規化した URL(`UNIQUE(canonical_url)`。guid の無い entry もこれで分かる)、短縮 URL の entry は、同じソースの同じ entry(`guid:` + guid、無ければ `url:` + 元の URL。種別で名前空間を分ける)を前に解決した結果(`short_url_resolutions`。01 §3)の先が items にあるかで見る。items の元の URL や external_id の形(`urlhash:` など)からは推し量らない(本物の guid が合成の id と同じ形でありうるため)。結果が無い entry(この仕組みより前に保存した記事、purge の後)は解決し直す(HTTP 1 回で、時間の上限の内側)。結果を使い回すのは同じ entry だけで、新しい entry は同じ短縮 URL でも解決し直す(転送先の変更を取りこぼさない)。短縮 URL を解決した先がほかのソースと同じときも除く。同じ取得の中の重複(先に残した entry と同じ canonical_url か guid)も保存で無視されるので除き、枠を使わせない。上限で打ち切った後ろを数えるときも、guid の重複は解決の履歴の有無に関わらず先に見る。解決した結果は残すので、次の実行では解決し直さずに除き、時間の上限の中で残りへ進む(残さないと、除いた entry の解決で毎回の時間を使い切る)。確定した正規化のエラー(転送先を追えない・解決先を分解できない・http/https でない・userinfo 付き。転送先を追えない形は 01 §4 の手順 1。GH#691)も同じ entry の結果として残す(canonical_url は NULL)。その entry は error の行になるので、次の実行は HTTP の前に取り込み済みと分かる(残さないと、毎回の解決し直しで時間を使い、後ろの entry へ進めない)。一時的でありうる失敗(通信や名前解決の失敗と、SSRF の検査で止めた転送先)は残さず、次の実行で解決し直す。結果を使い回すのは同じ entry だけなので、確定した失敗を残しても、新しい entry は同じ短縮 URL でも解決し直す(転送先の変更の取り直しとぶつからない)。同じ entry の失敗は purge(30 日)の後に解決し直す。公開日時の新しい側から見る(フィードの並びは新しい順とは限らない。日時の無い entry は古い側とし、その中はフィードの並び)。超えた回はカーソルを進めない(進めると 304 で残りを取り直せない)。次の実行で全件を読み直し、取り込み済みを除いた残りから同じ上限で取る。超えた回は WARN をログに残し、`budget_cuts`(01 §3)に記録して週 1 回の健康診断で知らせる。ソースの成否の状態は普段どおり成功として更新する
- **raw_content**: `content` / `summary` があれば RawItem.raw_content に同梱。全文フィードなら本文抽出の HTTP を節約できる(使うかは extraction 層が判断)。
- **抜粋だけのフィード(GH#733)**: 同梱の文が 2,000 字(`FULL_TEXT_CHARS`)に届かない RSS の記事は、抜粋かもしれないとみてページも取りに行き、長い方の本文を使う。以前は 200 字以上なら全文とみなしたので、200〜600 字の抜粋を載せるフィードの記事が、書き出しの数行だけで採点・要約されていた。content と summary のどちらの欄かでは見分けない。抜粋を content に入れるフィードも、全文を summary に入れるフィードもあるため(2026-12-23 に 10 本を調べた)。ソースごとの設定も持たない。2,000 字は、分析に渡す本文の長さ(`[analysis].body_max_chars` の既定)と同じで、これより長い同梱の文があれば、ページを読んでも分析に渡る文は増えない。取得は 1 日 38 件ほど増える(直近 30 日の記事で数えた)。全文が 2,000 字より短いフィードでは、ページ末尾にある関連記事の見出しなどが本文に混じることがある。取りに行かない決まりの host と、X の API の投稿には当てない(200 字以上あれば足りたものとする)。転送先がその host だったときは、送らずに止めて抜粋を使い、partial にする。ページの取得や読み取りがどう失敗しても、抜粋は残す。
- **Reddit(GH#424。2026-11-19 にやめた)**: 公開の subreddit の 1 日の top のフィード(`https://www.reddit.com/r/<名前>/top/.rss?t=day`)を、ほかの RSS と同じく `sources` の `rss` の行として読んでいた(API の OAuth は使わない。ADR 0001 の saved・home の取り込みとは別)。Reddit が 2026-11-13 に RSS を止め、11-18 の朝から 2 本とも 404 になったので、2 本の行を `enabled = 0` にした(行と 11-17 までの記事は残る。戻しても 404 になる)。公式の API(OAuth)は、新しい利用の申請の受付が 2026-10-31 で終わっていて、代わりにならない。次の 3 つの仕組み(1 分の間隔・スレッドのページを取りに行かない本文抽出・header の順)は、ほかのソースの記事が Reddit を指すとき(HN の記事や短縮 URL の転送先)にも効くので残す。名乗らない取得は時計の 1 分に 1 回までで(1 回で `x-ratelimit-remaining` が 0 になり、毎分 0 秒に戻る)、共通 HTTP クライアントが reddit.com(subdomain を含む)へ送るたびに、前に送った取得の終わりから 61 秒空ける(転送先のホップとリトライも 1 回に数える。待った分は取得 1 回の全体の期限を後ろへずらす)。フィードを読んでいた間、記事の URL はスレッドのままにし(議論に飛べる。link の投稿を外の記事の URL に差し替える案は、本文の無い投稿が少ないので採らなかった。11-16 の r/LocalLLaMA では 25 件中 22 件が 200 字を超えた)、本文はフィードの content(投稿の文)だけを使った。本文抽出はスレッドのページを取りに行かない(記事ごとに 1 分待つと段の時間を使い切る。足りなければ短いまま分析に回し、`extraction_error` に取りに行かなかったことを残す)。共通 HTTP クライアントは header を httpx の既定の順で送る(Accept-Encoding が User-Agent の後ろに来ると、Reddit は bot と見て 403 を返す)
- **フィード死活**: consecutive_failures ≥ 7(約1週間)で doctor #14 が「死亡疑い」警告(watchdog は通知しない)。410 Gone と恒久リダイレクトループは即 FatalError。自動削除・自動 disable はせず週次セルフレビューで棚卸し。理由: RSS は一時障害が多く、自動判定の誤爆コストの方が高い。取得が成功のまま 0 件の日が続く場合は、直前 28 日に 21 日以上読めて、0 件の日が 3 日以下のソースだけ、3 日連続で watchdog が毎朝知らせる(直近 60 日まで遡る。JST の暦日。GH#574)。
- **週 1 回の健康診断(GH#150)**: 死活の判定(上)と移転(下)は機械が見つけるが、止める・URL を直す判断は人が行う。その判断の合図として、poller の内蔵タイマーが毎週日曜の夜アンケートの時刻に 1 通送る(`app/source_health.py`。設計 05 §4)。中身は、連続で失敗しているソース(1 回以上・回数と直近のエラー)、移転したソースと移転先、14 日間新しい記事が入っていないソース(登録して 14 日未満は除く)、直近 4 週の 👍・🔖 の率が低いソース(配信 10 件以上・低い順に 3 つ。KPI 04 をソース単位にしたもの)、直近 7 日(JST の暦日)に段の上限で打ち切った日(collect・extract の段の時間の上限と、RSS の 1 回の件数の上限を超えたソース。日数と、最も多い回に次の実行へ回した数。GH#340)。collect 段の外の取り込みも見る(GH#781)。今の重点の Hacker News 検索(§6)と、X の興味シグナル(§2)の種類ごとの、続いている失敗の回数と直近のエラーを載せる。設定で止めた取り込みと、直近 7 日に試していない取り込みは載せない。14 日の新着なしは、毎朝の 0 件の連続の知らせとは別に残す。X を止めている間は X のソースを見ない。何も無い週も送る(棚卸しの合図を兼ねる)。自動で止めたり書き換えたりはしない
- **恒久リダイレクト(301 / 308)**: 取得は転送先から続け、ログに WARNING を出し、移転先(リダイレクトを辿った最終の URL)を `sources.moved_url`(migration 016)に残す。移転なしで取れた回に消え、取れなかった回は変えない。週次のソースの健康診断(GH#150)で知らせる。sources.config の URL 書き換えは人が行う(sources はユーザー管理データのため。自動では書き換えない)。

健康診断には、朝バッチの通算期限による収集・本文抽出・本分析の打ち切りも、段の上限と区別して出す(期限の秒数と段の名前。GH#522)。続く場合は配信時刻と記事数を見て、`[run].pre_delivery_budget_s` を上げるか、対象のソースや `[analysis].daily_llm_limit` を減らす。手順は runbook §12。

## 4. 手動 URL コネクタ(Telegram 投入フロー)

手動URLは **Connector を実装しない**。受信デーモン(`delivery/poller.py`)が直接 items に書く。理由: 「巡回して取る」モデルに合わないものを fetch() に無理に対称化しない。

フロー:

1. 受信デーモンが message を受信 → **owner allowlist 検証**(不一致は記録のみで破棄。PROPOSAL §Telegram 実装仕様)。
2. owner chat からのリプライは先に振り分け、URL を取り込まない: 深掘りカード・その返事・カードの和訳へのリプライ(質問・感想。設計 06 §6)、ダイジェストの記事・ヘッダと、記事の和訳・詳しくへのリプライ(感想。設計 04)、週の仮説の問いへのリプライ(補足。設計 04 §4)、未消化一覧へのリプライ(深掘りの指定。設計 06 §2)。それ以外のメッセージから URL を抽出する(http/https のみ。複数あれば各々投入。Telegram の entities を優先し、URL の直後の句読点・対になっていない閉じ括弧は含めない。設計 04 §5)。URL が無ければ、記録していないことと、感想の残し方・URL の送り方を案内する(設計 04 §5)。夜アンケートの回答はボタン(callback)で受けるので、メッセージの経路には来ない。
3. **canonical_url のみ**で既存照会。既存なら「投入済みです」と返信して終了(冪等)。content_hash は照会に使わない(manual は本文が無く正規化テキストが空になるため、空ハッシュ一致で別 URL まで duplicate 化する。01 §5〜6)。
4. 新規なら `items` に source=manual(sources の固定1行)・`status='new'`(01 の状態語彙に従う。専用の pending 状態は持たない)で INSERT し、「受け付けた。明朝のダイジェストで分析される」と即返信。
5. 本文抽出・分析は**翌朝バッチに乗せる**(即時分析しない。理由: LLM 呼び出し経路を朝バッチ1本に保ち、クォータ・コスト・障害面を増やさない。急ぎで読むなら人がそのまま開けばよい)。

拡張点: 「即時要約して返す」モードはフェーズ2候補(受信デーモンから LLM を呼ぶ経路が増えるため MVP では見送り)。

## 5. 他コンポーネントとの境界

- コネクタ → collect: RawItem のみ渡す。items への正規化・INSERT・カーソル保存は collect。
- collect → extraction: 本文取得・trafilatura は extraction の仕事。コネクタは raw_content のヒント渡しまで。X のページは取りに行かず、raw_content だけを使う(§2。GH#717)。
- collect_runs / sources のスキーマ正本: 01(DB設計)。doctor の表示仕様: 運用設計文書(05)。

## 6. 今の重点の Hacker News の検索(`connectors/hn_search.py`・`app/focus_collect.py`・GH#433 の 5 本目)

今の重点(設計 03 §4.1)の話題を、定常の収集より多く集める。Issue では Google ニュースの RSS の検索としていたが、記事の URL が Google の内部の符号で、元の記事の URL も本文も取れない(要約が見出しの言い換えになり、深掘りもできない。符号を解く手順は非公式)。そこで、元の記事の URL が付く Hacker News の検索にした(ユーザーの判断。2026-11-20)。英語の記事だけになる。

- **取得**: Algolia の HN Search API(`https://hn.algolia.com/api/v1/search`。公式・無料・キー不要)。`tags=story` で投稿だけを、`numericFilters` で「作られたのが直近 `[focus].hn_window_hours`(既定 48)時間以内」かつ「点数が `[focus].hn_min_points`(既定 5)以上」に絞る。語を探すのは見出しだけ(`restrictSearchableAttributes=title`)。本文まで探すと、長い本文の投稿(Launch HN など)が語の一部の一致で多くの語に当たる(11-20 に直近 7 日で試すと、本文まで探す形では 1 つの Launch HN の投稿が 3 つの語に当たった)。1 つの語につき関連の順に 20 件まで受け取り、条件は応答でも確かめ直す(応答は未検証の外部データ)。形・値の合わない投稿(点数や時刻が数でない・期間の外・1 時間より先の時刻・記事の URL が http/https として分解できない)は、その 1 件だけを捨てる(例外でほかの投稿を失わない)。HTTP は共通 HTTP クライアント(SSRF の守り・リトライ・受信量の上限。05 §8)
- **語**: digest に出す今の重点の話題(重みの高い順)の検索の語のうち、英字を含むもの(`app.focus.search_terms`。日本語だけの語は英語の投稿に当たらないので送らない)。語は LLM が外部の本文から作った文なので、保存の前と送る前に `clean_terms`(1 行・引用符と括弧と演算子を外す・40 字まで)を通し、query の値として URL の符号化だけで渡す。演算子はコードが付ける条件(期間・点数)だけ。話題の名前と証拠は送らない。11-20 の本番の重点(語 3 つのうち英字を含むものが 2 つ)では、見出しで探して直近 48 時間に 5 点以上の投稿が 2 件で、どちらも本文を取れた
- **取り込み**: 朝バッチの focus_collect 段(focus の後・extract の前。00 §2)。同じ投稿が複数の語に当たったら 1 つにし、点数の高い順(同じなら新しい順)に、取り込み済み・ほかのソースと同じ URL の記事を除いて、1 日(JST の暦日)に `[focus].hn_items`(既定 5)件まで保存する(同じ日の実行が取り込んだ分を引く。保存は collect と同じ道 = `app/collect.py` の `collect_ranked`)。朝バッチに 2 本同時に走るのを止める仕組みは無いので、残りは検索の前・取得の後・保存の書き込みのトランザクションの中の 3 回数える(重なった実行でも上限を超えない)。数える暦日は、そのときの DB の時計で決める。保存の時刻(`items.fetched_at` の既定値)と同じ時計なので、段の途中で日付をまたいだ実行も、保存した記事と同じ日の使用量を数える(段を始めた時刻で数えると、前の日の使用量を見て次の日の上限を超える)。上限の外は次の実行へ回さない(次の朝は検索し直す)。短縮 URL は解決しない(HN の投稿の URL にはまず使われない)。カーソルは使わない
- **記事**: URL は投稿の記事の URL。記事の URL の無い投稿(Ask HN など)は、HN の投稿のページを URL にし、投稿の本文を raw_content に同梱する。external_id は HN の投稿のページの URL。meta に点数・コメントの数・当たった語を残す
- **帰属先**: enabled=0 の sources 行 `hn:focus`(type `rss`・config `{"mode": "hn_focus"}`)。段が初めて走るときに作る。collect の段では回さない(01 §3 の `x:bookmark` と同じ)。type を rss にするのは、本文の抽出・保存の期間(30 日)・ノートへの書き出しが RSS の記事と同じだから。enabled=0 なので、doctor #14 の対象には入らない。続く失敗は週 1 回の健康診断で知らせる(§3。GH#781)。同じ名前の行が別の形(手で足した RSS など)なら、記事を混ぜずに段の失敗にする
- **失敗**: どの語も読めなければソースの失敗として記録する(collect と同じ隔離。朝バッチは止めない)。一部の語だけ読めなければ、読めた分を保存し、ソースの失敗として数える。失敗の文には検索の語を入れない(共通 HTTP クライアントの例外の文は URL を含むので、コネクタが種類だけの文にし直す。ログ・collect_runs・sources の last_error に語を残さない)
- **費用と分析の枠**: 検索の費用は 0(X の費用は増えない)。分析は 1 日の上限(`[analysis].daily_llm_limit`)の内側で、上限を超える日もソースの間で順番に配る(03 §2 の規則 4)ので、重点の記事だけが先に落ちることはない。止めるときは `[focus].hn_items = 0`
