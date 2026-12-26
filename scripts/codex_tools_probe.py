"""分析と同じ設定の codex で、モデルから見える道具の名前を 1 行ずつ出す(GH#782。runbook §1)。

モデルの答えなので、回によって抜けることがある。codex の版を上げる前に、今の版と新しい版で流し、
増えた名前を見る。
"""

from pydantic import BaseModel

from app.analysis.llm import create_engine
from app.config import DEFAULT_CONFIG_DIR, load_config

PROMPT = """\
今この場で渡されている道具(関数と、名前空間の中の関数)の名前を、1 つ残らず names に並べてください。
後から検索や有効化で使えるようになる道具があれば、その名前か、検索する道具の名前も入れます。
道具は 1 つも呼び出さないでください。無ければ空の配列にします。出力は JSON のみ。"""


class ToolNames(BaseModel):
    names: list[str]


if __name__ == "__main__":
    engine = create_engine(load_config(DEFAULT_CONFIG_DIR).llm)
    answer = engine.complete_structured(PROMPT, ToolNames)
    print("\n".join(sorted(set(answer.names))))
