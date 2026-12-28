-- GH#827: 外のアプリ(ADR 0008)からも出来事の調査を頼めるよう、Telegram へ送るかを依頼ごとに持つ。
-- 1 = カードも、作れなかった知らせも送る(ヘッダのボタンと CLI。前からある行)。0 = 外のアプリから
-- だけ頼まれたので、どちらも送らない。1 つの出来事の行を両方の依頼元が共有するので、待っている間
-- や作り終えた後に Telegram からも頼まれたら 1 に変える。
ALTER TABLE news_investigations ADD COLUMN telegram INTEGER NOT NULL DEFAULT 1
  CHECK (telegram IN (0, 1));
