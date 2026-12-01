# 同梱したライブラリ

`terminal-session.py`（対話セッションの中継）が画面を読むために使う。コンテナのイメージを作り直さずに使えるよう、PyPI の配布物から Python のソースとライセンスだけをそのまま写した（変更なし）。

| フォルダ | 版 | ライセンス | 出どころ |
| --- | --- | --- | --- |
| `pyte/` | 0.8.2 | LGPL-3.0（`pyte/LICENSE`。LGPL が参照する GPL-3.0 の本文は `pyte/COPYING.GPL-3`、作者は `pyte/AUTHORS`） | https://pypi.org/project/pyte/0.8.2/ |
| `wcwidth/` | 0.2.13 | MIT（`wcwidth/LICENSE`） | https://pypi.org/project/wcwidth/0.2.13/ |

wcwidth は C 拡張を含まない最後の小さな版（約 0.5 MB）を使う。pyte が使うのは文字幅の計算だけ。
